"""Read-side helpers and the few writes behind the channel page.

Everything here takes a ``SocialAccount`` already scoped to the request's
workspace (the view does the lookup) and returns plain dicts/lists the
templates iterate over. Times are shown in the workspace's timezone, which is
also the timezone ``PostingSlot.time`` and the composer's
``?scheduled_date``/``?scheduled_time`` use.
"""

from __future__ import annotations

import logging
import zoneinfo
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any

from django.db import transaction
from django.db.models import Count, Q
from django.db.models.functions import Coalesce
from django.urls import reverse

from apps.calendar.models import PostingSlot
from apps.composer.models import PlatformPost
from apps.social_accounts.models import SocialAccount

logger = logging.getLogger(__name__)

UPCOMING_DAYS = 7
QUEUE_SECTION_LIMIT = 50
RECENT_POSTS_LIMIT = 6

APPROVAL_STATUSES = (
    PlatformPost.Status.PENDING_REVIEW,
    PlatformPost.Status.PENDING_CLIENT,
    PlatformPost.Status.CHANGES_REQUESTED,
)
UPCOMING_STATUSES = (PlatformPost.Status.SCHEDULED, PlatformPost.Status.PUBLISHING)
# A post in any of these at a slot's exact minute takes the slot: it is going
# out then (or will, once approved), so offering the slot again would double up.
SLOT_TAKING_STATUSES = (
    *UPCOMING_STATUSES,
    PlatformPost.Status.APPROVED,
    PlatformPost.Status.PENDING_REVIEW,
    PlatformPost.Status.PENDING_CLIENT,
)

# ``?status=`` values of the Queue tab -> the statuses each section lists.
QUEUE_SECTIONS: dict[str, dict[str, Any]] = {
    "upcoming": {"label": "Upcoming", "statuses": UPCOMING_STATUSES},
    "approval": {"label": "Waiting for approval", "statuses": APPROVAL_STATUSES},
    "drafts": {"label": "Drafts", "statuses": (PlatformPost.Status.DRAFT,)},
    "failed": {"label": "Failed", "statuses": (PlatformPost.Status.FAILED,)},
}


def workspace_tz(account: SocialAccount) -> zoneinfo.ZoneInfo:
    name = account.workspace.effective_timezone or "UTC"
    try:
        return zoneinfo.ZoneInfo(name)
    except (ValueError, zoneinfo.ZoneInfoNotFoundError):
        return zoneinfo.ZoneInfo("UTC")


def _with_effective_at(qs):
    return qs.annotate(effective_at=Coalesce("scheduled_at", "post__scheduled_at"))


def account_posts(account: SocialAccount):
    return PlatformPost.objects.filter(social_account=account, post__workspace_id=account.workspace_id)


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------


def profile_url(account: SocialAccount, extras: dict[str, Any] | None = None) -> str:
    """The channel's public profile URL, or "" when we cannot derive one."""
    extras = extras or {}
    if extras.get("profile_url"):
        return str(extras["profile_url"])
    handle = (account.account_handle or "").strip().lstrip("@")
    native_id = account.account_platform_id or ""
    platform = account.platform
    if platform in ("instagram", "instagram_login") and handle:
        return f"https://www.instagram.com/{handle}/"
    if platform == "threads" and handle:
        return f"https://www.threads.net/@{handle}"
    if platform == "tiktok" and handle:
        return f"https://www.tiktok.com/@{handle}"
    if platform == "youtube":
        if handle:
            return f"https://www.youtube.com/@{handle}"
        if native_id:
            return f"https://www.youtube.com/channel/{native_id}"
    if platform == "facebook" and native_id:
        return f"https://www.facebook.com/{native_id}"
    if platform == "linkedin_company" and native_id.isdigit():
        return f"https://www.linkedin.com/company/{native_id}/"
    if platform == "bluesky" and handle:
        return f"https://bsky.app/profile/{handle}"
    if platform == "mastodon" and handle and account.instance_url:
        return f"{account.instance_url.rstrip('/')}/@{handle.split('@')[0]}"
    if platform == "pinterest" and handle:
        return f"https://www.pinterest.com/{handle}/"
    if platform == "devto" and handle:
        return f"https://dev.to/{handle}"
    if platform == "reddit" and handle.lower().startswith("r/"):
        # A Reddit account is one subreddit; its handle is "r/<name>".
        return f"https://www.reddit.com/{handle}/"
    if platform == "google_business" and extras.get("maps_url"):
        return str(extras["maps_url"])
    if platform == "discord":
        # A Discord account is one channel; the stored webhook knows which.
        from providers.discord import WebhookRef
        from providers.exceptions import ProviderError

        try:
            return WebhookRef.parse(account.oauth_access_token).channel_url
        except ProviderError:
            return ""
    return ""


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


