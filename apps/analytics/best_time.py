"""Best time to post for a channel.

Contract used by the channel page's Overview (schedule shading) and Audience
tab:

    best_time_grid(account) -> dict | None
        {"tz": "<IANA tz>", "source": "platform" | "own_posts",
         "grid": [[float 0..1] * 24] * 7}   # weekday 0 = Monday, normalised
    None when there is not enough data.

The grid is always returned in the workspace's timezone (``tz`` names it), so
callers can lay it over a calendar without converting.

Two sources, in order:

1. ``platform``: the platform's own "followers online" grid
   (``ChannelInsight`` kind ``online_followers``, Instagram today), shifted
   from the timezone it was reported in to the workspace timezone.
2. ``own_posts``: computed from this account's published BrightBean posts of
   the last :data:`WINDOW_DAYS` days. Each post scores its engagement (likes,
   comments, shares, ... whatever the platform reports per post; the
   platform's primary metric, e.g. views or reach, when there is no
   engagement at all). Scores are spread to neighbouring hours
   (:data:`SMOOTHING`), averaged per weekday x hour with a shrink towards 0
   so a single lucky post does not light up its slot, then normalised.
   Fewer than :data:`MIN_POSTS` posts with metrics gives ``None``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import connections
from django.utils import timezone

from .channel_insights import get_insight
from .metrics import ENGAGEMENT_PARTS, PLATFORM_PRIMARY, post_metrics_for

WINDOW_DAYS = 180
MIN_POSTS = 8
# Weight a post adds to its own hour and to the hours around it.
SMOOTHING: dict[int, float] = {0: 1.0, 1: 0.5, -1: 0.5, 2: 0.25, -2: 0.25}
# Pseudo-count in the per-slot average: slots backed by little data stay dim.
SHRINK = 1.0

HOURS_PER_WEEK = 7 * 24


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def workspace_tz_name(account) -> str:
    """The IANA timezone the account's workspace works in (``UTC`` fallback)."""
    try:
        name = account.workspace.effective_timezone
    except AttributeError:
        name = ""
    return str(_zone(name).key)


def _normalise(flat: list[float]) -> list[list[float]] | None:
    """Scale to 0..1 between the quietest and busiest hour.

    Min-max rather than divide-by-peak: online-follower counts never get near
    zero (a typical account swings between ~40% and 100% of its peak), so
    peak scaling paints the whole week the same colour.
    """
    peak = max(flat) if flat else 0.0
    if peak <= 0:
        return None
    low = min(flat)
    span = peak - low
    if span <= 0:
        return [[1.0] * 24 for _ in range(7)]
    return [[round((flat[d * 24 + h] - low) / span, 4) for h in range(24)] for d in range(7)]


def _convert_grid(grid: list[list[float]], source_tz: ZoneInfo, target_tz: ZoneInfo) -> list[float]:
    """Shift a weekday x hour grid from ``source_tz`` to ``target_tz``.

    Uses the current week as the reference so the offset (DST included) is
    the one in force now.
    """
    today = timezone.now().astimezone(source_tz).date()
    monday = today - timedelta(days=today.weekday())
    out = [0.0] * HOURS_PER_WEEK
    for d in range(7):
        row = grid[d] if d < len(grid) else []
        for h in range(24):
            value = row[h] if h < len(row) else 0
            try:
                value = float(value or 0)
            except (TypeError, ValueError):
                value = 0.0
            local = datetime(monday.year, monday.month, monday.day, h, tzinfo=source_tz) + timedelta(days=d)
            target = local.astimezone(target_tz)
            out[target.weekday() * 24 + target.hour] += value
    return out


def _from_platform(account, target_tz: ZoneInfo) -> dict[str, Any] | None:
    data = get_insight(account, "online_followers")
    grid = data.get("grid") if isinstance(data, dict) else None
    if not isinstance(grid, list) or not grid:
        return None
    flat = _convert_grid(grid, _zone(data.get("tz")), target_tz)
    normalised = _normalise(flat)
    if normalised is None:
        return None
    return {"tz": str(target_tz.key), "source": "platform", "grid": normalised}


def _latest_stats_with_publish_time(account, metrics: list[str], since: datetime) -> dict[Any, tuple[datetime, dict]]:
    """``{post_id: (published_at, {metric: latest value})}`` in one query."""
    from apps.composer.models import PlatformPost

    from .models import PostInsightsSnapshot

    rows = (
        PostInsightsSnapshot.objects.filter(
            platform_post__social_account=account,
            platform_post__status=PlatformPost.Status.PUBLISHED,
            platform_post__published_at__gte=since,
            metric_key__in=metrics,
        )
        .order_by("platform_post_id", "metric_key", "-date")
        .values_list("platform_post_id", "platform_post__published_at", "metric_key", "value")
    )
    out: dict[Any, tuple[datetime, dict]] = {}
    iterator: Iterable[tuple[Any, datetime | None, str, float]]
    if connections[rows.db].features.can_distinct_on_fields:
        iterator = rows.distinct("platform_post_id", "metric_key")
        dedupe = False
    else:  # pragma: no cover - SQLite development databases
        iterator = rows.iterator(chunk_size=2000)
        dedupe = True
    seen: set[tuple[Any, str]] = set()
    for post_id, published_at, metric_key, value in iterator:
        if published_at is None:
            continue
        if dedupe:
            if (post_id, metric_key) in seen:
                continue
            seen.add((post_id, metric_key))
        entry = out.setdefault(post_id, (published_at, {}))
        entry[1][metric_key] = float(value or 0)
    return out


def _from_own_posts(account, target_tz: ZoneInfo) -> dict[str, Any] | None:
    post_metrics = post_metrics_for(account.platform)
    parts = [m for m in post_metrics if m in ENGAGEMENT_PARTS]
    primary = PLATFORM_PRIMARY.get(account.platform, "")
    wanted = list(dict.fromkeys([*parts, *([primary] if primary in post_metrics else [])]))
    if not wanted:
        return None
    since = timezone.now() - timedelta(days=WINDOW_DAYS)
    posts = _latest_stats_with_publish_time(account, wanted, since)
    if len(posts) < MIN_POSTS:
        return None

    def engagement(stats: dict) -> float:
        return sum(stats.get(m, 0.0) for m in parts)

    use_parts = bool(parts) and any(engagement(stats) > 0 for _, stats in posts.values())
    weighted: list[float] = [0.0] * HOURS_PER_WEEK
    weights: list[float] = [0.0] * HOURS_PER_WEEK
    for published_at, stats in posts.values():
        score = engagement(stats) if use_parts else stats.get(primary, 0.0)
        local = published_at.astimezone(target_tz)
        slot = local.weekday() * 24 + local.hour
        for offset, w in SMOOTHING.items():
            i = (slot + offset) % HOURS_PER_WEEK
            weighted[i] += w * score
            weights[i] += w
    averaged = [weighted[i] / (weights[i] + SHRINK) for i in range(HOURS_PER_WEEK)]
    normalised = _normalise(averaged)
    if normalised is None:
        return None
    return {"tz": str(target_tz.key), "source": "own_posts", "grid": normalised}


def best_time_grid(account) -> dict | None:
    target_tz = _zone(workspace_tz_name(account))
    return _from_platform(account, target_tz) or _from_own_posts(account, target_tz)
