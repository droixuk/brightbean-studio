"""The all-channels overview of the analytics page (DROIX).

One page that puts every connected channel side by side for a 7, 30 or 90 day
window, each figure next to the same figure for the window before it.

Platforms don't count the same things, so the overview works with four
figures every channel can be asked for:

* ``views``: how often content was shown. The platform's own ``views``
  where it has them, else ``impressions`` (LinkedIn, Pinterest), and a Google
  Business listing's profile views. Each row keeps the platform's name for it.
* ``engagements``: the sum of the platform's engagement counts (likes,
  comments, shares, clicks ...), the numerator of the engagement rate.
* ``followers``: new followers in the window.
* ``posts``: posts BrightBean published. Ours, not the platform's.

YouTube is the exception. Its API policies allow its figures only as YouTube
reports them: not added to other platforms' numbers, not ranked against other
channels, no metric calculated from them. So a YouTube channel never enters a
total, a chart or the ranked table; ``build`` returns it apart, with the same
native cards the channel's own analytics page shows. Posts are counted for it
like for any channel, because that count is BrightBean's.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as dt_date
from datetime import timedelta
from typing import Any

from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.social_accounts.models import SocialAccount

from . import services
from .derive import DerivedMetric
from .metrics import ENGAGEMENT_PARTS, METRICS, PLATFORM_METRICS
from .models import AccountInsightsSnapshot

#: The figures of the overview, in display order: key -> label.
OVERVIEW_METRICS: dict[str, str] = {
    "views": "Views & impressions",
    "engagements": "Engagements",
    "followers": "New followers",
    "posts": "Posts published",
}
DEFAULT_METRIC = "views"

#: A platform's "how often was it shown" metric: the first of these it reports.
VISIBILITY_METRICS = ("views", "impressions", "profile_views")
#: Table columns that can be sorted, besides the four figures.
SORT_KEYS = (*OVERVIEW_METRICS, "audience", "rate", "name")


@dataclass
class Figure:
    """One figure for one channel (or the total): this window and the one before."""

    value: float
    previous: float
    # Daily values across both windows, oldest first (``2 * days`` long).
    series: list[float]
    # What the platform calls it ("Impressions"), when that differs from the column.
    label: str = ""
    # Built by BrightBean from per-post counts or follower totals.
    estimated: bool = False

    @property
    def current_series(self) -> list[float]:
        return self.series[len(self.series) // 2 :]

    @property
    def previous_series(self) -> list[float]:
        return self.series[: len(self.series) // 2]

    @property
    def has_comparison(self) -> bool:
        return self.previous > 0

    @property
    def delta(self) -> float:
        """% change against the window before; 0 when there is nothing to compare with."""
        if not self.previous:
            return 0.0
        return round((self.value - self.previous) / self.previous * 100, 1)


def _figure(series: list[float], days: int, *, label: str = "", estimated: bool = False) -> Figure:
    series = [float(v or 0.0) for v in series][-2 * days :]
    series = [0.0] * (2 * days - len(series)) + series
    return Figure(
        value=sum(series[days:]), previous=sum(series[:days]), series=series, label=label, estimated=estimated
    )


def _window(days: int) -> list[dt_date]:
    end = timezone.now().date()
    return [end - timedelta(days=2 * days - 1 - i) for i in range(2 * days)]


def _views(platform: str, bundle: dict[str, Any], days: int) -> Figure | None:
    key = next((m for m in VISIBILITY_METRICS if m in PLATFORM_METRICS.get(platform, [])), None)
    if key is None:
        return None
    label = "" if key == "views" else METRICS[key]["label"]
    return _figure(bundle["series_map"].get(key, []), days, label=label, estimated=key in bundle["estimated_metrics"])


def _engagements(platform: str, bundle: dict[str, Any], days: int) -> Figure | None:
    parts = [m for m in PLATFORM_METRICS.get(platform, []) if m in ENGAGEMENT_PARTS]
    if not parts:
        return None
    columns = [bundle["series_map"].get(m, []) for m in parts]
    width = max((len(c) for c in columns), default=0)
    daily = [sum(float(c[i] or 0.0) for c in columns if i < len(c)) for i in range(width)]
    return _figure(daily, days, estimated=any(m in bundle["estimated_metrics"] for m in parts))


def _new_followers(account: SocialAccount, bundle: dict[str, Any], days: int) -> Figure | None:
    metrics = PLATFORM_METRICS.get(account.platform, [])
    if "follows" in metrics:
        return _figure(bundle["series_map"].get("follows", []), days)
    if "followers" not in metrics:
        return None
    # The platform reports only its running total: growth is the change in it,
    # counted the way the channel's own page counts it (last minus first total
    # of the window, never below zero).
    window = _window(days)
    rows = list(
        AccountInsightsSnapshot.objects.filter(
            social_account=account, metric_key="followers", date__gte=window[0], date__lte=window[-1]
        )
        .order_by("date")
        .values_list("date", "value")
    )

    def gained(start: dt_date, stop: dt_date) -> float:
        totals = [float(value) for day, value in rows if start <= day <= stop]
        return max(totals[-1] - totals[0], 0.0) if len(totals) >= 2 else 0.0

    by_day = {day: float(value) for day, value in rows}
    daily: list[float] = []
    last: float | None = None
    for day in window:
        total = by_day.get(day)
        if total is None:
            daily.append(0.0)
            continue
        daily.append(max(total - last, 0.0) if last is not None else 0.0)
        last = total
    return Figure(
        value=gained(window[days], window[-1]),
        previous=gained(window[0], window[days - 1]),
        series=daily,
        estimated=True,
    )


def _posts_by_account(accounts: list[SocialAccount], days: int) -> dict[Any, Figure]:
    """Posts BrightBean published per account, per day of both windows."""
    window = _window(days)
    index = {day: i for i, day in enumerate(window)}
    counts: dict[Any, list[float]] = {account.id: [0.0] * len(window) for account in accounts}
    published = PlatformPost.objects.filter(
        social_account__in=accounts,
        status=PlatformPost.Status.PUBLISHED,
        published_at__date__gte=window[0],
    ).values_list("social_account_id", "published_at")
    for account_id, published_at in published:
        slot = index.get(published_at.date()) if published_at is not None else None
        if slot is not None:
            counts[account_id][slot] += 1
    return {account_id: _figure(series, days) for account_id, series in counts.items()}


def _total(figures: list[Figure], days: int) -> Figure:
    series = [sum(f.series[i] for f in figures) for i in range(2 * days)]
    return Figure(
        value=sum(f.value for f in figures),
        previous=sum(f.previous for f in figures),
        series=series,
        estimated=any(f.estimated for f in figures),
    )


def _youtube_section(account: SocialAccount, days: int) -> dict[str, Any]:
    """A YouTube channel's own figures, exactly as its analytics page shows them."""
    bundle = services.account_analytics_bundle(account, days)
    return {
        "account": account,
        "cards": services.hero_cards(account, days, bundle=bundle),
        "growth": services.follower_growth(account, days, bundle=bundle),
        "reporting_period": bundle.get("reporting_period"),
    }


