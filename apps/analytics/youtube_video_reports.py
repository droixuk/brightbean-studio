"""Per-video YouTube Analytics reports for published posts (DROIX).

``YouTubeProvider.get_video_analytics`` asks the Analytics API about one video
(lifetime totals, daily views, audience retention, traffic sources and their
detail, playback locations, devices, operating systems, countries,
demographics, card metrics) and the result is kept in ``YouTubeVideoReport``,
one row per post. The analytics drawer and ``GET /posts/{id}/youtube/analytics``
read that row; nothing on a page calls YouTube except the explicit refresh.

Cadence (``sweep``, every 15 minutes, at most ``SWEEP_LIMIT`` videos a run):
every 12 h in a video's first week, daily to day 28, weekly after. YouTube's
Analytics lag a day or two, so more often buys nothing. About a dozen queries
per video per refresh, on the Analytics quota (not the Data API's 10,000
units). Same gates as the rest of YouTube analytics: the platform enabled,
the account connected and not flagged for an analytics reconnect, and the
shared breaker's ``analytics`` scope not tripped.

Uses the ``yt-analytics.readonly`` scope BrightBean already requests when
YouTube analytics is on; nothing here needs another.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from providers.exceptions import QuotaExceededError, TokenExpiredError

from .countries import country_name
from .models import YouTubeVideoReport

logger = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")
FIRST_WEEK_INTERVAL = timedelta(hours=12)
FIRST_MONTH_INTERVAL = timedelta(hours=24)
LATER_INTERVAL = timedelta(days=7)
FAILURE_BACKOFF_BASE = timedelta(hours=1)
FAILURE_BACKOFF_MAX = timedelta(days=1)
SWEEP_LIMIT = 20
SWEEP_INTERVAL_SECONDS = 15 * 60
# YouTube Analytics has no data before this.
_LIFETIME_START = date(2005, 2, 14)


class ReportUnavailableError(Exception):
    """The report can't be fetched now; the message is for the team."""


def _published_pp_queryset():
    from apps.composer.models import PlatformPost
    from apps.social_accounts.models import SocialAccount

    return PlatformPost.objects.filter(
        social_account__platform="youtube",
        social_account__connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        social_account__analytics_needs_reconnect=False,
        status=PlatformPost.Status.PUBLISHED,
        platform_post_id__gt="",
    )


def report_of(pp) -> YouTubeVideoReport | None:
    try:
        return pp.youtube_video_report
    except YouTubeVideoReport.DoesNotExist:
        return None


def eligible(pp) -> bool:
    from apps.composer.models import PlatformPost
    from apps.publisher import youtube_video

    return (
        pp.social_account.platform == "youtube"
        and pp.status == PlatformPost.Status.PUBLISHED
        and bool(pp.platform_post_id)
        and not youtube_video.is_deleted(pp)
    )


def report_window(pp, now=None) -> tuple[date, date]:
    """Publish day to today, in Pacific time (the Analytics API's day)."""
    now = now or timezone.now()
    end = now.astimezone(PACIFIC).date()
    start = pp.published_at.astimezone(PACIFIC).date() if pp.published_at else _LIFETIME_START
    return min(start, end), end


def next_sync_after(pp, now=None) -> datetime:
    now = now or timezone.now()
    age = now - pp.published_at if pp.published_at else timedelta(days=365)
    if age < timedelta(days=7):
        return now + FIRST_WEEK_INTERVAL
    if age < timedelta(days=28):
        return now + FIRST_MONTH_INTERVAL
    return now + LATER_INTERVAL


def _backoff(failures: int) -> timedelta:
    return min(FAILURE_BACKOFF_BASE * (2 ** min(max(failures - 1, 0), 8)), FAILURE_BACKOFF_MAX)


def _gate(account) -> str:
    """Why analytics can't be read for ``account`` right now, or ""."""
    from apps.social_accounts.models import SocialAccount

    from . import services

    verdict = services.analytics_availability(account.platform)
    if verdict is not None:
        return verdict.message
    if account.connection_status != SocialAccount.ConnectionStatus.CONNECTED:
        return "Reconnect this YouTube channel to read its analytics."
    if account.analytics_needs_reconnect:
        return "Reconnect this YouTube channel to grant analytics access."
    return ""


