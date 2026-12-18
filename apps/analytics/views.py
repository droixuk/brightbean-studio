"""Analytics page views.

A single workspace-scoped page that picks one connected social account at a
time and renders the design's Classic layout. HTMX partials handle range
toggles, sort/filter/page changes on the All-posts table, and the
post-detail drawer fetch.
"""

from __future__ import annotations

import json
import logging

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from apps.composer.models import PlatformPost
from apps.members.decorators import require_permission
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace

from . import overview, services
from .metrics import PLATFORM_COLOR, PLATFORM_PRIMARY

logger = logging.getLogger(__name__)

RANGE_CHOICES = (7, 30, 90)
DEFAULT_RANGE = 30


@login_required
@require_permission("view_analytics")
@require_GET
def analytics_status(request, workspace_id, account_id):
    workspace = _get_workspace(request, workspace_id)
    account = get_object_or_404(SocialAccount, pk=account_id, workspace=workspace, platform="instagram")
    return render(request, "analytics/_instagram_status.html", {"account": account, "workspace_id": workspace.id})


def _get_workspace(request, workspace_id):
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not WorkspaceMembership.objects.filter(user=request.user, workspace=workspace).exists():
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


def _analytics_accounts(workspace, enabled_platforms):
    """Every connected account in the workspace, annotated with why (if at all)
    analytics is unavailable for it.

    Deliberately unfiltered by platform: an account whose platform is switched
    off in ``AnalyticsPlatformConfig`` used to be dropped here, so it vanished
    from the account switcher with nothing anywhere saying why. It stays in the
    list now and carries its verdict, which the switcher and the page body both
    render.
    """
    accounts = list(
        SocialAccount.objects.filter(
            workspace=workspace,
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        ).order_by("platform", "account_name")
    )
    for account in accounts:
        verdict = services.analytics_availability(account.platform, enabled_platforms)
        account.analytics_verdict = verdict
        account.analytics_unavailable_reason = verdict.message if verdict else None
    return accounts


def _preferred_account(accounts):
    """The account to land on: the first with working analytics, else the first.

    Shared by the index redirect and the unknown-``account_id`` fallback so the
    two ways of arriving without a specific account agree. Falling back to
    ``accounts[0]`` rather than the no-accounts page means a workspace whose
    only account is unavailable still gets the page explaining why.
    """
    return next((a for a in accounts if a.analytics_verdict is None), accounts[0])


def _parse_range(value: str | None) -> int:
    try:
        n = int(value or DEFAULT_RANGE)
    except (TypeError, ValueError):
        return DEFAULT_RANGE
    return n if n in RANGE_CHOICES else DEFAULT_RANGE


def _parse_days_filter(value: str | None) -> int | None:
    """Parse the All-posts table's date filter: 7|30|90 or "all"."""
    if value is None or value in ("", "all"):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n in RANGE_CHOICES else None


def _parse_page(value: str | None) -> int:
    """Coerce ``?page=`` into a positive int, defaulting to 1 on bad input.

    Without this, a request like ``?page=abc`` raises ValueError and 500s
    before ``all_posts_for()`` can clamp it.
    """
    try:
        n = int(value or "1")
    except (TypeError, ValueError):
        return 1
    return max(1, n)


@login_required
@require_permission("view_analytics")
def analytics_index(request: HttpRequest, workspace_id) -> HttpResponse:
    """Landing route: the all-channels overview (DROIX).

    A workspace with a single channel has nothing to put side by side, so it
    goes straight to that channel's page, as every workspace used to.
    """
    workspace = _get_workspace(request, workspace_id)
    enabled = AnalyticsPlatformConfig.enabled_platforms()
    if not enabled:
        raise Http404("Analytics is disabled.")
    accounts = _analytics_accounts(workspace, enabled)
    if not accounts:
        return render(
            request,
            "analytics/no_accounts.html",
            {"workspace": workspace},
        )
    if len(accounts) == 1:
        return redirect("analytics:account", workspace_id=workspace.id, account_id=accounts[0].id)

    days = _parse_range(request.GET.get("range"))
    metric = request.GET.get("metric")
    if metric not in overview.OVERVIEW_METRICS:
        metric = overview.DEFAULT_METRIC
    sort = request.GET.get("sort")
    if sort not in overview.SORT_KEYS:
        sort = metric
    descending = request.GET.get("dir", "asc" if sort == "name" else "desc") != "asc"

    data = overview.build(accounts, days, enabled)
    total = data["totals"][metric]
    context = {
        "workspace": workspace,
        "accounts": accounts,
        "active_account": None,
        "days": days,
        "range_choices": RANGE_CHOICES,
        "primary_color": "var(--primary)",
        "content_noun": "post",
        "overview": data,
        "tiles": [
            {"key": key, "label": label, "figure": data["totals"][key], "counted": data["counted"][key]}
            for key, label in overview.OVERVIEW_METRICS.items()
        ],
        "metric": metric,
        "metric_label": overview.OVERVIEW_METRICS[metric],
        "metric_total": total,
        "metric_counted": data["counted"][metric],
        "chips": [{"key": key, "label": label} for key, label in overview.OVERVIEW_METRICS.items()],
        "bars": overview.ranked_bars(data["rows"], metric),
        "rows": overview.sort_rows(data["rows"], sort, descending),
        "sort": sort,
        "sort_dir": "desc" if descending else "asc",
        "headers": [
            {
                "key": key,
                "label": label,
                "active": key == sort,
                # A second click on the sorted column turns it round.
                "next_dir": "asc" if (key == sort and descending) or (key != sort and key == "name") else "desc",
            }
            for key, label in (
                ("name", "Channel"),
                ("audience", "Followers"),
                ("followers", "New followers"),
                ("posts", "Posts"),
                ("views", "Views"),
                ("engagements", "Engagements"),
                ("rate", "Engagement rate"),
            )
        ],
        "chart_series_json": json.dumps([round(v, 4) for v in total.current_series]),
        "chart_previous_json": json.dumps([round(v, 4) for v in total.previous_series]),
        "chart_labels_json": json.dumps(data["labels"]),
    }
    return render(request, "analytics/overview.html", context)


