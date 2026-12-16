"""Context for the Posts / Analytics / Audience tabs of the channel page.

Contract with the channel-page view:

    TAB_TEMPLATES = {"posts": "...", "analytics": "...", "audience": "..."}
    build(tab, request, account) -> dict   # extra template context for the tab

The page view renders ``TAB_TEMPLATES[tab]`` inside the page shell with the
shell context plus ``build(...)``. Each tab partial must work when loaded as
a full page and as an HTMX fragment (``partial=...``) of the same URL.

In-tab HTMX links (range pills, sorting, paging, chart chips) are relative
query strings that start with ``link_prefix`` (``?tab=<tab>&``), so they hit
the channel URL and keep the tab. They carry ``partial=<name>`` and an
``hx-select`` of the element they replace, so they work whether the view
answers an HTMX request with the tab template alone or with the whole page:

* posts: ``partial=table`` -> ``#analytics-post-table``
* analytics: ``partial=analytics`` -> ``#channel-analytics-tab`` (range),
  ``partial=chart`` -> ``#analytics-hero-chart`` (metric chips)
* audience: ``partial=growth`` -> ``#channel-follower-growth`` (range)

``tab_partial`` in the returned context is that name on an HTMX request (else
``""``); the tab templates render only the matching fragment when it is set.
Any other ``partial`` value (e.g. the shell's own ``partial=1`` tab switch)
renders the whole tab.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from django.utils import timezone
from django.utils.safestring import mark_safe

TAB_TEMPLATES: dict[str, str] = {
    "posts": "channels/tabs/_posts.html",
    "analytics": "channels/tabs/_analytics.html",
    "audience": "channels/tabs/_audience.html",
}

RANGE_CHOICES = (7, 30, 90)
DEFAULT_RANGE = 30
TAB_PARTIALS: dict[str, frozenset[str]] = {
    "posts": frozenset({"table"}),
    "analytics": frozenset({"analytics", "chart"}),
    "audience": frozenset({"growth"}),
}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def can_view_analytics(request, account) -> bool:
    """Whether the requesting user holds ``view_analytics`` in the account's workspace."""
    membership = getattr(request, "workspace_membership", None)
    if membership is None or getattr(membership, "workspace_id", None) != account.workspace_id:
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return False
        from apps.members.models import WorkspaceMembership

        membership = (
            WorkspaceMembership.objects.filter(user=user, workspace_id=account.workspace_id)
            .select_related("custom_role")
            .first()
        )
    if membership is None:
        return False
    return bool(membership.effective_permissions.get("view_analytics", False))


def _parse_int(value: str | None, choices: tuple[int, ...], default: int | None) -> int | None:
    try:
        n = int(value or "")
    except (TypeError, ValueError):
        return default
    return n if n in choices else default


def _parse_page(value: str | None) -> int:
    try:
        return max(1, int(value or "1"))
    except (TypeError, ValueError):
        return 1


def _common(tab: str, request, account) -> dict[str, Any]:
    from apps.analytics import services
    from apps.analytics.metrics import PLATFORM_COLOR

    partial = request.GET.get("partial", "") if request.headers.get("HX-Request") else ""
    return {
        "workspace": account.workspace,
        "workspace_id": account.workspace_id,
        "active_account": account,
        # ``tab`` is one of the fixed TAB_TEMPLATES keys, so this is safe markup.
        "link_prefix": mark_safe(f"?tab={tab}&"),  # noqa: S308
        "tab_partial": partial if partial in TAB_PARTIALS.get(tab, ()) else "",
        "range_choices": RANGE_CHOICES,
        "days": _parse_int(request.GET.get("range"), RANGE_CHOICES, DEFAULT_RANGE),
        "can_view_analytics": can_view_analytics(request, account),
        "primary_color": "var(--primary)",
        "platform_color": PLATFORM_COLOR.get(account.platform, "var(--primary)"),
        "platform_name": services.platform_name(account),
        "content_noun": services.content_noun(account),
    }


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------


def _posts(request, account, ctx: dict[str, Any]) -> dict[str, Any]:
    from apps.analytics import services

    unavailable = services.analytics_availability(account.platform)
    table = services.all_posts_for(
        account,
        days_filter=_parse_int(request.GET.get("table_range"), RANGE_CHOICES, None),
        sort_key=request.GET.get("sort") or "date",
        sort_dir="asc" if request.GET.get("dir") == "asc" else "desc",
        type_filter=request.GET.get("type", "all") or "all",
        page=_parse_page(request.GET.get("page")),
    )
    show_metrics = ctx["can_view_analytics"] and unavailable is None
    if not show_metrics:
        # No numbers for people who may not see analytics, nor for platforms
        # without any (they would all read 0).
        table["metric_labels"] = []
    return {
        "table": table,
        "show_permalink": True,
        "hide_post_detail": not ctx["can_view_analytics"],
        "metrics_hidden_reason": (
            "" if show_metrics else ("no_permission" if not ctx["can_view_analytics"] else "unavailable")
        ),
    }


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------


