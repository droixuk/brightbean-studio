"""The per-channel page: one connected SocialAccount's dashboard.

Any workspace member can open it (the RBAC middleware refuses non-members);
sections are gated per permission in the context (``perms``). The schedule
tools (goal, pause, copy) need ``manage_social_accounts``. Their POSTs answer
with the whole page, which HTMX swaps by ``hx-select`` (as the business
profile page does); without HTMX they redirect back.
"""

from __future__ import annotations

from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.decorators import ratelimit

from apps.analytics.best_time import best_time_grid
from apps.analytics.channel_insights import get_insights
from apps.members.decorators import membership_permissions, require_permission
from apps.social_accounts.models import SocialAccount

from . import services, tab_context

TABS = ("overview", "queue", "posts", "analytics", "audience", "business")
# Tabs that show analytics data.
ANALYTICS_TABS = ("analytics", "audience")
MAX_WEEKLY_GOAL = 100


def _account(workspace_id, account_id) -> SocialAccount:
    return get_object_or_404(
        SocialAccount.objects.for_workspace(workspace_id)
        .select_related("workspace__organization")
        .prefetch_related("posting_slots"),
        pk=account_id,
    )


def _perms(request) -> dict[str, bool]:
    perms = membership_permissions(request)
    return {
        key: bool(perms.get(key, False))
        for key in ("view_analytics", "manage_social_accounts", "create_posts", "use_inbox")
    }


def _is_location(account) -> bool:
    from apps.business_profiles.services import is_location_account

    return is_location_account(account)


def _tabs(account, perms) -> list[dict[str, str]]:
    tabs = [("overview", "Overview"), ("queue", "Queue"), ("posts", "Posts")]
    if perms["view_analytics"]:
        if tab_context.has_analytics(account):
            tabs.append(("analytics", "Analytics"))
        if tab_context.has_audience(account):
            tabs.append(("audience", "Audience"))
    if _is_location(account):
        tabs.append(("business", "Business profile"))
    return [{"key": key, "label": label} for key, label in tabs]


def _resolve_tab(raw: str, account, perms) -> str:
    keys = {t["key"] for t in _tabs(account, perms)}
    return raw if raw in keys else "overview"


def _shell_context(request, account, perms) -> dict[str, Any]:
    """Header, alert strip and tab bar: shared by every tab."""
    now = timezone.now()
    tz = services.workspace_tz(account)
    insights = get_insights(account)
    counts = services.status_counts(account)
    scheduled_next_week = services.scheduled_count(account, tz=tz, now=now)
    page_url = reverse("channels:detail", kwargs={"workspace_id": account.workspace_id, "account_id": account.pk})
    return {
        "account": account,
        "workspace": account.workspace,
        "workspace_id": account.workspace_id,
        "perms": perms,
        "can_manage": perms["manage_social_accounts"],
        "tz_name": str(tz),
        "now": now,
        "insights": insights,
        "profile_extras": insights.get("profile_extras", {}),
        "profile_url": services.profile_url(account, insights.get("profile_extras")),
        "counts": counts,
        "alerts": services.channel_alerts(account, counts=counts, scheduled_next_week=scheduled_next_week),
        "compose_url": services.compose_url(account),
        "page_url": page_url,
        "tabs": _tabs(account, perms),
        "is_location": _is_location(account),
    }


def _overview_context(request, account, perms, insights) -> dict[str, Any]:
    now = timezone.now()
    tz = services.workspace_tz(account)
    grid = best_time_grid(account)
    best_times: list[dict[str, Any]] = []
    if grid and isinstance(grid.get("grid"), list):
        best_times = _best_time_rows(grid["grid"])
    context: dict[str, Any] = {
        "days": services.upcoming_days(account, tz=tz, now=now),
        "week": services.week_progress(account, tz=tz, now=now),
        "recent": services.recent_posts(account, with_metrics=perms["view_analytics"]),
        "best_time": grid if best_times else None,
        "best_time_rows": best_times,
        "best_time_top": _best_time_top(grid["grid"]) if best_times and grid else [],
    }
    if perms["manage_social_accounts"]:
        context["copy_sources"] = list(
            SocialAccount.objects.for_workspace(account.workspace_id)
            .exclude(pk=account.pk)
            .filter(posting_slots__isnull=False)
            .distinct()
            .order_by("platform", "account_name")
        )
    if account.platform == "google_business":
        context["gbp"] = services.gbp_summary(account, tz=tz, now=now)
    if perms["use_inbox"] and account.platform in ("instagram", "instagram_login", "facebook"):
        context["show_inbox"] = True
        context["inbox_items"] = services.inbox_items(account)
    if perms["view_analytics"] and account.platform == "youtube":
        context["content_split"] = insights.get("content_split") or {}
        context["top_content"] = ((insights.get("top_content") or {}).get("rows") or [])[:3]
        context["show_youtube_panel"] = bool(context["content_split"].get("rows") or context["top_content"])
    return context


_DAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _best_time_rows(grid) -> list[dict[str, Any]]:
    """7 rows of 24 cells with a 0-4 shade level each; [] when the grid is malformed."""
    if len(grid) != 7 or any(not isinstance(row, list) or len(row) != 24 for row in grid):
        return []
    rows = []
    for day, row in enumerate(grid):
        cells = []
        for hour, value in enumerate(row):
            try:
                v = max(0.0, min(1.0, float(value or 0)))
            except (TypeError, ValueError):
                v = 0.0
            cells.append({"hour": hour, "value": v, "level": 0 if v <= 0 else min(4, 1 + int(v * 4))})
        rows.append({"label": _DAY_LABELS[day], "cells": cells})
    return rows


def _best_time_top(grid, n: int = 3) -> list[str]:
    scored = []
    for day, row in enumerate(grid):
        for hour, value in enumerate(row):
            try:
                scored.append((float(value or 0), day, hour))
            except (TypeError, ValueError):
                continue
    scored.sort(reverse=True)
    return [f"{_DAY_LABELS[d]} {h:02d}:00" for v, d, h in scored[:n] if v > 0]


def _queue_context(request, account) -> dict[str, Any]:
    status = request.GET.get("status", "")
    status = status if status in services.QUEUE_SECTIONS else ""
    return {
        "queue_status": status,
        "queue_sections": services.queue_sections(account, only=status),
        "queue_filters": [{"key": k, "label": v["label"]} for k, v in services.QUEUE_SECTIONS.items()],
    }


def _render(request, account, *, tab: str, notice: str = "", error: str = "", status: int = 200) -> HttpResponse:
    perms = _perms(request)
    tab = _resolve_tab(tab, account, perms)
    context = _shell_context(request, account, perms)
    context.update(active_tab=tab, notice=notice, error=error)
    if tab == "overview":
        context.update(_overview_context(request, account, perms, context["insights"]))
        context["tab_template"] = "channels/tabs/_overview.html"
    elif tab == "queue":
        context.update(_queue_context(request, account))
        context["tab_template"] = "channels/tabs/_queue.html"
    elif tab == "business":
        context["gbp"] = services.gbp_summary(account, tz=services.workspace_tz(account), now=timezone.now())
        context["tab_template"] = "channels/tabs/_business.html"
    else:
        context.update(tab_context.build(tab, request, account))
        context["tab_template"] = tab_context.TAB_TEMPLATES[tab]
    template = "channels/partials/_tab_area.html" if request.GET.get("partial") == "1" else "channels/page.html"
    return render(request, template, context, status=status)


def _back(request, account, *, notice: str = "", error: str = "") -> HttpResponse:
    if request.htmx:
        # Shown inside #channel-page, which is all HTMX swaps in.
        return _render(request, account, tab="overview", notice=notice, error=error)
    if error:
        messages.error(request, error)
    elif notice:
        messages.success(request, notice)
    url = reverse("channels:detail", kwargs={"workspace_id": account.workspace_id, "account_id": account.pk})
    return redirect(f"{url}?tab=overview")


@login_required
@require_GET
def detail(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    return _render(request, account, tab=request.GET.get("tab", "overview"))


@login_required
@require_permission("view_analytics")
@require_GET
def kpis(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    return render(
        request,
        "channels/partials/_kpis.html",
        {"account": account, "kpi": services.kpi_cards(account)},
    )


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def save_goal(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    raw = (request.POST.get("weekly_post_goal") or "").strip()
    if raw == "":
        goal = None
    else:
        try:
            goal = int(raw)
        except ValueError:
            return _back(request, account, error="The weekly goal must be a whole number.")
        if goal < 0 or goal > MAX_WEEKLY_GOAL:
            return _back(request, account, error=f"The weekly goal must be between 0 and {MAX_WEEKLY_GOAL}.")
        goal = goal or None
    account.weekly_post_goal = goal
    account.save(update_fields=["weekly_post_goal", "updated_at"])
    return _back(request, account, notice="Weekly goal saved." if goal else "Weekly goal cleared.")


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def set_paused(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    paused = request.POST.get("paused") == "1"
    account.publishing_paused = paused
    account.save(update_fields=["publishing_paused", "updated_at"])
    return _back(
        request,
        account,
        notice="Publishing paused. Scheduled posts wait in the queue." if paused else "Publishing resumed.",
    )


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def copy_schedule(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    source_id = request.POST.get("source")
    source = SocialAccount.objects.for_workspace(workspace_id).filter(pk=source_id).first() if source_id else None
    if source is None or source.pk == account.pk:
        return _back(request, account, error="Pick another channel in this workspace to copy from.")
    copied = services.copy_schedule(source, account)
    # Re-read so the page shows the new slots (posting_slots was prefetched).
    account = _account(workspace_id, account_id)
    name = source.account_name or source.account_handle
    return _back(request, account, notice=f"Copied {copied} posting slot{'s' if copied != 1 else ''} from {name}.")
