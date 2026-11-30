"""Google Business Profile account insights: daily metrics + monthly search terms.

The Performance API returns a whole window of daily values in one call, so the
sync fetches a rolling window and upserts every day instead of walking day by
day like the generic ``_sync_account_metrics`` loop. Re-fetching the recent
days each time is also how the few-day processing lag heals: a day Google had
not processed yet is skipped now and written on a later pass.

Search keywords are monthly aggregates, cached one row per (account, month) in
:class:`GBPSearchKeywordsReport`.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from django.utils import timezone

from providers.google_business import GBP_PERFORMANCE_SOURCE

from .models import AccountInsightsSnapshot, GBPSearchKeywordsReport

logger = logging.getLogger(__name__)

#: First fetch (and every one-shot backfill): the 90-day dashboard range plus
#: the previous 90 days it is compared against. One API call either way.
HISTORY_DAYS = 180
#: Steady-state fetch: wide enough to cover the processing lag several times.
ROLLING_DAYS = 14
#: Trailing days without any value inside this window are "not processed yet",
#: not zero. Older empty days are real zeros and are written as such.
LAG_DAYS = 7
#: The daily sync runs at most this often per account (the cron is hourly).
DAILY_REFRESH = timedelta(hours=20)
#: How often to re-ask for a month whose keywords came back empty (Google
#: publishes the previous month a few days into the next one).
KEYWORDS_RETRY = timedelta(days=1)
#: Rows kept per account for the top-search-terms table.
KEYWORDS_LIMIT = 100

#: Substrings of Google errors that mean "this API is not enabled / approved
#: for the Cloud project". Reconnecting cannot fix those, so they must not set
#: ``analytics_needs_reconnect`` the way a scope error does.
_PROJECT_LEVEL_ERRORS = ("has not been used", "is disabled", "service_disabled", "accessnotconfigured")


def is_project_level_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _PROJECT_LEVEL_ERRORS)


def is_missing_scope_error(exc: Exception) -> bool:
    """Whether a reconnect could fix this Performance API error.

    Only a missing OAuth scope can (Google says "insufficient authentication
    scopes" / ACCESS_TOKEN_SCOPE_INSUFFICIENT). A plain 403 "The caller does
    not have permission" is what Google returns for a location that is not
    verified, and project-level errors (API disabled, quota 0) are not the
    user's to fix either, so neither may flag the account for a reconnect.
    """
    if is_project_level_error(exc):
        return False
    return "scope" in str(exc).lower()


def _gbp_rows(account):
    return AccountInsightsSnapshot.objects.filter(social_account=account, raw__source=GBP_PERFORMANCE_SOURCE)


def daily_is_fresh(account, now=None) -> bool:
    """Whether the daily series was refreshed recently enough to skip a pass."""
    now = now or timezone.now()
    return _gbp_rows(account).filter(captured_at__gte=now - DAILY_REFRESH).exists()


def _location_id(account, provider) -> str:
    return account.account_platform_id or (getattr(provider, "credentials", None) or {}).get("location_id", "")


def sync_daily_metrics(account, provider, access_token: str, on_date: date, *, force: bool = False) -> int:
    """Fetch and upsert the location's daily metrics. Returns rows written."""
    if not force and daily_is_fresh(account):
        return 0
    days_back = ROLLING_DAYS if (not force and _gbp_rows(account).exists()) else HISTORY_DAYS
    # Today never has data; asking only for finished days keeps the window honest.
    end = on_date - timedelta(days=1)
    start = end - timedelta(days=days_back - 1)
    days = provider.get_location_daily_metrics(access_token, _location_id(account, provider), start, end)

    lag_cutoff = on_date - timedelta(days=LAG_DAYS)
    while days and not days[-1].reported and days[-1].day >= lag_cutoff:
        days = days[:-1]

    raw = {"source": GBP_PERFORMANCE_SOURCE}
    rows = [
        AccountInsightsSnapshot(
            social_account=account, metric_key=key, date=day.day, value=float(value), raw=raw, errors={}
        )
        for day in days
        for key, value in day.metrics.items()
    ]
    if not rows:
        return 0
    AccountInsightsSnapshot.objects.bulk_create(
        rows,
        update_conflicts=True,
        unique_fields=["social_account", "metric_key", "date"],
        update_fields=["value", "raw", "errors", "captured_at"],
    )
    return len(rows)


def keywords_month(on_date: date) -> date:
    """The latest whole month before ``on_date`` (first day of that month)."""
    return (on_date.replace(day=1) - timedelta(days=1)).replace(day=1)


def sync_search_keywords(account, provider, access_token: str, on_date: date, *, force: bool = False) -> bool:
    """Cache the previous month's search terms. Returns True when it called Google.

    A month that already has keywords is final and is never fetched again. An
    empty answer (Google has not published the month yet) is stored too, so
    the hourly cron re-asks at most once a day instead of every hour.
    """
    month = keywords_month(on_date)
    existing = GBPSearchKeywordsReport.objects.filter(social_account=account, month=month).first()
    if existing is not None and (
        existing.keywords or (not force and existing.captured_at >= timezone.now() - KEYWORDS_RETRY)
    ):
        return False
    keywords = provider.get_search_keywords(access_token, _location_id(account, provider), month, month)
    GBPSearchKeywordsReport.objects.update_or_create(
        social_account=account,
        month=month,
        defaults={
            "keywords": [
                {"keyword": k.keyword, "value": k.value, "threshold": k.threshold} for k in keywords[:KEYWORDS_LIMIT]
            ]
        },
    )
    return True


def top_search_terms(account, limit: int = 10) -> dict | None:
    """The latest month with keywords, for the "Top search terms" card."""
    report = (
        GBPSearchKeywordsReport.objects.filter(social_account=account).exclude(keywords=[]).order_by("-month").first()
    )
    if report is None:
        return None
    rows = []
    for item in report.keywords[:limit]:
        value, threshold = item.get("value"), item.get("threshold")
        rows.append(
            {
                "keyword": item.get("keyword", ""),
                "value": value,
                "display": f"{value:,}" if value is not None else (f"<{threshold}" if threshold is not None else "—"),
            }
        )
    return {"month": report.month, "rows": rows, "captured_at": report.captured_at}
