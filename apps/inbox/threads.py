"""Conversation threads for the Social Inbox.

``InboxMessage`` rows are stored flat, one per platform comment or DM, and
grouped into threads through ``parent_message``, which always names the
thread ROOT (never an intermediate parent):

* YouTube / Meta comments: the top-level comment. A Meta reply-of-a-reply
  still points at the top-level comment.
* DMs: the earliest stored message of the conversation (rows sharing
  ``extra.conversation_id`` or the customer's ``extra.sender_id``).

Roots have ``parent_message`` NULL and carry ``last_activity_at``.

This module has two halves: the ingest side (``link_to_thread``,
``touch_thread``, ``recompute_last_activity``), called by the sync engine,
webhooks and the reply service; and the read side (``thread_root``,
``build_thread``, ``message_source(s)``, ``annotate_threads``) the views use.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Greatest

from .models import InboxMessage, InboxReply, InternalNote, YouTubeVideoMeta

if TYPE_CHECKING:
    from apps.composer.models import PlatformPost
    from apps.social_accounts.models import SocialAccount

YOUTUBE_WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
# Public thumbnail URL pattern: needs no API call, so it is not an API copy.
YOUTUBE_THUMBNAIL_FALLBACK = "https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"

# Meta threads one level deep today; the walk is bounded in case a platform
# ever reports deeper chains (or a malformed cycle).
_MAX_ADOPTION_DEPTH = 5


# ---------------------------------------------------------------------------
# Ingest side
# ---------------------------------------------------------------------------


def platform_parent_id(message: InboxMessage) -> str:
    """The platform id of the comment this row replies to, or ``""``.

    Ignores a ``parent_id`` that names the row itself or the post (Facebook
    reports the post id there for top-level comments on some paths).
    """
    extra = message.extra or {}
    parent_id = str(extra.get("parent_id") or "")
    if not parent_id:
        return ""
    if parent_id in {
        message.platform_message_id,
        str(extra.get("post_id") or ""),
        str(extra.get("stored_post_id") or ""),
    }:
        return ""
    return parent_id


def conversation_id(message: InboxMessage) -> str:
    if message.message_type != InboxMessage.MessageType.DM:
        return ""
    return str((message.extra or {}).get("conversation_id") or "")


def dm_counterpart_id(message: InboxMessage) -> str:
    """The customer's platform-scoped id on a DM (``extra.sender_id``).

    Meta's webhook deliveries usually carry no ``conversation_id``, while the
    poll does. A Page/IG account has exactly one conversation per customer,
    so the customer's id ties the two paths' rows to the same thread.
    """
    if message.message_type != InboxMessage.MessageType.DM:
        return ""
    return str((message.extra or {}).get("sender_id") or "")


def link_to_thread(message: InboxMessage) -> InboxMessage:
    """Place a freshly stored row in its thread and return the thread root.

    Sets ``message.parent_message`` (saved), adopts orphans that were waiting
    for this row, and re-roots a DM conversation when an earlier message
    turns up later. ``last_activity_at`` is maintained for the root.
    """
    if conversation_id(message) or dm_counterpart_id(message):
        return _link_dm(message)
    return _link_comment(message)


def _link_comment(message: InboxMessage) -> InboxMessage:
    parent_id = platform_parent_id(message)
    root: InboxMessage | None = message
    if parent_id:
        parent = (
            InboxMessage.objects.filter(social_account_id=message.social_account_id, platform_message_id=parent_id)
            .exclude(pk=message.pk)
            .select_related("parent_message")
            .first()
        )
        if parent is None:
            root = None  # orphan: adopted when its parent arrives
        else:
            root = parent.parent_message or parent
            if root.pk == message.pk:  # a malformed cycle; keep this row a root
                root = message

    new_parent_id = None if root is None or root.pk == message.pk else root.pk
    if message.parent_message_id != new_parent_id:
        message.parent_message_id = new_parent_id
        message.last_activity_at = None if new_parent_id else message.last_activity_at
        message.save(update_fields=["parent_message", "last_activity_at"])

    if root is None:
        return message

    adopted = _adopt_orphans(message, root)
    if root.pk == message.pk or adopted:
        recompute_last_activity(root)
    else:
        touch_thread(root, message.received_at)
    root.refresh_from_db(fields=["last_activity_at", "status"])
    return root


def _adopt_orphans(message: InboxMessage, root: InboxMessage) -> bool:
    """Point rows waiting on ``message`` (directly or transitively) at ``root``."""
    adopted = False
    # Rows that treated this one as their root (it has just become a child).
    if root.pk != message.pk:
        adopted |= bool(InboxMessage.objects.filter(parent_message_id=message.pk).update(parent_message_id=root.pk))

    frontier = [message.platform_message_id]
    for _ in range(_MAX_ADOPTION_DEPTH):
        orphans = list(
            InboxMessage.objects.alias(platform_parent=KT("extra__parent_id"))
            .filter(
                social_account_id=message.social_account_id,
                parent_message__isnull=True,
                platform_parent__in=frontier,  # served by inbox_msg_account_parent_id
            )
            .exclude(pk=root.pk)
            .values_list("pk", "platform_message_id")
        )
        if not orphans:
            break
        InboxMessage.objects.filter(pk__in=[pk for pk, _ in orphans]).update(
            parent_message_id=root.pk, last_activity_at=None
        )
        adopted = True
        frontier = [pmid for _, pmid in orphans]
    return adopted


def _link_dm(message: InboxMessage) -> InboxMessage:
    same_thread = Q()
    if conversation_id(message):
        same_thread |= Q(conversation=conversation_id(message))
    if dm_counterpart_id(message):
        same_thread |= Q(counterpart=dm_counterpart_id(message))
    conversation = InboxMessage.objects.alias(
        conversation=KT("extra__conversation_id"), counterpart=KT("extra__sender_id")
    ).filter(
        same_thread,
        social_account_id=message.social_account_id,
        message_type=InboxMessage.MessageType.DM,
    )
    root = conversation.order_by("received_at", "created_at", "pk").first() or message
    changed_root = False
    if root.parent_message_id is not None:
        InboxMessage.objects.filter(pk=root.pk).update(parent_message=None)
        root.parent_message_id = None
        changed_root = True
    changed_root |= bool(
        conversation.exclude(pk=root.pk)
        .filter(Q(parent_message__isnull=True) | ~Q(parent_message_id=root.pk))
        .update(parent_message_id=root.pk, last_activity_at=None)
    )
    message.refresh_from_db(fields=["parent_message", "last_activity_at"])
    if changed_root or root.pk == message.pk:
        recompute_last_activity(root)
    else:
        touch_thread(root, message.received_at)
    root.refresh_from_db(fields=["last_activity_at", "status"])
    return root


def touch_thread(root: InboxMessage, at: datetime | None) -> None:
    """Raise the root's ``last_activity_at`` to ``at`` (never lowers it)."""
    if at is None:
        return
    InboxMessage.objects.filter(pk=root.pk).update(
        last_activity_at=Greatest(Coalesce(F("last_activity_at"), F("received_at")), Value(at))
    )


