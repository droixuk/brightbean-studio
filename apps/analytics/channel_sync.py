"""Daily sync of platform-side channel insights into ``ChannelInsight`` rows.

``sync_channel_insights(account)`` fetches every kind its platform offers
(see ``PLATFORM_KINDS``) and stores each one with
``apps.analytics.channel_insights.save_insight`` in the documented contract
shape. Each kind is fetched on its own: one that fails stores its error (the
previous data is kept) and the rest still run.

Error policy, mirroring ``apps.analytics.tasks``:

* a spent quota trips the shared breaker (``apps.common.quota``), and kinds
  drawing on that budget are skipped until it resets;
* a rate limit stops the account's pass (further calls would be refused too);
* a rejected token flags the account for reconnect and stops the pass;
* anything else ("not enough followers", a retired metric, an unverified
  location answering 403, ...) is stored as that kind's error and never sets
  a reconnect flag: a reconnect cannot fix any of those.

Threads and TikTok have no other source of a daily follower total, so their
``follower_count`` is written to today's ``AccountInsightsSnapshot``
(``metric_key="followers"``) and to ``SocialAccount.follower_count``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from django.utils import timezone

from providers.exceptions import QuotaExceededError, RateLimitError, TokenExpiredError

from .channel_insights import Kind, save_insight
from .countries import country_name

logger = logging.getLogger(__name__)

PLATFORM_KINDS: dict[str, tuple[str, ...]] = {
    "instagram": (Kind.PROFILE_EXTRAS, Kind.DEMOGRAPHICS, Kind.ONLINE_FOLLOWERS),
    "facebook": (Kind.PROFILE_EXTRAS, Kind.DEMOGRAPHICS),
    "threads": (Kind.PROFILE_EXTRAS, Kind.DEMOGRAPHICS),
    "youtube": (
        Kind.PROFILE_EXTRAS,
        Kind.CONTENT_SPLIT,
        Kind.TRAFFIC_SOURCES,
        Kind.DEMOGRAPHICS,
        Kind.TOP_CONTENT,
    ),
    "google_business": (Kind.PROFILE_EXTRAS,),
    "tiktok": (Kind.PROFILE_EXTRAS,),
}
SUPPORTED_PLATFORMS = tuple(PLATFORM_KINDS)

# Platforms whose follower total only this sync reads; see the module docstring.
FOLLOWER_SNAPSHOT_PLATFORMS = frozenset({"threads", "tiktok"})

# YouTube Analytics reports cover the last 28 complete (Pacific) days.
YOUTUBE_RANGE_DAYS = 28

META_GENDERS = {
    "f": ("female", "Female"),
    "female": ("female", "Female"),
    "m": ("male", "Male"),
    "male": ("male", "Male"),
    "u": ("unknown", "Unspecified"),
}

ERROR_MAX_LENGTH = 500


def _fetchers(account, provider, access_token: str) -> dict[str, Callable[[], dict]]:
    """``{kind: zero-argument fetch}`` for the account's platform."""
    platform = account.platform
    if platform in ("instagram", "facebook", "threads"):
        fetchers: dict[str, Callable[[], dict]] = {
            Kind.PROFILE_EXTRAS: lambda: provider.get_channel_profile_extras(access_token),
            Kind.DEMOGRAPHICS: lambda: provider.get_channel_demographics(access_token),
        }
        if platform == "instagram":
            fetchers[Kind.ONLINE_FOLLOWERS] = lambda: provider.get_channel_online_followers(access_token)
        return fetchers
    if platform == "youtube":
        from .youtube_reports import reporting_window

        start, end = reporting_window(YOUTUBE_RANGE_DAYS)
        channel_id = account.account_platform_id or None
        return {
            Kind.PROFILE_EXTRAS: lambda: provider.get_channel_profile_extras(access_token, channel_id),
            Kind.CONTENT_SPLIT: lambda: provider.get_channel_content_split(access_token, channel_id, start, end),
            Kind.TRAFFIC_SOURCES: lambda: provider.get_channel_traffic_sources(access_token, channel_id, start, end),
            Kind.DEMOGRAPHICS: lambda: provider.get_channel_demographics(access_token, channel_id, start, end),
            Kind.TOP_CONTENT: lambda: provider.get_channel_top_content(access_token, channel_id, start, end),
        }
    if platform in ("google_business", "tiktok"):
        return {Kind.PROFILE_EXTRAS: lambda: provider.get_channel_profile_extras(access_token)}
    return {}


def _quota_scope(platform: str, kind: str) -> str:
    """The quota budget a kind draws on (``apps.common.quota`` naming)."""
    from apps.common import quota

    account_scope, post_scope = quota.scopes_for(platform)
    if platform == "youtube":
        # channels.list is a Data API read; everything else is a report.
        return post_scope if kind == Kind.PROFILE_EXTRAS else account_scope
    return account_scope


# ---------------------------------------------------------------------------
# Mapping into the contract
# ---------------------------------------------------------------------------


