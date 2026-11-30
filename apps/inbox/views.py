"""Views for the Unified Social Inbox (F-3.1)."""

import logging

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.members.decorators import require_permission
from apps.members.models import WorkspaceMembership
from apps.notifications.engine import notify
from apps.notifications.models import EventType
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

from . import services as inbox_services
from .forms import (
    AssignForm,
    BulkActionForm,
    InternalNoteForm,
    ReplyForm,
    SavedReplyForm,
    SentimentForm,
    SLAConfigForm,
    StatusForm,
)
from .models import (
    InboxMessage,
    InboxReply,
    InboxSLAConfig,
    InternalNote,
    SavedReply,
)
from .threads import annotate_threads, build_thread, mark_thread_read, message_source, message_sources, thread_root

logger = logging.getLogger(__name__)

MESSAGES_PER_PAGE = 50


def _reply_target(root, thread):
    """The message a reply is sent against.

    A comment thread is answered on its top-level comment (YouTube only
    accepts replies to a top-level comment; Meta threads under it). A DM
    conversation is answered against its latest customer message, since
    Meta's messaging window runs from the customer's last message.
    """
    if root.message_type == InboxMessage.MessageType.DM:
        inbound = [i.obj for i in thread if i.kind == "inbound"]
        if inbound:
            return inbound[-1]
    return root


def _row(root):
    """The feed row for ``root``, annotated like the feed's rows."""
    row = annotate_threads(
        InboxMessage.objects.filter(id=root.id).select_related("social_account", "assigned_to")
    ).first()
    if row is not None:
        row.source = message_source(row)
    return row


def _detail_context(workspace, message, *, actor=None, request=None):
    """Build the full context needed for the conversation panel.

    ``message`` may be any message of a conversation; the panel always shows
    the whole conversation from its root.
    """
    root = thread_root(message)
    sla_config = InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first()
    saved_replies = SavedReply.objects.for_workspace(workspace.id)
    team_members = WorkspaceMembership.objects.filter(
        workspace=workspace,
    ).select_related("user")
    thread = build_thread(root)
    draft_replies = [i.obj for i in thread if i.kind == "draft"]
    reply_target = _reply_target(root, thread)
    return {
        "workspace": workspace,
        "message": root,
        "thread": thread,
        "draft_replies": draft_replies,
        "reply_target": reply_target,
        "source": message_source(root),
        # Re-rendered out of band so the list row reflects the panel's change.
        "row": _row(root) if request is not None and getattr(request, "htmx", False) else None,
        "sla_config": sla_config,
        "saved_replies": saved_replies,
        "team_members": team_members,
        "reply_form": ReplyForm(),
        "note_form": InternalNoteForm(),
        "status_choices": InboxMessage.Status.choices,
        "reply_eligibility": inbox_services.reply_eligibility(reply_target, origin="web_inbox", actor=actor),
    }


