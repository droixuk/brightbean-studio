"""The Reputation page: mentions of a workspace's brands found outside its own accounts."""

from __future__ import annotations

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.members.decorators import require_permission
from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace
from providers.reddit import MAX_WATCHED_SUBREDDITS, clean_subreddit_name

from .forms import BrandMonitorForm
from .models import BrandMonitor, Mention, MutedThread
from .monitor import reddit_account_for
from .tasks import check_brand_monitor

PAGE_SIZE = 30
# "Check now" spends API requests; this is how soon it may be pressed again.
CHECK_COOLDOWN = timedelta(minutes=10)
STATUS_TABS = [
    ("new", "New"),
    ("reviewed", "Reviewed"),
    ("dismissed", "Dismissed"),
    ("upvoted", "Upvoted"),
    ("all", "All"),
]


# Owners and managers. ``manage_workspace_settings`` would leave managers out,
# who are the ones told about new mentions and who handle them.
CONFIGURE_PERMISSION = "manage_social_accounts"


def _workspace(request, workspace_id) -> Workspace:
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not WorkspaceMembership.objects.filter(user=request.user, workspace=workspace).exists():
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


def _monitor(workspace) -> BrandMonitor:
    monitor, _created = BrandMonitor.objects.get_or_create(workspace=workspace)
    return monitor


def _permissions(request) -> dict:
    membership = getattr(request, "workspace_membership", None)
    return membership.effective_permissions if membership else {}


def _muted_ids(workspace) -> set[str]:
    return set(MutedThread.objects.filter(workspace=workspace).values_list("thread_id", flat=True))


def _filters(request) -> dict:
    status = request.GET.get("status", "")
    thread = request.GET.get("thread", "").strip()[:64]
    if status not in dict(STATUS_TABS):
        # A link to one discussion shows all of it, read or not.
        status = "all" if thread else "new"
    sentiment = request.GET.get("sentiment", "")
    kind = request.GET.get("kind", "")
    return {
        "status": status,
        "thread": thread,
        "community": request.GET.get("community", "").strip()[:100],
        "term": request.GET.get("term", "").strip()[:100],
        "sentiment": sentiment if sentiment in Mention.Sentiment.values else "",
        "kind": kind if kind in Mention.Kind.values else "",
    }


def _filtered(workspace, filters: dict):
    mentions = Mention.objects.filter(workspace=workspace)
    if filters["status"] == "upvoted":
        mentions = mentions.filter(upvoted_at__isnull=False)
    elif filters["status"] != "all":
        mentions = mentions.filter(status=filters["status"])
    if filters["thread"]:
        mentions = mentions.filter(thread_id=filters["thread"])
    if filters["community"]:
        mentions = mentions.filter(community__iexact=filters["community"])
    if filters["sentiment"]:
        mentions = mentions.filter(sentiment=filters["sentiment"])
    if filters["kind"]:
        mentions = mentions.filter(kind=filters["kind"])
    if filters["term"]:
        mentions = mentions.filter(matched_terms__contains=[filters["term"]])
    return mentions