def _sort_value(row: dict[str, Any], key: str) -> float | None:
    if key == "audience":
        return row["audience"]
    if key == "rate":
        return row["rate"].value if row["rate"] is not None else None
    figure = row["figures"].get(key)
    return figure.value if figure is not None else None


def sort_rows(rows: list[dict[str, Any]], key: str, descending: bool = True) -> list[dict[str, Any]]:
    """``rows`` ordered by a column; channels without that figure always come last."""
    if key == "name":
        return sorted(rows, key=lambda r: r["account"].account_name.lower(), reverse=descending)
    known = [r for r in rows if _sort_value(r, key) is not None]
    unknown = [r for r in rows if _sort_value(r, key) is None]
    known.sort(key=lambda r: _sort_value(r, key) or 0.0, reverse=descending)
    return known + unknown


def build(accounts: list[SocialAccount], days: int, enabled_platforms: list[str] | None = None) -> dict[str, Any]:
    """Everything the overview page shows for ``accounts`` over ``days``.

    Returns ``rows`` (one per channel: its figures, engagement rate, audience
    and why it has no analytics, if it has none), ``totals`` (a ``Figure`` per
    overview metric, YouTube left out of all but ``posts``), ``counted`` (how
    many channels each total adds up) and ``youtube`` (the YouTube channels,
    shown apart).
    """
    posts = _posts_by_account(accounts, days)
    rows: list[dict[str, Any]] = []
    youtube: list[dict[str, Any]] = []
    for account in accounts:
        verdict = services.analytics_availability(account.platform, enabled_platforms)
        figures: dict[str, Figure] = {"posts": posts[account.id]}
        row: dict[str, Any] = {
            "account": account,
            "platform_name": services.platform_name(account),
            "is_youtube": account.platform == "youtube",
            "unavailable": verdict.message if verdict else "",
            "figures": figures,
            "rate": None,
            "audience": None,
        }
        rows.append(row)
        if verdict is not None:
            continue
        if account.platform == "youtube":
            youtube.append(_youtube_section(account, days))
            continue
        bundle = services.account_analytics_bundle(account, days)
        for key, figure in (
            ("views", _views(account.platform, bundle, days)),
            ("engagements", _engagements(account.platform, bundle, days)),
            ("followers", _new_followers(account, bundle, days)),
        ):
            if figure is not None:
                figures[key] = figure
        card = services.engagement_card(account, days, bundle=bundle)
        rate: DerivedMetric | None = card["rate"] if card else None
        if rate is not None and rate.denominator is not None:
            row["rate"] = rate
        if account.follower_count:
            row["audience"] = account.follower_count

    totals: dict[str, Figure] = {}
    counted: dict[str, int] = {}
    for key in OVERVIEW_METRICS:
        figures_for_key = [r["figures"][key] for r in rows if key in r["figures"]]
        totals[key] = _total(figures_for_key, days)
        counted[key] = len(figures_for_key)
    audience_rows = [r for r in rows if r["audience"]]
    return {
        "rows": rows,
        "totals": totals,
        "counted": counted,
        "audience": sum(r["audience"] for r in audience_rows),
        "audience_channels": len(audience_rows),
        "youtube": youtube,
        "labels": [day.isoformat() for day in _window(days)[days:]],
    }


def ranked_bars(rows: list[dict[str, Any]], metric: str) -> list[dict[str, Any]]:
    """Channels that report ``metric``, largest first, with bar widths in percent.

    ``previous_width`` places a marker for the window before on the same scale.
    """
    # A YouTube channel, like one without analytics, only ever carries ``posts``.
    entries = [(r, r["figures"][metric]) for r in rows if metric in r["figures"]]
    entries.sort(key=lambda pair: pair[1].value, reverse=True)
    scale = max((max(f.value, f.previous) for _r, f in entries), default=0.0) or 1.0
    return [
        {
            "row": row,
            "figure": figure,
            "width": round(figure.value / scale * 100, 2),
            "previous_width": round(figure.previous / scale * 100, 2),
        }
        for row, figure in entries
    ]