def recompute_last_activity(root: InboxMessage) -> None:
    """Set the root's ``last_activity_at`` from scratch (root, children, sent replies)."""
    child_max = InboxMessage.objects.filter(parent_message_id=root.pk).aggregate(m=Max("received_at"))["m"]
    reply_max = InboxReply.objects.filter(
        Q(inbox_message_id=root.pk) | Q(inbox_message__parent_message_id=root.pk),
        status=InboxReply.Status.SENT,
    ).aggregate(m=Max("sent_at"))["m"]
    received = InboxMessage.objects.filter(pk=root.pk).values_list("received_at", flat=True).first()
    candidates = [ts for ts in (received, child_max, reply_max) if ts is not None]
    if candidates:
        InboxMessage.objects.filter(pk=root.pk).update(last_activity_at=max(candidates))


def mark_thread_read(root: InboxMessage) -> int:
    """Move every UNREAD row of the thread (root and children) to OPEN."""
    root = thread_root(root)
    return InboxMessage.objects.filter(
        Q(pk=root.pk) | Q(parent_message_id=root.pk), status=InboxMessage.Status.UNREAD
    ).update(status=InboxMessage.Status.OPEN)


# ---------------------------------------------------------------------------
# Read side
# ---------------------------------------------------------------------------


def thread_root(message: InboxMessage) -> InboxMessage:
    """The root of ``message``'s thread (``message`` itself when it is a root)."""
    current = message
    for _ in range(_MAX_ADOPTION_DEPTH):
        if current.parent_message_id is None:
            return current
        current = current.parent_message  # type: ignore[assignment]
    return current


ThreadKind = Literal["inbound", "outbound", "reply", "note", "draft"]


@dataclass
class ThreadItem:
    kind: ThreadKind
    at: datetime
    obj: Any  # InboxMessage | InboxReply | InternalNote
    is_root: bool = False