def _get_workspace(request, workspace_id):
    """Resolve workspace and enforce membership check."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    if not request.user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    has_membership = WorkspaceMembership.objects.filter(
        user=request.user,
        workspace=workspace,
    ).exists()
    if not has_membership:
        raise PermissionDenied("You are not a member of this workspace.")
    return workspace


# --- Main Feed ---


def _filtered_threads(request, workspace, params):
    """Conversation roots matching the feed's view and filters, newest activity first."""
    qs = InboxMessage.objects.for_workspace(workspace.id).filter(parent_message__isnull=True)

    # View shortcuts
    view = params.get("view", "all")
    if view == "mine":
        qs = qs.filter(assigned_to=request.user)
    elif view == "unassigned":
        qs = qs.filter(assigned_to__isnull=True)

    platforms = [p for p in params.getlist("platform") if p]
    if platforms:
        qs = qs.filter(social_account__platform__in=platforms)

    accounts = [a for a in params.getlist("account") if a]
    if accounts:
        qs = qs.filter(social_account_id__in=accounts)

    types = [t for t in params.getlist("type") if t]
    if types:
        qs = qs.filter(message_type__in=types)

    statuses = [s for s in params.getlist("status") if s]
    if statuses:
        if "unread" in statuses:
            # A conversation is unread when any message in it is.
            unread_roots = InboxMessage.objects.filter(
                workspace=workspace, status=InboxMessage.Status.UNREAD, parent_message__isnull=False
            ).values("parent_message_id")
            qs = qs.filter(Q(status__in=statuses) | Q(id__in=unread_roots))
        else:
            qs = qs.filter(status__in=statuses)

    assigned = params.get("assigned")
    if assigned:
        qs = qs.filter(assigned_to__isnull=True) if assigned == "unassigned" else qs.filter(assigned_to_id=assigned)

    sentiments = [s for s in params.getlist("sentiment") if s]
    if sentiments:
        qs = qs.filter(sentiment__in=sentiments)

    date_from = params.get("date_from")
    if date_from:
        qs = qs.filter(received_at__date__gte=date_from)

    date_to = params.get("date_to")
    if date_to:
        qs = qs.filter(received_at__date__lte=date_to)

    q = params.get("q", "").strip()
    if q:
        # Search the whole conversation, not just its first message.
        matching_children = InboxMessage.objects.filter(
            Q(body__icontains=q) | Q(sender_name__icontains=q) | Q(sender_handle__icontains=q),
            workspace=workspace,
            parent_message__isnull=False,
        ).values("parent_message_id")
        qs = qs.filter(
            Q(body__icontains=q)
            | Q(sender_name__icontains=q)
            | Q(sender_handle__icontains=q)
            | Q(id__in=matching_children)
        )

    active_filters = {
        "platform": platforms,
        "account": accounts,
        "type": types,
        "status": statuses,
        "assigned": assigned,
        "sentiment": sentiments,
        "date_from": date_from,
        "date_to": date_to,
        "q": q,
    }
    return annotate_threads(qs.select_related("social_account", "assigned_to")), view, active_filters