def _fetch(pp, provider, access_token, *, now) -> YouTubeVideoReport | None:
    """One video's reports, written under the grant generation the fetch used."""
    from apps.social_accounts.models import SocialAccount

    account = pp.social_account
    generation = account.youtube_data_generation
    start, end = report_window(pp, now)
    data = provider.get_video_analytics(access_token, pp.platform_post_id, start, end)
    kinds = [key for key in data if key not in ("video_id", "start", "end", "errors")]
    errors = data.get("errors") or {}
    with transaction.atomic():
        if (
            not SocialAccount.objects.select_for_update()
            .filter(pk=account.pk, youtube_data_generation=generation)
            .exists()
        ):
            return None
        report, _ = YouTubeVideoReport.objects.select_for_update().get_or_create(
            platform_post=pp, defaults={"video_id": pp.platform_post_id}
        )
        if not kinds:
            # Every report refused: keep the last good data, say why.
            report.failure_count += 1
            report.error = next(iter(errors.values()), "YouTube returned no analytics.")[:1000]
            report.next_sync_at = now + _backoff(report.failure_count)
            report.save(update_fields=["error", "failure_count", "next_sync_at", "updated_at"])
            return report
        report.video_id = pp.platform_post_id
        report.data = data
        report.start_date, report.end_date = start, end
        report.captured_at = now
        report.error = ""
        report.failure_count = 0
        report.next_sync_at = next_sync_after(pp, now)
        report.save()
    return report


def refresh_report(pp) -> YouTubeVideoReport:
    """Fetch this post's video report now. Raises :class:`ReportUnavailableError`."""
    from apps.common import quota

    from .tasks import _analytics_provider_and_token

    if not eligible(pp):
        raise ReportUnavailableError("Analytics are read once the video is published.")
    reason = _gate(pp.social_account)
    if reason:
        raise ReportUnavailableError(reason)
    provider, access_token = _analytics_provider_and_token(pp.social_account)
    key = quota.credential_key(getattr(provider, "credentials", None))
    blocked_until = quota.quota_blocked_until("youtube", key, "analytics")
    if blocked_until:
        raise ReportUnavailableError(
            f"YouTube's Analytics quota is spent; it comes back after {blocked_until:%H:%M} UTC."
        )
    try:
        report = _fetch(pp, provider, access_token, now=timezone.now())
    except QuotaExceededError as exc:
        quota.trip_from_exception("youtube", key, exc, default_scope="analytics")
        raise ReportUnavailableError("YouTube's Analytics quota is spent; try again after it resets.") from exc
    except TokenExpiredError as exc:
        raise ReportUnavailableError("YouTube rejected the channel's access; reconnect it.") from exc
    if report is None:
        raise ReportUnavailableError("The channel was reconnected meanwhile; try again.")
    pp.youtube_video_report = report
    return report


def sweep(now=None, *, limit: int = SWEEP_LIMIT) -> int:
    """Fetch the reports that are due (new posts first). Returns how many were written."""
    from apps.common import quota

    from . import services
    from .tasks import _analytics_provider_and_token

    now = now or timezone.now()
    if services.analytics_availability("youtube") is not None:
        return 0
    base = _published_pp_queryset().select_related("social_account", "post")
    new = list(base.filter(youtube_video_report__isnull=True).order_by("-published_at")[:limit])
    due = list(
        base.filter(youtube_video_report__next_sync_at__lte=now).order_by("youtube_video_report__next_sync_at")[
            : max(0, limit - len(new))
        ]
    )
    by_account: dict = defaultdict(list)
    for pp in new + due:
        if eligible(pp):
            by_account[pp.social_account_id].append(pp)

    written = 0
    for rows in by_account.values():
        account = rows[0].social_account
        try:
            provider, access_token = _analytics_provider_and_token(account)
        except Exception:
            logger.exception("YouTube video reports: no provider for account %s", account.pk)
            continue
        key = quota.credential_key(getattr(provider, "credentials", None))
        if quota.quota_blocked_until("youtube", key, "analytics"):
            continue
        for pp in rows:
            try:
                if _fetch(pp, provider, access_token, now=now) is not None:
                    written += 1
            except QuotaExceededError as exc:
                quota.trip_from_exception("youtube", key, exc, default_scope="analytics")
                break
            except TokenExpiredError:
                logger.warning("YouTube video reports: token rejected for account %s", account.pk)
                break
            except Exception as exc:
                logger.warning("YouTube video report failed for PlatformPost %s: %s", pp.pk, exc)
                report, _ = YouTubeVideoReport.objects.get_or_create(
                    platform_post=pp, defaults={"video_id": pp.platform_post_id}
                )
                report.failure_count += 1
                report.error = str(exc)[:1000]
                report.next_sync_at = now + _backoff(report.failure_count)
                report.save(update_fields=["error", "failure_count", "next_sync_at", "updated_at"])
    return written