@login_required
@require_permission("view_analytics")
def analytics_account(request: HttpRequest, workspace_id, account_id) -> HttpResponse:
    """Main analytics page for one connected SocialAccount."""
    workspace = _get_workspace(request, workspace_id)
    enabled = AnalyticsPlatformConfig.enabled_platforms()
    if not enabled:
        raise Http404("Analytics is disabled.")

    accounts = _analytics_accounts(workspace, enabled)
    if not accounts:
        return render(request, "analytics/no_accounts.html", {"workspace": workspace})

    account = next((a for a in accounts if str(a.id) == str(account_id)), None)
    if account is None:
        return redirect("analytics:account", workspace_id=workspace.id, account_id=_preferred_account(accounts).id)

    days = _parse_range(request.GET.get("range"))
    primary_color = "var(--primary)"  # locked in chat — design's locked accent

    has_any_post = PlatformPost.objects.filter(
        social_account=account,
        status=PlatformPost.Status.PUBLISHED,
    ).exists()

    # Empty / "freshly connected" state: no published posts AND no snapshot rows.
    from .models import AccountInsightsSnapshot

    has_snapshots = AccountInsightsSnapshot.objects.filter(social_account=account).exists()
    youtube_bundle = services.account_analytics_bundle(account, days) if account.platform == "youtube" else None
    if youtube_bundle is not None:
        has_snapshots = has_snapshots or bool(youtube_bundle["native_current"])
    is_fresh = not has_any_post and not has_snapshots
    # Every gate comes from the one shared predicate, which also reports which
    # of them fired — only the admin-disabled one has a fix to offer (enable,
    # then reconnect), so the template needs the cause, not just the message.
    verdict = account.analytics_verdict
    analytics_unavailable = verdict is not None

    context: dict = {
        "workspace": workspace,
        "active_account": account,
        "accounts": accounts,
        "days": days,
        "range_choices": RANGE_CHOICES,
        "primary_color": primary_color,
        "platform_color": PLATFORM_COLOR.get(account.platform, "var(--primary)"),
        # Copy for the "calculated by BrightBean" labels on derived metrics.
        "platform_name": services.platform_name(account),
        "content_noun": services.content_noun(account),
        "is_fresh": is_fresh,
        "reporting_period": youtube_bundle["reporting_period"] if youtube_bundle is not None else None,
        # An unavailable platform gets its own reconnect instructions inside
        # the empty state, so suppressing the scope banner here keeps one set
        # of instructions on screen instead of two competing ones.
        "analytics_needs_reconnect": account.analytics_needs_reconnect and not analytics_unavailable,
        "analytics_unavailable": analytics_unavailable,
        "analytics_unavailable_notice": verdict.message if verdict else "",
        "analytics_disabled_by_admin": bool(verdict and verdict.cause == services.CAUSE_DISABLED),
    }

    if analytics_unavailable:
        table = services.all_posts_for(
            account,
            days_filter=_parse_days_filter(request.GET.get("table_range")),
            sort_key="date",
            sort_dir=request.GET.get("dir", "desc"),
            type_filter=request.GET.get("type", "all"),
            page=_parse_page(request.GET.get("page")),
        )
        # Strip metric columns — they'd all be 0 and contradict the
        # "analytics aren't available" notice above the table.
        table["metric_labels"] = []
        context["table"] = table
        if request.headers.get("HX-Request") and request.GET.get("partial") == "table":
            return render(request, "analytics/_post_table.html", context)
        if request.headers.get("HX-Request") and request.GET.get("partial") == "page":
            return render(request, "analytics/_page.html", context)
        return render(request, "analytics/index.html", context)

    if is_fresh:
        if request.headers.get("HX-Request") and request.GET.get("partial") == "page":
            return render(request, "analytics/_page.html", context)
        return render(request, "analytics/index.html", context)

    # Compute the bundle once and thread it into every consumer — the
    # post-level fallback inside the bundle is the dominant cost, and calling
    # these helpers without ``bundle`` re-runs it 3-4 times per render.
    bundle = youtube_bundle if youtube_bundle is not None else services.account_analytics_bundle(account, days)
    follower_g = services.follower_growth(account, days, bundle=bundle)
    hero_cards = services.hero_cards(account, days, bundle=bundle)
    engagement = services.engagement_card(account, days, bundle=bundle)
    chart = services.hero_chart_data(
        account,
        days,
        metric=request.GET.get("chart_metric"),
        bundle=bundle,
    )
    table = services.all_posts_for(
        account,
        days_filter=_parse_days_filter(request.GET.get("table_range", str(days))),
        sort_key=request.GET.get("sort") or PLATFORM_PRIMARY.get(account.platform),
        sort_dir=request.GET.get("dir", "desc"),
        type_filter=request.GET.get("type", "all"),
        page=_parse_page(request.GET.get("page")),
    )

    context.update(
        {
            "follower_growth": follower_g,
            "hero_cards": hero_cards,
            "engagement": engagement,
            "calculated_note": services.calculated_metrics_note(
                account, cards=hero_cards, engagement=engagement, chart=chart, growth=follower_g
            ),
            "chart": chart,
            "reporting_period": bundle.get("reporting_period"),
            # ``null`` for days not reported yet: Chart.js draws those as a gap.
            "chart_series_json": json.dumps([None if v is None else round(v, 4) for v in chart["derived"].series]),
            "chart_labels_json": json.dumps(chart["labels"]),
            "table": table,
            "search_terms": services.top_search_terms(account),
        }
    )

    if request.headers.get("HX-Request") and request.GET.get("partial") == "chart":
        return render(request, "analytics/_hero_chart.html", context)
    if request.headers.get("HX-Request") and request.GET.get("partial") == "table":
        return render(request, "analytics/_post_table.html", context)
    if request.headers.get("HX-Request") and request.GET.get("partial") == "page":
        # Full-page swap when account switcher is clicked via HTMX
        return render(request, "analytics/_page.html", context)

    return render(request, "analytics/index.html", context)