def _tiktok_audit_pending(account: SocialAccount) -> bool:
    if account.platform != "tiktok":
        return False
    return (
        account_posts(account)
        .filter(status=PlatformPost.Status.FAILED, publish_error__icontains="content-posting audit")
        .exists()
    )


def channel_alerts(account: SocialAccount, *, counts: dict[str, int], scheduled_next_week: int) -> list[dict[str, Any]]:
    """The alert strip: ``[{level, key, title, body}]``, most urgent first.

    ``level`` is ``danger`` | ``warning`` | ``info``. The template adds the
    actions (reconnect, links) per ``key`` so permissions stay in one place.
    """
    alerts: list[dict[str, Any]] = []
    if account.needs_reconnect:
        alerts.append(
            {
                "level": "danger",
                "key": "reconnect",
                "title": "Connection lost",
                "body": account.last_error[:300]
                if account.last_error
                else "Reconnect this channel to keep publishing.",
            }
        )
    elif account.connection_status == SocialAccount.ConnectionStatus.TOKEN_EXPIRING or (
        # A short-lived access token is not a problem when there is a refresh
        # token: Google's lasts an hour and TikTok's a day, and both are renewed
        # automatically. The health check sets TOKEN_EXPIRING when a refresh
        # actually fails; otherwise only warn when nothing can renew it.
        account.is_token_expiring_soon and not account.oauth_refresh_token
    ):
        alerts.append(
            {
                "level": "warning",
                "key": "token_expiring",
                "title": "Access expires soon",
                "body": "Reconnect before it lapses so scheduled posts keep going out.",
            }
        )
    if account.publishing_paused:
        alerts.append(
            {
                "level": "warning",
                "key": "paused",
                "title": "Publishing is paused",
                "body": "Scheduled posts stay in the queue and go out once you resume.",
            }
        )
    failed = counts.get("failed", 0)
    if failed:
        alerts.append(
            {
                "level": "danger",
                "key": "failed",
                "title": f"{failed} post{'s' if failed != 1 else ''} failed to publish",
                "body": "Open each one to see why, then fix and reschedule it.",
            }
        )
    if _tiktok_audit_pending(account):
        alerts.append(
            {
                "level": "info",
                "key": "tiktok_audit",
                "title": "TikTok posts are private for now",
                "body": "Posts are private until TikTok's content audit passes.",
            }
        )
    approval = counts.get("approval", 0)
    if approval:
        alerts.append(
            {
                "level": "info",
                "key": "approval",
                "title": f"{approval} post{'s' if approval != 1 else ''} waiting for approval",
                "body": "They will not publish until approved.",
            }
        )
    if not scheduled_next_week and not account.needs_reconnect:
        alerts.append(
            {
                "level": "info",
                "key": "empty_week",
                "title": "Nothing scheduled in the next 7 days",
                "body": "Fill a free slot to keep this channel active.",
            }
        )
    return alerts


def status_counts(account: SocialAccount) -> dict[str, int]:
    """Counts per Queue section, in one query."""
    agg = account_posts(account).aggregate(
        **{key: Count("id", filter=Q(status__in=section["statuses"])) for key, section in QUEUE_SECTIONS.items()}
    )
    return {key: agg.get(key) or 0 for key in QUEUE_SECTIONS}


# ---------------------------------------------------------------------------
# Upcoming 7 days and free slots
# ---------------------------------------------------------------------------