# ---------------------------------------------------------------------------
# What the drawer shows
# ---------------------------------------------------------------------------

TOTAL_TILES = (
    ("views", "Views", "count"),
    ("estimatedMinutesWatched", "Watch time (min)", "count"),
    ("averageViewDuration", "Avg view duration", "seconds"),
    ("averageViewPercentage", "Avg % viewed", "percent"),
    ("likes", "Likes", "count"),
    ("dislikes", "Dislikes", "count"),
    ("comments", "Comments", "count"),
    ("shares", "Shares", "count"),
    ("subscribersGained", "Subscribers gained", "count"),
    ("subscribersLost", "Subscribers lost", "count"),
    ("videosAddedToPlaylists", "Added to playlists", "count"),
    ("engagedViews", "Engaged views", "count"),
)
CARD_TILES = (
    ("cardImpressions", "Card impressions", "count"),
    ("cardClicks", "Card clicks", "count"),
    ("cardClickRate", "Card click rate", "ratio"),
    ("cardTeaserImpressions", "Teaser impressions", "count"),
    ("cardTeaserClicks", "Teaser clicks", "count"),
    ("cardTeaserClickRate", "Teaser click rate", "ratio"),
)
DETAIL_LABELS = {"YT_SEARCH": "YouTube search terms", "RELATED_VIDEO": "Suggested from", "EXT_URL": "External sites"}


def drawer_context(pp) -> dict:
    """``youtube_report`` for ``analytics/_post_detail.html``.

    ``reach`` (impressions and CTR, from the Reporting API) is there whether or
    not the Analytics report has been read yet.
    """
    from .youtube_reach import drawer_reach

    reach = drawer_reach(pp) if pp.platform_post_id else None
    report = report_of(pp)
    if report is None:
        return {"exists": False, "eligible": eligible(pp), "reach": reach}
    data = report.data or {}
    totals = {**(data.get("totals") or {}), **(data.get("engagement") or {})}
    engagement = data.get("engagement") or {}
    daily = data.get("daily") or []
    return {
        "exists": True,
        "eligible": eligible(pp),
        "reach": reach,
        "report": report,
        "captured_at": report.captured_at,
        "error": report.error,
        "errors": data.get("errors") or {},
        "start": report.start_date,
        "end": report.end_date,
        "tiles": [
            {"key": key, "label": label, "kind": kind, "value": totals.get(key)}
            for key, label, kind in TOTAL_TILES
            if key in totals
        ],
        "card_tiles": [
            {"key": key, "label": label, "kind": kind, "value": engagement.get(key)}
            for key, label, kind in CARD_TILES
            if engagement.get(key)
        ],
        "retention": data.get("retention") or [],
        "daily_views": [row.get("views") for row in daily],
        "daily_first": daily[0].get("date") if daily else "",
        "daily_last": daily[-1].get("date") if daily else "",
        "daily_peak": max((row.get("views") or 0 for row in daily), default=0),
        "traffic_sources": data.get("traffic_sources") or [],
        "traffic_details": [
            {"key": key, "label": DETAIL_LABELS.get(key, key), "rows": rows[:10]}
            for key, rows in (data.get("traffic_details") or {}).items()
            if rows
        ],
        "playback_locations": data.get("playback_locations") or [],
        "devices": data.get("devices") or [],
        "operating_systems": (data.get("operating_systems") or [])[:8],
        "countries": [
            {**row, "label": country_name(row.get("key") or "")} for row in (data.get("countries") or [])[:10]
        ],
        "age": (data.get("demographics") or {}).get("age") or [],
        "gender": (data.get("demographics") or {}).get("gender") or [],
    }