def _page(qs, params):
    """One page of conversations plus the next page number (None on the last page)."""
    try:
        page = max(1, int(params.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    start = (page - 1) * MESSAGES_PER_PAGE
    rows = list(qs[start : start + MESSAGES_PER_PAGE + 1])
    next_page = page + 1 if len(rows) > MESSAGES_PER_PAGE else None
    rows = rows[:MESSAGES_PER_PAGE]
    sources = message_sources(rows)
    for row in rows:
        row.source = sources.get(row.id)
    return rows, page, next_page


@login_required
@require_permission("use_inbox")
def inbox_feed(request, workspace_id):
    """Conversation feed with filtering, paging, and split-panel layout."""
    workspace = _get_workspace(request, workspace_id)

    qs, view, active_filters = _filtered_threads(request, workspace, request.GET)
    rows, page, next_page = _page(qs, request.GET)

    # SLA config for countdown display
    sla_config = InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first()

    # Team members for assignment dropdown
    team_members = WorkspaceMembership.objects.filter(
        workspace=workspace,
    ).select_related("user")

    # Connected accounts for filter dropdown
    social_accounts = SocialAccount.objects.filter(
        workspace=workspace,
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    platform_options = sorted(
        {(a.platform, "YouTube" if a.platform == "youtube" else a.get_platform_display()) for a in social_accounts},
        key=lambda p: p[1],
    )

    query = request.GET.copy()
    query.pop("page", None)
    context = {
        "workspace": workspace,
        "inbox_messages": rows,
        "page": page,
        "next_page": next_page,
        "page_query": query.urlencode(),
        "sla_config": sla_config,
        "team_members": team_members,
        "social_accounts": social_accounts,
        "platform_options": platform_options,
        "current_view": view,
        "active_filters": active_filters,
    }

    if request.htmx:
        return render(request, "inbox/partials/_message_list.html", context)
    return render(request, "inbox/feed.html", context)


# --- Message Detail ---


@login_required
@require_permission("use_inbox")
def message_detail(request, workspace_id, message_id):
    """Message detail with thread, replies, notes, and reply composer."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(
        InboxMessage.objects.select_related("social_account", "assigned_to"),
        id=message_id,
        workspace=workspace,
    )

    root = thread_root(message)
    if mark_thread_read(root):
        root.refresh_from_db()

    context = _detail_context(workspace, root, actor=request.user, request=request)

    if request.htmx:
        return render(request, "inbox/partials/_message_panel.html", context)
    return render(request, "inbox/message_detail.html", context)


# --- Reply ---


def _get_workspace_reply(workspace, reply_id):
    return get_object_or_404(
        InboxReply.objects.select_related("inbox_message", "inbox_message__social_account", "author"),
        id=reply_id,
        inbox_message__workspace=workspace,
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def send_reply(request, workspace_id, message_id):
    """Send a reply via the platform API and record it."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = ReplyForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid reply.", status=400)

    body = form.cleaned_data["body"]
    account = message.social_account

    # A reply is only recorded if the platform accepted it. Recording it
    # regardless would show the team a sent reply the customer never got.
    try:
        reply = inbox_services.send_reply(message=message, body=body, author=request.user, origin="web_inbox")
    except Exception as exc:
        logger.warning(
            "Reply failed: message_id=%s platform=%s error_type=%s", message.id, account.platform, type(exc).__name__
        )
        response = render(
            request,
            "inbox/partials/_reply_error.html",
            {
                "platform_label": account.get_platform_display(),
                "reason": inbox_services.reply_failure_reason(exc),
            },
        )
        # htmx does not swap on a 4xx/5xx, so the failure is reported as a
        # normal swap plus a header the composer reads to keep the draft text.
        response["HX-Reply-Failed"] = "1"
        return response

    root = thread_root(message)
    context = {
        "reply": reply,
        "workspace": workspace,
        "message": root,
        "row": _row(root) if request.htmx else None,
    }
    return render(request, "inbox/partials/_reply_item.html", context)


@login_required
@require_permission("use_inbox")
@require_POST
def save_reply_draft(request, workspace_id, message_id):
    """Save a reply as a draft without sending it."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = ReplyForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid reply.", status=400)

    try:
        inbox_services.create_reply_draft(
            message=message,
            body=form.cleaned_data["body"],
            author=request.user,
        )
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)

    message.refresh_from_db()
    return render(
        request,
        "inbox/partials/_message_panel.html",
        _detail_context(workspace, message, actor=request.user, request=request),
    )


@login_required
@require_permission("reply_from_inbox")
@require_POST
def send_reply_draft(request, workspace_id, reply_id):
    """Deliver an existing draft reply to the platform."""
    workspace = _get_workspace(request, workspace_id)
    reply = _get_workspace_reply(workspace, reply_id)
    message = reply.inbox_message

    failed = False
    try:
        inbox_services.send_reply_now(reply, actor=request.user, origin="web_inbox")
    except inbox_services.ReplyStateError as exc:
        return HttpResponse(str(exc), status=409)
    except Exception:
        # The draft is kept (now in ``failed`` state) so the team can retry
        # or discard it; the re-rendered panel shows it with failed styling.
        logger.exception("Failed to send draft reply %s", reply.id)
        failed = True

    message.refresh_from_db()
    panel = render(
        request,
        "inbox/partials/_message_panel.html",
        _detail_context(workspace, message, actor=request.user, request=request),
    )
    if failed:
        panel["HX-Reply-Failed"] = "1"
    return panel


@login_required
@require_permission("use_inbox")
@require_POST
def discard_reply_draft(request, workspace_id, reply_id):
    """Delete a draft (or failed) reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = _get_workspace_reply(workspace, reply_id)
    message = reply.inbox_message

    try:
        inbox_services.discard_reply_draft(reply)
    except inbox_services.ReplyStateError as exc:
        return HttpResponse(str(exc), status=409)

    message.refresh_from_db()
    return render(
        request,
        "inbox/partials/_message_panel.html",
        _detail_context(workspace, message, actor=request.user, request=request),
    )


# --- Internal Note ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def add_note(request, workspace_id, message_id):
    """Add an internal note to a message."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = InternalNoteForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid note.", status=400)

    note = InternalNote.objects.create(
        inbox_message=message,
        author=request.user,
        body=form.cleaned_data["body"],
    )

    context = {"note": note, "workspace": workspace, "message": message}
    return render(request, "inbox/partials/_note_item.html", context)


# --- Assignment ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def assign_message(request, workspace_id, message_id):
    """Assign a message to a team member."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = AssignForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid assignment.", status=400)

    message = thread_root(message)
    assigned_to_id = form.cleaned_data.get("assigned_to")
    if assigned_to_id:
        # Verify the user is a workspace member
        membership = (
            WorkspaceMembership.objects.filter(workspace=workspace, user_id=assigned_to_id)
            .select_related("user")
            .first()
        )
        if not membership:
            return HttpResponse("User is not a workspace member.", status=400)
        message.assigned_to = membership.user
    else:
        message.assigned_to = None

    message.save(update_fields=["assigned_to"])

    # Notify the assignee
    if message.assigned_to and message.assigned_to != request.user:
        notify(
            user=message.assigned_to,
            event_type=EventType.NEW_INBOX_MESSAGE,
            title=f"You were assigned a {message.get_message_type_display()}",
            body=f"From {message.sender_name}: {message.body[:100]}",
            data={
                "message_id": str(message.id),
                "workspace_id": str(workspace.id),
            },
        )

    context = _detail_context(workspace, message, actor=request.user, request=request)
    return render(request, "inbox/partials/_message_panel.html", context)


# --- Status ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def change_status(request, workspace_id, message_id):
    """Change message status."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = StatusForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid status.", status=400)

    message = thread_root(message)
    message.status = form.cleaned_data["status"]
    message.save(update_fields=["status"])
    if message.status != InboxMessage.Status.UNREAD:
        mark_thread_read(message)

    context = _detail_context(workspace, message, actor=request.user, request=request)
    return render(request, "inbox/partials/_message_panel.html", context)


# --- Sentiment Override ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def change_sentiment(request, workspace_id, message_id):
    """Override sentiment manually."""
    workspace = _get_workspace(request, workspace_id)
    message = get_object_or_404(InboxMessage, id=message_id, workspace=workspace)

    form = SentimentForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid sentiment.", status=400)

    message.sentiment = form.cleaned_data["sentiment"]
    message.sentiment_source = InboxMessage.SentimentSource.MANUAL
    message.save(update_fields=["sentiment", "sentiment_source"])

    context = {"message": message, "workspace": workspace}
    return render(request, "inbox/partials/_sentiment_badge.html", context)


# --- Bulk Actions ---


@login_required
@require_permission("reply_from_inbox")
@require_POST
def bulk_action(request, workspace_id):
    """Perform bulk actions on multiple messages."""
    workspace = _get_workspace(request, workspace_id)

    form = BulkActionForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid bulk action.", status=400)

    message_ids = form.cleaned_data["message_ids"]
    action = form.cleaned_data["action"]
    value = form.cleaned_data.get("value", "")

    qs = InboxMessage.objects.filter(id__in=message_ids, workspace=workspace)
    # Rows in the feed are conversations; read/resolve/archive covers their replies.
    thread = InboxMessage.objects.filter(
        Q(id__in=message_ids) | Q(parent_message_id__in=message_ids), workspace=workspace
    )

    if action == "mark_read":
        thread.filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
    elif action == "resolve":
        qs.exclude(status=InboxMessage.Status.ARCHIVED).update(status=InboxMessage.Status.RESOLVED)
        thread.filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
    elif action == "archive":
        qs.update(status=InboxMessage.Status.ARCHIVED)
        thread.filter(status=InboxMessage.Status.UNREAD).update(status=InboxMessage.Status.OPEN)
    elif action == "assign" and value:
        membership = WorkspaceMembership.objects.filter(workspace=workspace, user_id=value).first()
        if membership:
            qs.update(assigned_to=membership.user)

    # Re-render the list with the filters the user is looking at (sent along
    # with the action), not an unfiltered first page.
    rows_qs, view, active_filters = _filtered_threads(request, workspace, request.POST)
    rows, page, next_page = _page(rows_qs, {"page": 1})
    query = request.POST.copy()
    for key in ("message_ids", "action", "value", "csrfmiddlewaretoken", "page"):
        query.pop(key, None)
    context = {
        "workspace": workspace,
        "inbox_messages": rows,
        "page": page,
        "next_page": next_page,
        "page_query": query.urlencode(),
        "sla_config": InboxSLAConfig.objects.filter(workspace=workspace, is_active=True).first(),
        "current_view": view,
        "active_filters": active_filters,
    }
    return render(request, "inbox/partials/_message_list.html", context)


# --- Saved Replies ---


@login_required
@require_permission("manage_workspace_settings")
def saved_replies_list(request, workspace_id):
    """List saved replies for a workspace."""
    workspace = _get_workspace(request, workspace_id)
    replies = SavedReply.objects.for_workspace(workspace.id)

    context = {"workspace": workspace, "saved_replies": replies}
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
def saved_reply_create(request, workspace_id):
    """Create a new saved reply."""
    workspace = _get_workspace(request, workspace_id)

    if request.method == "POST":
        form = SavedReplyForm(request.POST)
        if form.is_valid():
            reply = form.save(commit=False)
            reply.workspace = workspace
            reply.created_by = request.user
            reply.save()
            return redirect("inbox:saved_replies", workspace_id=workspace.id)
    else:
        form = SavedReplyForm()

    context = {"workspace": workspace, "form": form}

    if request.htmx:
        return render(request, "inbox/partials/_saved_reply_form.html", context)
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
def saved_reply_edit(request, workspace_id, reply_id):
    """Edit an existing saved reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = get_object_or_404(SavedReply, id=reply_id, workspace=workspace)

    if request.method == "POST":
        form = SavedReplyForm(request.POST, instance=reply)
        if form.is_valid():
            form.save()
            return redirect("inbox:saved_replies", workspace_id=workspace.id)
    else:
        form = SavedReplyForm(instance=reply)

    context = {"workspace": workspace, "form": form, "saved_reply": reply}

    if request.htmx:
        return render(request, "inbox/partials/_saved_reply_form.html", context)
    return render(request, "inbox/saved_replies.html", context)


@login_required
@require_permission("manage_workspace_settings")
@require_POST
def saved_reply_delete(request, workspace_id, reply_id):
    """Delete a saved reply."""
    workspace = _get_workspace(request, workspace_id)
    reply = get_object_or_404(SavedReply, id=reply_id, workspace=workspace)
    reply.delete()
    return redirect("inbox:saved_replies", workspace_id=workspace.id)


# --- SLA Config ---


@login_required
@require_permission("manage_workspace_settings")
def sla_config(request, workspace_id):
    """Configure SLA settings for inbox."""
    workspace = _get_workspace(request, workspace_id)
    config, _created = InboxSLAConfig.objects.get_or_create(
        workspace=workspace,
        defaults={"target_response_minutes": 120, "is_active": False},
    )

    if request.method == "POST":
        form = SLAConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            return redirect("inbox:feed", workspace_id=workspace.id)
    else:
        form = SLAConfigForm(instance=config)

    context = {"workspace": workspace, "form": form, "config": config}
    return render(request, "inbox/sla_config.html", context)