def upcoming_window(tz: zoneinfo.ZoneInfo, now: datetime, days: int = UPCOMING_DAYS) -> list[date]:
    today = now.astimezone(tz).date()
    return [today + timedelta(days=i) for i in range(days)]


def free_slots(
    slots: list[PostingSlot],
    taken: list[datetime],
    *,
    dates: list[date],
    tz: zoneinfo.ZoneInfo,
    now: datetime,
) -> list[dict[str, Any]]:
    """Occurrences of active ``slots`` on ``dates`` that are in the future and not taken.

    A slot is taken when a post is due at that exact minute (as the calendar
    decides it). Each result carries the composer's workspace-tz date/time.
    """
    taken_keys = {dt.astimezone(tz).replace(second=0, microsecond=0) for dt in taken}
    by_weekday: dict[int, list[PostingSlot]] = defaultdict(list)
    for slot in slots:
        if slot.is_active:
            by_weekday[slot.day_of_week].append(slot)
    out: list[dict[str, Any]] = []
    for day in dates:
        for slot in sorted(by_weekday.get(day.weekday(), []), key=lambda s: s.time):
            at = datetime.combine(day, slot.time.replace(second=0, microsecond=0), tzinfo=tz)
            if at <= now or at in taken_keys:
                continue
            out.append({"at": at, "compose_date": at.strftime("%Y-%m-%d"), "compose_time": at.strftime("%H:%M")})
    return out


def upcoming_days(account: SocialAccount, *, tz: zoneinfo.ZoneInfo, now: datetime) -> list[dict[str, Any]]:
    """Scheduled posts and free slots for the next 7 days, grouped by local day.

    ``[{date, items: [{kind: "post"|"slot", at, pp?, compose_date?, compose_time?}]}]``
    """
    dates = upcoming_window(tz, now)
    start = datetime.combine(dates[0], time.min, tzinfo=tz)
    end = datetime.combine(dates[-1] + timedelta(days=1), time.min, tzinfo=tz)
    rows = list(
        _with_effective_at(account_posts(account).filter(status__in=SLOT_TAKING_STATUSES))
        .filter(effective_at__gte=start, effective_at__lt=end)
        .select_related("post")
        .prefetch_related("post__media_attachments__media_asset")
        .order_by("effective_at")
    )
    slots = list(account.posting_slots.all())
    free = free_slots(slots, [r.effective_at for r in rows], dates=dates, tz=tz, now=now)

    by_day: dict[date, list[dict[str, Any]]] = {d: [] for d in dates}
    for pp in rows:
        if pp.status not in UPCOMING_STATUSES:
            continue
        at = pp.effective_at.astimezone(tz)
        by_day[at.date()].append({"kind": "post", "at": at, "pp": pp, "thumb": _thumb(pp)})
    for slot in free:
        by_day[slot["at"].date()].append({"kind": "slot", **slot})
    return [{"date": d, "items": sorted(by_day[d], key=lambda item: item["at"])} for d in dates]


def scheduled_count(account: SocialAccount, *, tz: zoneinfo.ZoneInfo, now: datetime, days: int = UPCOMING_DAYS) -> int:
    return (
        _with_effective_at(account_posts(account).filter(status__in=UPCOMING_STATUSES))
        .filter(effective_at__gte=now, effective_at__lt=now + timedelta(days=days))
        .count()
    )


def _thumb(pp: PlatformPost) -> str:
    """First attachment's image thumbnail URL, or "" (videos without a poster get none)."""
    pm = next(iter(pp.post.media_attachments.all()), None)
    if pm is None:
        return ""
    asset = pm.media_asset
    if asset.thumbnail:
        return asset.thumbnail.url
    if asset.file and not asset.is_video:
        return asset.file.url
    return ""


# ---------------------------------------------------------------------------
# Weekly goal
# ---------------------------------------------------------------------------