def build_thread(root: InboxMessage) -> list[ThreadItem]:
    """Everything in a thread, oldest first, drafts last.

    Includes the root and its child messages, plus the InboxReply and
    InternalNote rows attached to ANY message of the thread. An outbound
    message that is the platform's copy of a Brightbean reply appears once,
    as the ``reply``. Three queries regardless of thread size.
    """
    root = thread_root(root)
    children = list(
        InboxMessage.objects.filter(parent_message_id=root.pk)
        .select_related("social_account", "assigned_to")
        .order_by("received_at", "created_at")
    )
    messages = [root, *children]
    ids = [m.pk for m in messages]
    replies = list(InboxReply.objects.filter(inbox_message_id__in=ids).select_related("author", "inbox_message"))
    notes = list(InternalNote.objects.filter(inbox_message_id__in=ids).select_related("author", "inbox_message"))

    sent_ids = {r.platform_reply_id for r in replies if r.status == InboxReply.Status.SENT and r.platform_reply_id}

    head: list[ThreadItem] = []
    items: list[ThreadItem] = []
    for message in messages:
        is_root = message.pk == root.pk
        if not is_root and message.is_outbound and message.platform_message_id in sent_ids:
            continue
        kind: ThreadKind = "outbound" if message.is_outbound else "inbound"
        (head if is_root else items).append(ThreadItem(kind=kind, at=message.received_at, obj=message, is_root=is_root))
    drafts: list[ThreadItem] = []
    for reply in replies:
        if reply.status == InboxReply.Status.SENT:
            items.append(ThreadItem(kind="reply", at=reply.sent_at or reply.created_at, obj=reply))
        else:
            drafts.append(ThreadItem(kind="draft", at=reply.created_at, obj=reply))
    for note in notes:
        items.append(ThreadItem(kind="note", at=note.created_at, obj=note))

    # The root always leads. Sorting is stable, so on equal timestamps
    # messages stay ahead of replies, and replies ahead of notes.
    items.sort(key=lambda item: item.at)
    drafts.sort(key=lambda item: item.at)
    return head + items + drafts


@dataclass
class MessageSource:
    platform: str
    kind: Literal["video", "post"]
    title: str
    thumbnail_url: str
    url: str
    related_post: PlatformPost | None
    account: SocialAccount


def message_source(message: InboxMessage) -> MessageSource | None:
    """The video/post a message (or its thread) hangs off; ``None`` for DMs."""
    return message_sources([message]).get(message.pk)


def message_sources(messages: Iterable[InboxMessage]) -> dict[uuid.UUID, MessageSource | None]:
    """``message_source`` for many messages with a fixed number of queries.

    Accounts and related posts are loaded in one query each unless already
    cached on the rows (``select_related``); YouTube video metadata in one
    query for every (account, video) pair; post media in two more.
    """
    from apps.composer.models import PlatformPost
    from apps.social_accounts.models import SocialAccount

    messages = list(messages)
    result: dict[uuid.UUID, MessageSource | None] = {}
    if not messages:
        return result

    # Accounts.
    account_ids = {m.social_account_id for m in messages if not InboxMessage.social_account.is_cached(m)}
    accounts = {a.pk: a for a in SocialAccount.objects.filter(pk__in=account_ids)} if account_ids else {}

    def account_of(m: InboxMessage) -> SocialAccount:
        if InboxMessage.social_account.is_cached(m):
            return m.social_account
        return accounts[m.social_account_id]

    candidates = [m for m in messages if m.message_type != InboxMessage.MessageType.DM]

    # Related posts, with what the title/thumbnail fallbacks read.
    post_ids = {m.related_post_id for m in candidates if m.related_post_id}
    posts: dict[Any, PlatformPost] = {}
    if post_ids:
        posts = {
            p.pk: p
            for p in PlatformPost.objects.filter(pk__in=post_ids)
            .select_related("post")
            .prefetch_related("post__media_attachments__media_asset")
        }
    override_assets = _override_assets(posts.values())

    # YouTube video metadata.
    pairs = {
        (m.social_account_id, str((m.extra or {}).get("video_id") or ""))
        for m in candidates
        if account_of(m).platform == "youtube"
    }
    pairs = {p for p in pairs if p[1]}
    metas: dict[tuple[Any, str], YouTubeVideoMeta] = {}
    if pairs:
        rows = YouTubeVideoMeta.objects.filter(
            social_account_id__in={a for a, _ in pairs}, video_id__in={v for _, v in pairs}
        )
        metas = {(r.social_account_id, r.video_id): r for r in rows}

    for m in messages:
        if m.message_type == InboxMessage.MessageType.DM:
            result[m.pk] = None
            continue
        account = account_of(m)
        post = posts.get(m.related_post_id) if m.related_post_id else None
        extra = m.extra or {}
        if account.platform == "youtube":
            video_id = str(extra.get("video_id") or "")
            if not video_id:
                result[m.pk] = None
                continue
            meta = metas.get((m.social_account_id, video_id))
            title = (post.effective_title if post else "") or (meta.title if meta else "")
            result[m.pk] = MessageSource(
                platform="youtube",
                kind="video",
                title=title or "",
                thumbnail_url=(meta.thumbnail_url if meta else "")
                or YOUTUBE_THUMBNAIL_FALLBACK.format(video_id=video_id),
                url=YOUTUBE_WATCH_URL.format(video_id=video_id),
                related_post=post,
                account=account,
            )
            continue

        url = str(extra.get("post_permalink_url") or extra.get("permalink_url") or "")
        caption = str(extra.get("post_caption") or "")
        picture = str(extra.get("post_picture_url") or "")
        if not (url or caption or picture or post or extra.get("post_id")):
            result[m.pk] = None
            continue
        if post is not None:
            caption = caption or (post.effective_caption_snippet or "")
            picture = picture or _post_thumbnail(post, override_assets)
            post_extra = post.platform_extra or {}
            url = url or str(post_extra.get("permalink_url") or post_extra.get("url") or "")
        result[m.pk] = MessageSource(
            platform=account.platform,
            kind="post",
            title=_snippet(caption),
            thumbnail_url=picture,
            url=url,
            related_post=post,
            account=account,
        )
    return result