@login_required
@require_permission("view_analytics")
def index(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    monitor = _monitor(workspace)
    filters = _filters(request)
    page = Paginator(_filtered(workspace, filters).select_related("upvoted_by"), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    muted = _muted_ids(workspace)
    icons = monitor.term_icons
    for mention in page.object_list:
        mention.thread_is_muted = mention.thread_id in muted
        mention.term_labels = [(term, icons.get(term, "")) for term in mention.matched_terms]

    counts = dict(Mention.objects.filter(workspace=workspace).values_list("status").annotate(n=Count("id")))
    counts["all"] = sum(counts.values())
    counts["upvoted"] = Mention.objects.filter(workspace=workspace, upvoted_at__isnull=False).count()
    query = request.GET.copy()
    query.pop("page", None)
    permissions = _permissions(request)
    context = {
        "workspace": workspace,
        "monitor": monitor,
        "page": page,
        "filters": filters,
        "tabs": [(value, label, counts.get(value, 0)) for value, label in STATUS_TABS],
        "communities": list(
            Mention.objects.filter(workspace=workspace)
            .values_list("community", flat=True)
            .order_by("community")
            .distinct()
        ),
        "terms": monitor.terms,
        "sentiments": Mention.Sentiment.choices,
        "kinds": Mention.Kind.choices,
        "query_string": query.urlencode(),
        "has_reddit_account": reddit_account_for(workspace) is not None,
        "can_triage": permissions.get("use_inbox", False),
        "can_configure": permissions.get(CONFIGURE_PERMISSION, False),
        "thread_filter_title": (
            Mention.objects.filter(workspace=workspace, thread_id=filters["thread"])
            .values_list("thread_title", flat=True)
            .first()
            if filters["thread"]
            else ""
        ),
    }
    return render(request, "reputation/index.html", context)


@login_required
@require_permission("use_inbox")
@require_POST
def set_status(request, workspace_id, mention_id):
    workspace = _workspace(request, workspace_id)
    mention = get_object_or_404(Mention, pk=mention_id, workspace=workspace)
    status = request.POST.get("status", "")
    if status not in Mention.Status.values:
        return HttpResponse("Unknown status", status=400)
    mention.status = status
    mention.reviewed_at = None if status == Mention.Status.NEW else timezone.now()
    mention.reviewed_by = None if status == Mention.Status.NEW else request.user
    mention.save(update_fields=["status", "reviewed_at", "reviewed_by"])
    return _back(request, workspace)


@login_required
@require_permission("use_inbox")
@require_POST
def set_upvoted(request, workspace_id, mention_id):
    """Record that the team upvoted a mention, or take that back. Nothing is sent to Reddit."""
    workspace = _workspace(request, workspace_id)
    mention = get_object_or_404(Mention, pk=mention_id, workspace=workspace)
    upvoted = request.POST.get("upvoted") == "1"
    mention.upvoted_at = timezone.now() if upvoted else None
    mention.upvoted_by = request.user if upvoted else None
    mention.save(update_fields=["upvoted_at", "upvoted_by"])
    return _back(request, workspace, anchor=f"#mention-{mention.pk}")


@login_required
@require_permission("use_inbox")
@require_POST
def review_all(request, workspace_id):
    """Mark every new mention the current filters show as reviewed."""
    workspace = _workspace(request, workspace_id)
    filters = _filters(request)
    filters["status"] = "new"
    updated = _filtered(workspace, filters).update(
        status=Mention.Status.REVIEWED, reviewed_at=timezone.now(), reviewed_by=request.user
    )
    messages.success(request, f"Marked {updated} mention{'' if updated == 1 else 's'} as reviewed.")
    return _back(request, workspace)


@login_required
@require_permission("use_inbox")
@require_POST
def mute_thread(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    thread_id = request.POST.get("thread_id", "").strip()[:64]
    mention = Mention.objects.filter(workspace=workspace, thread_id=thread_id).order_by("published_at").first()
    if mention is None:
        return HttpResponse("Unknown discussion", status=404)
    MutedThread.objects.get_or_create(
        workspace=workspace,
        platform=mention.platform,
        thread_id=thread_id,
        defaults={"title": mention.thread_title or mention.title, "muted_by": request.user},
    )
    messages.success(request, "Muted. New mentions in that discussion are still collected, without notifications.")
    return _back(request, workspace)


@login_required
@require_permission("use_inbox")
@require_POST
def unmute_thread(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    MutedThread.objects.filter(workspace=workspace, thread_id=request.POST.get("thread_id", "").strip()[:64]).delete()
    return _back(request, workspace)


@login_required
@require_permission("use_inbox")
@require_POST
def check_now(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    monitor = _monitor(workspace)
    now = timezone.now()
    if not monitor.has_terms:
        messages.error(request, "Add a keyword or a domain first.")
    elif not monitor.is_enabled:
        messages.error(request, "Monitoring is switched off for this workspace.")
    elif monitor.check_started_at or monitor.check_requested_at:
        messages.info(request, "A check is already on its way.")
    elif monitor.last_checked_at and now - monitor.last_checked_at < CHECK_COOLDOWN:
        messages.info(request, "Checked a few minutes ago. Try again a little later.")
    else:
        BrandMonitor.objects.filter(pk=monitor.pk).update(check_requested_at=now)
        check_brand_monitor(str(monitor.pk))
        messages.success(request, "Checking now. New mentions appear here in a minute or two.")
    return _back(request, workspace)


@login_required
@require_permission(CONFIGURE_PERMISSION)
@require_POST
def add_subreddit(request, workspace_id):
    """Start watching a subreddit suggested on the settings page."""
    workspace = _workspace(request, workspace_id)
    monitor = _monitor(workspace)
    name = clean_subreddit_name(request.POST.get("subreddit"))
    watched = {existing.lower() for existing in monitor.subreddits}
    if name and name.lower() not in watched and len(monitor.subreddits) < MAX_WATCHED_SUBREDDITS:
        monitor.subreddits = [*monitor.subreddits, name]
        monitor.save(update_fields=["subreddits", "updated_at"])
        messages.success(request, f"Now watching r/{name}.")
    return redirect("reputation:settings", workspace_id=workspace.id)


@login_required
@require_permission(CONFIGURE_PERMISSION)
def settings_page(request, workspace_id):
    workspace = _workspace(request, workspace_id)
    monitor = _monitor(workspace)
    if request.method == "POST":
        form = BrandMonitorForm(request.POST)
        if form.is_valid():
            form.save(monitor)
            if monitor.check_requested_at and monitor.is_enabled and monitor.has_terms:
                check_brand_monitor(str(monitor.pk))
            messages.success(request, "Saved.")
            return redirect("reputation:index", workspace_id=workspace.id)
    else:
        form = BrandMonitorForm(initial=BrandMonitorForm.initial_for(monitor))

    watched = {name.lower() for name in monitor.subreddits}
    suggestions = [
        row
        for row in Mention.objects.filter(workspace=workspace)
        .exclude(community="")
        .values("community")
        .annotate(n=Count("id"))
        .order_by("-n", "community")
        if row["community"].lower() not in watched
    ][:12]
    return render(
        request,
        "reputation/settings.html",
        {
            "workspace": workspace,
            "monitor": monitor,
            "form": form,
            "suggestions": suggestions,
            "muted_threads": MutedThread.objects.filter(workspace=workspace).order_by("-created_at")[:50],
            "reddit_account": reddit_account_for(workspace),
        },
    )


def _back(request, workspace, anchor=""):
    """Return to the page the action was taken on, filters and all."""
    target = request.POST.get("next", "")
    home = f"/workspace/{workspace.id}/reputation/"
    if not target.startswith(home) or "//" in target[1:] or "\\" in target:
        target = home
    return redirect(target + anchor)