def week_progress(account: SocialAccount, *, tz: zoneinfo.ZoneInfo, now: datetime) -> dict[str, Any]:
    """Posts this ISO week (published + scheduled) against ``weekly_post_goal``."""
    local = now.astimezone(tz)
    monday = local.date() - timedelta(days=local.weekday())
    start = datetime.combine(monday, time.min, tzinfo=tz)
    end = start + timedelta(days=7)
    qs = _with_effective_at(account_posts(account))
    published = qs.filter(status=PlatformPost.Status.PUBLISHED, published_at__gte=start, published_at__lt=end).count()
    scheduled = qs.filter(status__in=UPCOMING_STATUSES, effective_at__gte=start, effective_at__lt=end).count()
    goal = account.weekly_post_goal or 0
    total = published + scheduled
    return {
        "published": published,
        "scheduled": scheduled,
        "total": total,
        "goal": goal,
        "percent": min(100, round(total * 100 / goal)) if goal else 0,
        "met": bool(goal) and total >= goal,
        "week_start": monday,
    }


# ---------------------------------------------------------------------------
# Queue tab
# ---------------------------------------------------------------------------


def queue_sections(account: SocialAccount, *, only: str = "") -> list[dict[str, Any]]:
    keys = [only] if only in QUEUE_SECTIONS else list(QUEUE_SECTIONS)
    base = (
        _with_effective_at(account_posts(account))
        .select_related("post", "social_account")
        .prefetch_related("post__media_attachments__media_asset")
    )
    sections = []
    for key in keys:
        section = QUEUE_SECTIONS[key]
        qs = base.filter(status__in=section["statuses"])
        qs = qs.order_by("effective_at", "created_at") if key == "upcoming" else qs.order_by("-updated_at")
        total = qs.count()
        rows = [{"pp": pp, "thumb": _thumb(pp)} for pp in qs[:QUEUE_SECTION_LIMIT]]
        sections.append({"key": key, "label": section["label"], "rows": rows, "total": total})
    return sections


# ---------------------------------------------------------------------------
# Recent posts
# ---------------------------------------------------------------------------


def recent_posts(account: SocialAccount, *, with_metrics: bool, limit: int = RECENT_POSTS_LIMIT) -> dict[str, Any]:
    """The last published posts, with stored metrics and the best one starred."""
    from apps.analytics.metrics import PLATFORM_PRIMARY, post_metrics_for
    from apps.analytics.services import _label, _latest_post_stats

    posts = list(
        account_posts(account)
        .filter(status=PlatformPost.Status.PUBLISHED, published_at__isnull=False)
        .select_related("post", "social_account")
        .prefetch_related("post__media_attachments__media_asset")
        .order_by("-published_at")[:limit]
    )
    metrics: list[str] = []
    stats: dict[Any, dict[str, float]] = {}
    primary = PLATFORM_PRIMARY.get(account.platform, "")
    if with_metrics and posts:
        available = post_metrics_for(account.platform)
        metrics = ([primary] if primary in available else []) + [m for m in available if m != primary]
        metrics = metrics[:3]
        stats = _latest_post_stats([p.id for p in posts], metrics)
    best_id = None
    if primary and stats:
        best = max(posts, key=lambda p: stats.get(p.id, {}).get(primary, 0))
        if stats.get(best.id, {}).get(primary, 0) > 0:
            best_id = best.id
    rows = [
        {
            "pp": p,
            "thumb": _thumb(p),
            "is_best": p.id == best_id,
            "stats": [{"label": _label(m), "value": stats.get(p.id, {}).get(m)} for m in metrics],
        }
        for p in posts
    ]
    return {"rows": rows, "primary_label": _label(primary) if primary else ""}


# ---------------------------------------------------------------------------
# Platform panel
# ---------------------------------------------------------------------------