def _relabel(breakdown: str, rows: list) -> list[dict]:
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("key") in (None, ""):
            continue
        key = str(row["key"])
        label = str(row.get("label") or key)
        if breakdown == "country":
            label = country_name(key)
        elif breakdown == "city":
            label = key.split(",")[0].strip() or key
        elif breakdown == "gender" and key.lower() in META_GENDERS:
            key, label = META_GENDERS[key.lower()]
        value = row.get("value") or 0
        out.append({"key": key, "label": label, "value": value})
    # Two raw keys can fold into one (``F`` and ``female``).
    merged: dict[str, dict] = {}
    for row in out:
        if row["key"] in merged:
            merged[row["key"]]["value"] += row["value"]
        else:
            merged[row["key"]] = row
    return sorted(merged.values(), key=lambda row: row["value"], reverse=True)


def finalize(kind: str, data: dict | None) -> tuple[dict, int | None]:
    """Contract-shaped ``data`` for ``kind``, plus a follower total if one rode along."""
    data = dict(data or {})
    follower_count = data.pop("follower_count", None)
    if kind == Kind.DEMOGRAPHICS:
        out: dict[str, Any] = {
            "source": data.get("source") or "followers",
            "unit": data.get("unit") or "count",
        }
        for breakdown in ("age", "gender", "country", "city"):
            rows = _relabel(breakdown, data.get(breakdown) or [])
            if rows:
                out[breakdown] = rows
        data = out
    elif kind == Kind.PROFILE_EXTRAS:
        data = {key: value for key, value in data.items() if value not in (None, "")}
    try:
        followers = int(follower_count) if follower_count is not None else None
    except (TypeError, ValueError):
        followers = None
    return data, followers


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _store_error(account, kind: str, exc: Exception) -> None:
    message = f"{type(exc).__name__}: {exc}"[:ERROR_MAX_LENGTH]
    if account.platform == "youtube":
        # ``save()`` would bump ``captured_at`` (auto_now) and make data the
        # sync failed to refresh look fresh to the 30-day retention sweep
        # (``youtube_compliance._delete_expired``). ``update()`` leaves it at
        # the last successful fetch.
        from .models import ChannelInsight

        if ChannelInsight.objects.filter(social_account=account, kind=kind).update(error=message):
            return
    save_insight(account, kind, error=message)


def _youtube_grant_current(account) -> bool:
    """Whether the YouTube grant this pass used is still the account's grant."""
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.filter(pk=account.pk, youtube_data_generation=account.youtube_data_generation).exists()


def _record_followers(account, followers: int) -> None:
    from .tasks import _write_account_snapshot

    if followers < 0:
        return
    _write_account_snapshot(account, {"followers": float(followers)}, timezone.now().date())
    if account.follower_count != followers and not (followers == 0 and account.follower_count > 0):
        account.follower_count = followers
        account.save(update_fields=["follower_count", "updated_at"])


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def sync_channel_insights(account, *, cache: dict | None = None) -> dict[str, str]:
    """Fetch and store every channel-insight kind for ``account``.

    Returns ``{kind: outcome}`` where outcome is ``"ok"``, ``"skipped"``
    (quota blocked) or the stored error, for logs and the management command.
    """
    from apps.common import quota

    from . import tasks

    kinds = PLATFORM_KINDS.get(account.platform)
    if not kinds:
        return {}
    cache = {} if cache is None else cache
    try:
        provider, access_token = tasks._analytics_provider_and_token(account)
    except Exception as exc:
        logger.warning("channel insights: could not build provider for %s: %s", account.pk, exc)
        return dict.fromkeys(kinds, f"provider unavailable: {exc}"[:ERROR_MAX_LENGTH])

    key = quota.credential_key(getattr(provider, "credentials", None))
    fetchers = _fetchers(account, provider, access_token)
    results: dict[str, str] = {}
    for kind in kinds:
        scope = _quota_scope(account.platform, kind)
        if quota.quota_blocked_until(account.platform, key, scope, cache=cache):
            results[kind] = "skipped"
            continue
        try:
            raw = fetchers[kind]()
        except QuotaExceededError as exc:
            tasks._handle_quota_exhaustion(account, exc, key=key, scope=scope, cache=cache)
            _store_error(account, kind, exc)
            results[kind] = str(exc)
            continue
        except RateLimitError as exc:
            _store_error(account, kind, exc)
            results[kind] = str(exc)
            logger.warning("channel insights: %s rate limited %s; stopping this pass", account.platform, account.pk)
            break
        except TokenExpiredError as exc:
            _store_error(account, kind, exc)
            results[kind] = str(exc)
            logger.warning("channel insights: %s rejected the token for %s", account.platform, account.pk)
            tasks._mark_needs_reconnect(account)
            if account.platform != "instagram":
                tasks._enqueue_health_check(account)
            break
        except Exception as exc:
            _store_error(account, kind, exc)
            results[kind] = f"{type(exc).__name__}: {exc}"[:ERROR_MAX_LENGTH]
            logger.info("channel insights: %s %s failed for %s: %s", account.platform, kind, account.pk, exc)
            continue

        data, followers = finalize(kind, raw)
        if account.platform == "youtube" and not _youtube_grant_current(account):
            # Reconnected or purged mid-pass: never write the old grant's data.
            return results
        save_insight(account, kind, data)
        results[kind] = "ok"
        if followers is not None and account.platform in FOLLOWER_SNAPSHOT_PLATFORMS:
            _record_followers(account, followers)
    return results