def has_analytics(account) -> bool:
    """Whether the Analytics tab can show numbers for this platform.

    A platform an admin has switched off keeps its tab: that notice is the one
    somebody can act on.
    """
    from apps.analytics import services

    verdict = services.analytics_availability(account.platform)
    return verdict is None or verdict.cause == services.CAUSE_DISABLED


def _analytics(request, account, ctx: dict[str, Any]) -> dict[str, Any]:
    from apps.analytics import services
    from apps.analytics.models import AccountInsightsSnapshot
    from apps.composer.models import PlatformPost

    if not ctx["can_view_analytics"]:
        return {"locked": True}

    days = ctx["days"]
    verdict = services.analytics_availability(account.platform)
    out: dict[str, Any] = {
        "locked": False,
        "analytics_unavailable": verdict is not None,
        "analytics_unavailable_notice": verdict.message if verdict else "",
        "analytics_disabled_by_admin": bool(verdict and verdict.cause == services.CAUSE_DISABLED),
        "is_fresh": False,
    }
    if verdict is not None:
        return out

    youtube_bundle = services.account_analytics_bundle(account, days) if account.platform == "youtube" else None
    has_snapshots = AccountInsightsSnapshot.objects.filter(social_account=account).exists()
    if youtube_bundle is not None:
        has_snapshots = has_snapshots or bool(youtube_bundle.get("native_current"))
    has_any_post = PlatformPost.objects.filter(social_account=account, status=PlatformPost.Status.PUBLISHED).exists()
    if not has_any_post and not has_snapshots:
        out["is_fresh"] = True
        return out

    bundle = youtube_bundle if youtube_bundle is not None else services.account_analytics_bundle(account, days)
    growth = services.follower_growth(account, days, bundle=bundle)
    cards = services.hero_cards(account, days, bundle=bundle)
    engagement = services.engagement_card(account, days, bundle=bundle)
    chart = services.hero_chart_data(account, days, metric=request.GET.get("chart_metric"), bundle=bundle)
    out.update(
        {
            "follower_growth": growth,
            "hero_cards": cards,
            "engagement": engagement,
            "calculated_note": services.calculated_metrics_note(
                account, cards=cards, engagement=engagement, chart=chart, growth=growth
            ),
            "chart": chart,
            "reporting_period": bundle.get("reporting_period"),
            "chart_series_json": json.dumps([None if v is None else round(v, 4) for v in chart["derived"].series]),
            "chart_labels_json": json.dumps(chart["labels"]),
            "search_terms": services.top_search_terms(account),
        }
    )
    return out


# ---------------------------------------------------------------------------
# Audience
# ---------------------------------------------------------------------------


def has_audience(account) -> bool:
    """Whether the Audience tab has, or can come to have, something to show.

    Platforms we read demographics from always qualify: before the first sync
    the tab says what to expect. Any other platform qualifies once follower
    numbers have been stored for the account. The rest (a Google location has
    no followers, Reddit reports nothing) would only ever show empty cards.
    """
    from apps.analytics.channel_insights import Kind
    from apps.analytics.channel_sync import PLATFORM_KINDS
    from apps.analytics.metrics import ACCOUNT_ONLY
    from apps.analytics.models import AccountInsightsSnapshot

    if Kind.DEMOGRAPHICS in PLATFORM_KINDS.get(account.platform, ()):
        return True
    return AccountInsightsSnapshot.objects.filter(social_account=account, metric_key__in=ACCOUNT_ONLY).exists()


def _flag(code: str) -> str:
    code = (code or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)


def _fmt_value(value: float, unit: str) -> str:
    if unit == "percent":
        return f"{value:.1f}%".replace(".0%", "%")
    return f"{int(round(value)):,}"