def gbp_summary(account: SocialAccount, *, tz: zoneinfo.ZoneInfo, now: datetime) -> dict[str, Any] | None:
    """Today's hours and open/closed state from the stored location snapshot (read-only)."""
    from apps.business_profiles.hours import parse_regular_hours, parse_special_hours, summarize_ranges
    from apps.business_profiles.models import LocationSnapshot
    from apps.business_profiles.services import is_location_account

    if not is_location_account(account):
        return None
    snapshot = LocationSnapshot.objects.filter(social_account=account).first()
    location = (snapshot.location if snapshot else None) or {}
    if not location:
        return {"synced": False}
    local = now.astimezone(tz)
    today = local.date()
    entry = parse_special_hours(location.get("specialHours")).get(today)
    special = entry is not None
    if entry is None:
        entry = parse_regular_hours(location.get("regularHours"))[today.weekday()]
    status = (location.get("openInfo") or {}).get("status", "OPEN")
    hhmm = local.strftime("%H:%M")
    open_now = status == "OPEN" and any(
        r["open"] <= hhmm < r["close"] or (r["close"] <= r["open"] and hhmm >= r["open"])
        for r in (entry.get("ranges") or [])
        if not entry.get("closed")
    )
    address = (location.get("storefrontAddress") or {}).get("addressLines") or []
    return {
        "synced": True,
        "title": location.get("title") or account.account_name,
        "status": status,
        "open_now": open_now,
        "today": summarize_ranges(entry) or "Closed",
        "special": special,
        "address": ", ".join(address),
        "website": location.get("websiteUri", ""),
        "phone": (location.get("phoneNumbers") or {}).get("primaryPhone", ""),
        "last_synced_at": snapshot.last_synced_at if snapshot else None,
    }


def inbox_items(account: SocialAccount, limit: int = 3) -> list[Any]:
    from apps.inbox.models import InboxMessage

    return list(
        InboxMessage.objects.for_workspace(account.workspace_id)
        .filter(social_account=account, direction=InboxMessage.Direction.INBOUND)
        .order_by("-received_at")[:limit]
    )


# ---------------------------------------------------------------------------
# KPIs (lazy fragment)
# ---------------------------------------------------------------------------


# Platforms where an account has no followers at all, so a Followers card
# would wait for a total that never comes. (A Google Business listing has none
# either; it shows its rating in that place.)
PLATFORMS_WITHOUT_FOLLOWERS = frozenset({"discord"})


def kpi_cards(account: SocialAccount, days: int = 28) -> dict[str, Any]:
    """Followers (with growth when snapshots allow) and up to two primary metrics."""
    from apps.analytics import services as analytics

    out: dict[str, Any] = {
        "followers": account.follower_count,
        "show_followers": account.platform not in PLATFORMS_WITHOUT_FOLLOWERS,
        "growth": None,
        "cards": [],
        "unavailable": "",
        "rating": None,
    }
    if account.platform == "google_business":
        # Business listings have no followers; the star rating is their
        # equivalent headline number (from the channel-insights sync).
        from apps.analytics.channel_insights import get_insight

        extras = get_insight(account, "profile_extras")
        out["rating"] = {"value": extras.get("rating"), "count": extras.get("review_count")}
    verdict = analytics.analytics_availability(account.platform)
    if verdict is not None:
        out["unavailable"] = verdict.message
        return out
    try:
        bundle = analytics.account_analytics_bundle(account, days)
        out["growth"] = analytics.follower_growth(account, days, bundle=bundle)
        cards = analytics.hero_cards(account, days, bundle=bundle)
        primary = [c for c in cards if c["derived"].available]
        out["cards"] = (primary or cards)[:2]
    except Exception:  # a broken snapshot must not take the page down
        logger.exception("Channel KPIs failed for account %s", account.pk)
    return out


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def copy_schedule(source: SocialAccount, target: SocialAccount) -> int:
    """Replace ``target``'s posting slots with a copy of ``source``'s. Returns the count copied."""
    if source.pk == target.pk or source.workspace_id != target.workspace_id:
        raise ValueError("Pick another channel in this workspace.")
    with transaction.atomic():
        PostingSlot.objects.filter(social_account=target).delete()
        copies = [
            PostingSlot(social_account=target, day_of_week=s.day_of_week, time=s.time, is_active=s.is_active)
            for s in PostingSlot.objects.filter(social_account=source)
        ]
        PostingSlot.objects.bulk_create(copies)
    return len(copies)


def compose_url(account: SocialAccount, **params: str) -> str:
    from urllib.parse import urlencode

    url = reverse("composer:compose", kwargs={"workspace_id": account.workspace_id})
    return f"{url}?{urlencode({'account': str(account.pk), **params})}"
