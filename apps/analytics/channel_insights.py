"""Contract for platform-side channel insights (``ChannelInsight`` rows).

The daily sync writes one row per (account, kind) with ``save_insight``; the
channel page reads them with ``get_insight`` / ``get_insights``. Readers must
treat every key as optional (platforms differ, small accounts get nothing).

``data`` schema per kind (all keys optional):

profile_extras
    {"bio": str, "profile_url": str, "verified": bool, "cover_url": str,
     "banner_url": str, "category": str, "website": str,
     "following_count": int, "likes_count": int, "media_count": int,
     "video_count": int, "view_count": int,
     # Google Business Profile
     "rating": float, "review_count": int, "maps_url": str,
     "verification_state": "verified" | "pending" | "unverified" | "suspended"}

demographics
    {"source": "followers" | "viewers",
     "unit": "percent" | "count",
     "age": [{"key": "25-34", "label": "25-34", "value": 31.2}, ...],
     "gender": [{"key": "female", "label": "Female", "value": 42.0}, ...],
     "country": [{"key": "GB", "label": "United Kingdom", "value": 1200}, ...],
     "city": [{"key": "London, England", "label": "London", "value": 300}, ...]}
    Lists are sorted by value, largest first.

online_followers
    {"tz": "UTC", "grid": [[int] * 24] * 7}
    ``grid[weekday][hour]``, weekday 0 = Monday, hours in ``tz``. Platform
    data only (Instagram ``online_followers``); a best-time grid computed from
    our own posts is ``apps.analytics.best_time``, not stored here.

content_split
    {"range_days": 28, "metric": "views",
     "rows": [{"key": "SHORTS", "label": "Shorts", "views": int,
               "watch_minutes": int}, ...]}

traffic_sources
    {"range_days": 28,
     "rows": [{"key": "YT_SEARCH", "label": "YouTube search", "views": int}, ...]}

top_content
    {"range_days": 28,
     "rows": [{"id": str, "title": str, "thumbnail_url": str, "url": str,
               "views": int, "likes": int, "comments": int}, ...]}
"""

from __future__ import annotations

from typing import Any

from .models import ChannelInsight

Kind = ChannelInsight.Kind


def save_insight(account, kind: str, data: dict[str, Any] | None = None, *, error: str = "") -> ChannelInsight:
    """Store the latest ``data`` for ``kind``; on error keep the old data."""
    row, _ = ChannelInsight.objects.get_or_create(social_account=account, kind=kind)
    if not error:
        row.data = data or {}
    row.error = error[:2000]
    row.save()
    return row


def get_insight(account, kind: str) -> dict[str, Any]:
    """The stored ``data`` for ``kind`` (empty dict when there is none)."""
    row = ChannelInsight.objects.filter(social_account=account, kind=kind).only("data").first()
    return dict(row.data) if row and row.data else {}


def get_insights(account) -> dict[str, dict[str, Any]]:
    """Every stored kind for the account: ``{kind: data}``."""
    return {
        row.kind: dict(row.data or {})
        for row in ChannelInsight.objects.filter(social_account=account).only("kind", "data")
    }