def _bar_rows(items: Any, unit: str, limit: int, *, flags: bool = False) -> list[dict[str, Any]]:
    """Display rows for one demographics breakdown: label, formatted value, bar width."""
    if not isinstance(items, list):
        return []
    rows: list[tuple[str, str, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            value = float(item.get("value") or 0)
        except (TypeError, ValueError):
            continue
        key = str(item.get("key") or "")
        rows.append((key, str(item.get("label") or key or "Unknown"), value))
    rows.sort(key=lambda r: r[2], reverse=True)
    rows = rows[:limit]
    peak = max((r[2] for r in rows), default=0.0)
    return [
        {
            "key": key,
            "label": label,
            "value": value,
            "display": _fmt_value(value, unit),
            "width": round(value / peak * 100, 1) if peak > 0 else 0,
            "flag": _flag(key) if flags else "",
        }
        for key, label, value in rows
    ]


def _gender_segments(items: Any, unit: str) -> list[dict[str, Any]]:
    rows = _bar_rows(items, unit, 6)
    total = sum(r["value"] for r in rows)
    colors = ("#F97316", "#57534E", "#FDBA74", "#A8A29E", "#D6D3D1", "#E7E5E4")
    for i, row in enumerate(rows):
        row["share"] = round(row["value"] / total * 100, 1) if total > 0 else 0
        row["color"] = colors[i % len(colors)]
    return rows


def _demographics(account, data: dict[str, Any]) -> dict[str, Any] | None:
    unit = "count" if data.get("unit") == "count" else "percent"
    out = {
        "audience_label": "Viewers" if data.get("source") == "viewers" else "Followers",
        "unit": unit,
        "age": _bar_rows(data.get("age"), unit, 8),
        "gender": _gender_segments(data.get("gender"), unit),
        "country": _bar_rows(data.get("country"), unit, 8, flags=True),
        "city": _bar_rows(data.get("city"), unit, 8),
    }
    if not any(out[k] for k in ("age", "gender", "country", "city")):
        return None
    return out


def _demographics_empty_copy(account, platform_name: str) -> str:
    if account.platform in ("instagram", "instagram_login"):
        return "Instagram shares audience data once you have 100+ followers."
    if account.platform == "youtube":
        return "YouTube shares viewer age, gender and location once the channel has enough views."
    return f"{platform_name} has not shared audience demographics for this account yet. They appear here after the daily sync."


def _views_rows(data: dict[str, Any], limit: int = 8) -> list[dict[str, Any]]:
    rows = data.get("rows") if isinstance(data, dict) else None
    items = [
        {"key": r.get("key"), "label": r.get("label") or r.get("key"), "value": r.get("views") or 0}
        for r in rows or []
        if isinstance(r, dict)
    ]
    out = _bar_rows(items, "count", limit)
    total = sum(r["value"] for r in out)
    for r in out:
        r["share"] = round(r["value"] / total * 100, 1) if total > 0 else 0
    return out


def _heatmap(grid: dict[str, Any], platform_name: str) -> dict[str, Any]:
    cells = grid["grid"]
    rows = [
        {
            "label": WEEKDAYS[d],
            "cells": [
                {
                    "hour": h,
                    "value": v,
                    # Visible floor so the grid reads as a grid even when empty.
                    "alpha": round(0.06 + 0.94 * max(0.0, min(1.0, float(v))), 3),
                    "pct": int(round(float(v) * 100)),
                }
                for h, v in enumerate(cells[d])
            ],
        }
        for d in range(7)
    ]
    ranked = sorted(((cells[d][h], d, h) for d in range(7) for h in range(24)), reverse=True)
    best = [f"{WEEKDAYS[d]} {h:02d}:00" for v, d, h in ranked[:3] if v > 0]
    if grid["source"] == "platform":
        note = f"From {platform_name}: when your followers are online"
    else:
        note = "From your posts' engagement over the last 180 days"
    return {
        "rows": rows,
        "hours": [{"hour": h, "label": f"{h:02d}" if h % 3 == 0 else ""} for h in range(24)],
        "tz": grid["tz"],
        "source": grid["source"],
        "note": note,
        "best": best,
    }


def _growth_chart(account, days: int) -> dict[str, Any] | None:
    from apps.analytics import services

    pair = services.follower_growth_metric(account, days)
    if pair is None:
        return None
    metric_key, growth = pair
    series = [None if v is None else round(float(v), 2) for v in growth.series][-days:]
    end = timezone.now().date()
    if account.platform == "youtube":
        from apps.analytics.youtube_reports import reporting_window

        _, end = reporting_window(days)
    labels = [(end - timedelta(days=len(series) - 1 - i)).isoformat() for i in range(len(series))]
    return {
        "metric": metric_key,
        "label": "New subscribers" if metric_key == "subscribers" else "New followers",
        "derived": growth,
        "series_json": json.dumps(series),
        "labels_json": json.dumps(labels),
        "has_data": any(v for v in series),
    }


def _audience(request, account, ctx: dict[str, Any]) -> dict[str, Any]:
    if not ctx["can_view_analytics"]:
        return {"locked": True}

    from apps.analytics.best_time import best_time_grid
    from apps.analytics.channel_insights import get_insights

    days = ctx["days"]
    growth = _growth_chart(account, days)
    if ctx["tab_partial"] == "growth":
        return {"locked": False, "growth": growth}

    insights = get_insights(account)
    grid = best_time_grid(account)
    out: dict[str, Any] = {
        "locked": False,
        "growth": growth,
        "demographics": _demographics(account, insights.get("demographics") or {}),
        "demographics_empty": _demographics_empty_copy(account, ctx["platform_name"]),
        "best_time": _heatmap(grid, ctx["platform_name"]) if grid else None,
        "content_split": [],
        "traffic_sources": [],
    }
    if account.platform == "youtube":
        split = insights.get("content_split") or {}
        traffic = insights.get("traffic_sources") or {}
        out["content_split"] = _views_rows(split)
        out["content_split_note"] = f"Last {split.get('range_days') or 28} days"
        out["traffic_sources"] = _views_rows(traffic)
        out["traffic_sources_note"] = f"Last {traffic.get('range_days') or 28} days"
    return out


_BUILDERS = {"posts": _posts, "analytics": _analytics, "audience": _audience}


def build(tab: str, request, account) -> dict[str, Any]:
    builder = _BUILDERS.get(tab)
    if builder is None:
        return {}
    ctx = _common(tab, request, account)
    ctx.update(builder(request, account, ctx))
    return ctx