def _snippet(text: str, limit: int = 100) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _override_assets(posts: Iterable[PlatformPost]) -> dict[str, Any]:
    """First override MediaAsset of each post that has one, in one query."""
    from apps.media_library.models import MediaAsset

    first_ids = {str(p.media_override_ids[0]) for p in posts if p.media_override_ids}
    if not first_ids:
        return {}
    return {str(a.pk): a for a in MediaAsset.objects.filter(pk__in=first_ids)}


def _asset_thumbnail(asset: Any) -> str:
    if asset is None:
        return ""
    try:
        if asset.thumbnail:
            return str(asset.thumbnail.url)
        if asset.is_image and asset.file:
            return str(asset.file.url)
    except ValueError:
        return ""
    return ""


def _post_thumbnail(post: PlatformPost, override_assets: dict[str, Any]) -> str:
    if post.media_override_ids:
        return _asset_thumbnail(override_assets.get(str(post.media_override_ids[0])))
    attachments = sorted(post.post.media_attachments.all(), key=lambda pm: pm.position)
    return _asset_thumbnail(attachments[0].media_asset) if attachments else ""


def annotate_threads(queryset: QuerySet[InboxMessage] | None = None) -> QuerySet[InboxMessage]:
    """Thread roots of ``queryset`` annotated for the feed.

    * ``reply_count``: child messages (inbound + outbound, minus platform
      copies of Brightbean replies) plus sent InboxReply rows anywhere in the
      thread.
    * ``has_unread``: the root or any child is UNREAD.

    Ordered by ``-last_activity_at`` (nulls last), then ``-received_at``.
    Annotations are correlated subqueries, so the result can still be
    filtered (including on the annotations), sliced and paginated, and
    ``select_related`` on the input survives.
    """
    qs = queryset if queryset is not None else InboxMessage.objects.all()
    duplicate_of_reply = InboxReply.objects.filter(
        status=InboxReply.Status.SENT,
        platform_reply_id=OuterRef("platform_message_id"),
        inbox_message__social_account_id=OuterRef("social_account_id"),
    ).exclude(platform_reply_id="")
    child_count = (
        InboxMessage.objects.filter(parent_message_id=OuterRef("pk"))
        .filter(~Exists(duplicate_of_reply))
        .order_by()
        .values("parent_message_id")
        .annotate(n=Count("pk"))
        .values("n")[:1]
    )
    sent_count = (
        InboxReply.objects.filter(status=InboxReply.Status.SENT)
        .filter(Q(inbox_message_id=OuterRef("pk")) | Q(inbox_message__parent_message_id=OuterRef("pk")))
        .order_by()
        .annotate(g=Value(1))
        .values("g")
        .annotate(n=Count("pk"))
        .values("n")[:1]
    )
    unread_child = InboxMessage.objects.filter(parent_message_id=OuterRef("pk"), status=InboxMessage.Status.UNREAD)
    return (
        qs.filter(parent_message__isnull=True)
        .annotate(
            reply_count=Coalesce(Subquery(child_count, output_field=IntegerField()), 0)
            + Coalesce(Subquery(sent_count, output_field=IntegerField()), 0),
            has_unread=Case(
                When(Q(status=InboxMessage.Status.UNREAD) | Exists(unread_child), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .order_by(F("last_activity_at").desc(nulls_last=True), "-received_at")
    )