@login_required
@require_permission("view_analytics")
def post_detail(request: HttpRequest, workspace_id, post_id) -> HttpResponse:
    """HTMX-loaded payload for the slide-over post-detail drawer."""
    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(
        PlatformPost.objects.select_related("social_account", "post").prefetch_related(
            "post__media_attachments__media_asset"
        ),
        id=post_id,
        social_account__workspace=workspace,
    )
    return _render_post_detail(request, workspace, post)


def _render_post_detail(request, workspace, post, *, message: str = "", error: str = "") -> HttpResponse:
    context = services.post_detail(post)
    context.update({"workspace": workspace, "youtube_message": message, "youtube_error": error})
    if post.social_account.platform == "youtube":
        # DROIX: the video's live state, URL and embed, and its per-video
        # YouTube Analytics (retention, traffic sources, devices, …).
        from apps.publisher.youtube_readback import video_state

        from .youtube_video_reports import drawer_context

        context["youtube"] = video_state(post, tz=workspace.effective_timezone)
        context["youtube_report"] = drawer_context(post)
    return render(request, "analytics/_post_detail.html", context)


@login_required
@require_permission("view_analytics")
@require_POST
def post_youtube_refresh(request: HttpRequest, workspace_id, post_id) -> HttpResponse:
    """The drawer's "Refresh from YouTube": the video's state (1 unit) and its Analytics reports.

    Returns the re-rendered drawer. Caption tracks are left to the composer's
    refresh (they cost 50 units).
    """
    from apps.publisher import youtube_readback

    from . import youtube_video_reports

    workspace = _get_workspace(request, workspace_id)
    post = get_object_or_404(
        PlatformPost.objects.select_related("social_account", "post").prefetch_related(
            "post__media_attachments__media_asset"
        ),
        id=post_id,
        social_account__workspace=workspace,
        social_account__platform="youtube",
    )
    errors = []
    try:
        youtube_readback.refresh(post, captions=False)
    except youtube_readback.ReadbackError as exc:
        errors.append(str(exc))
    try:
        youtube_video_reports.refresh_report(post)
    except youtube_video_reports.ReportUnavailableError as exc:
        errors.append(str(exc))
    message = "" if errors else "Read from YouTube just now."
    return _render_post_detail(request, workspace, post, message=message, error=" ".join(errors))
