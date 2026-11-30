"""Models for the Unified Social Inbox (F-3.1)."""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.db.models.fields.json import KT

from apps.common.managers import WorkspaceScopedManager


class InboxMessage(models.Model):
    api_refreshed_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class MessageType(models.TextChoices):
        COMMENT = "comment", "Comment"
        MENTION = "mention", "Mention"
        DM = "dm", "Direct Message"
        REVIEW = "review", "Review"

    class Status(models.TextChoices):
        UNREAD = "unread", "Unread"
        OPEN = "open", "Open"
        RESOLVED = "resolved", "Resolved"
        ARCHIVED = "archived", "Archived"

    class Sentiment(models.TextChoices):
        POSITIVE = "positive", "Positive"
        NEUTRAL = "neutral", "Neutral"
        NEGATIVE = "negative", "Negative"

    class SentimentSource(models.TextChoices):
        AUTO = "auto", "Auto"
        MANUAL = "manual", "Manual"

    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="inbox_messages",
    )
    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="inbox_messages",
    )
    platform_message_id = models.CharField(max_length=255, db_index=True)
    message_type = models.CharField(
        max_length=20,
        choices=MessageType.choices,
        default=MessageType.COMMENT,
        db_index=True,
    )
    sender_name = models.CharField(max_length=255)
    sender_handle = models.CharField(max_length=255, blank=True, default="")
    sender_avatar_url = models.URLField(max_length=500, blank=True, default="")
    body = models.TextField(blank=True, default="")
    sentiment = models.CharField(
        max_length=10,
        choices=Sentiment.choices,
        default=Sentiment.NEUTRAL,
        db_index=True,
    )
    sentiment_source = models.CharField(
        max_length=10,
        choices=SentimentSource.choices,
        default=SentimentSource.AUTO,
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.UNREAD,
        db_index=True,
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_inbox_messages",
    )
    # Who wrote it: a customer (inbound) or our own connected account
    # (outbound — e.g. a reply the team posted in YouTube Studio, or the copy
    # of a Brightbean reply the platform hands back on the next poll).
    # Outbound rows never notify, never start an SLA clock and are stored
    # resolved.
    direction = models.CharField(
        max_length=10,
        choices=Direction.choices,
        default=Direction.INBOUND,
        db_index=True,
    )
    # The THREAD ROOT, not the immediate parent: every non-root row of a
    # conversation points straight at its root (YouTube/Meta: the top-level
    # comment; DMs: the earliest stored message of the conversation). Roots
    # are NULL. A reply whose root is not stored yet stays NULL until the
    # root arrives and adopts it — see ``apps.inbox.threads``.
    parent_message = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="thread_replies",
    )
    # Maintained on ROOT rows only: the newest activity anywhere in the thread
    # (root/children ``received_at``, sent InboxReply ``sent_at``). NULL on
    # non-root rows. The feed orders by it.
    last_activity_at = models.DateTimeField(null=True, blank=True, db_index=True)
    related_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbox_messages",
    )
    extra = models.JSONField(default=dict, blank=True)
    received_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "inbox_message"
        ordering = ["-received_at"]
        unique_together = [("social_account", "platform_message_id")]
        indexes = [
            models.Index(
                fields=["workspace", "status", "-received_at"],
                name="inbox_msg_ws_status_recv",
            ),
            models.Index(
                fields=["workspace", "assigned_to", "status"],
                name="inbox_msg_ws_assign_status",
            ),
            models.Index(
                fields=["workspace", "social_account", "-received_at"],
                name="inbox_msg_ws_account_recv",
            ),
            # The threaded feed: roots of a workspace, newest activity first.
            models.Index(
                F("workspace"),
                F("last_activity_at").desc(nulls_last=True),
                name="inbox_msg_ws_root_activity",
                condition=Q(parent_message__isnull=True),
            ),
            # Thread linking looks rows up by the platform parent / conversation
            # they name (and ``_stored_reply_counts`` counts by parent).
            models.Index(F("social_account"), KT("extra__parent_id"), name="inbox_msg_account_parent_id"),
            models.Index(F("social_account"), KT("extra__conversation_id"), name="inbox_msg_account_conv_id"),
        ]

    def __str__(self):
        return f"{self.get_message_type_display()} from {self.sender_name}"

    @property
    def platform(self):
        return self.social_account.platform

    @property
    def is_outbound(self) -> bool:
        return self.direction == self.Direction.OUTBOUND

    @property
    def is_thread_root(self) -> bool:
        return self.parent_message_id is None

    @property
    def attachments(self):
        from providers.meta_messaging import normalize_attachments

        extra = self.extra or {}
        return normalize_attachments(extra.get("attachments", (extra.get("message") or {}).get("attachments", [])))


class InboxReply(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    inbox_message = models.ForeignKey(
        InboxMessage,
        on_delete=models.CASCADE,
        related_name="replies",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="inbox_replies",
    )
    body = models.TextField()
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.DRAFT,
        db_index=True,
    )
    platform_reply_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    send_error = models.TextField(blank=True, default="")
    # ``sent_at`` is null until the reply is actually delivered to the platform;
    # a row now exists in ``draft``/``failed`` states before any send happens.
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inbox_reply"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.get_status_display()} reply by {self.author} ({self.created_at:%Y-%m-%d %H:%M})"


class InternalNote(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    inbox_message = models.ForeignKey(
        InboxMessage,
        on_delete=models.CASCADE,
        related_name="internal_notes",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="inbox_notes",
    )
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inbox_internal_note"
        ordering = ["created_at"]

    def __str__(self):
        return f"Note by {self.author} on {self.created_at:%Y-%m-%d %H:%M}"


class YouTubeVideoMeta(models.Model):
    """Title and thumbnail of a video the inbox holds comments for.

    A copy of YouTube API data, so it is subject to the same retention as the
    comments themselves (``apps.social_accounts.youtube_compliance``):
    ``api_refreshed_at`` is the last *successful* retrieval, refreshed by the
    daily compliance check, deleted after ``DELETE_DAYS`` without a refresh,
    deleted when the video no longer exists and purged with the connection
    (FK cascade).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="youtube_video_meta",
    )
    video_id = models.CharField(max_length=64)
    title = models.CharField(max_length=500, blank=True, default="")
    thumbnail_url = models.URLField(max_length=2000, blank=True, default="")
    api_refreshed_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "inbox_youtube_video_meta"
        constraints = [
            models.UniqueConstraint(fields=["social_account", "video_id"], name="inbox_ytmeta_account_video_uniq"),
        ]

    def __str__(self):
        return f"{self.video_id}: {self.title}"

    @classmethod
    def store(cls, account, snippets: dict, now) -> None:
        """Upsert ``{video_id: {"title", "thumbnail_url"}}`` as successfully retrieved at ``now``."""
        rows = [
            YouTubeVideoMeta(
                social_account=account,
                video_id=str(video_id)[:64],
                title=str((data or {}).get("title") or "")[:500],
                thumbnail_url=str((data or {}).get("thumbnail_url") or "")[:2000],
                api_refreshed_at=now,
            )
            for video_id, data in snippets.items()
            if video_id
        ]
        if rows:
            YouTubeVideoMeta.objects.bulk_create(
                rows,
                update_conflicts=True,
                unique_fields=["social_account", "video_id"],
                update_fields=["title", "thumbnail_url", "api_refreshed_at"],
            )


class SavedReply(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="saved_replies",
    )
    title = models.CharField(max_length=255)
    body = models.TextField(
        help_text="Supports variables: {sender_name}, {account_name}, {post_url}",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_saved_replies",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = WorkspaceScopedManager()

    class Meta:
        db_table = "inbox_saved_reply"
        ordering = ["title"]

    def __str__(self):
        return self.title

    def render(self, context: dict) -> str:
        """Substitute variables in body with context values."""
        text = self.body
        for key, value in context.items():
            text = text.replace(f"{{{key}}}", str(value))
        return text


class InboxSLAConfig(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.OneToOneField(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="inbox_sla_config",
    )
    target_response_minutes = models.PositiveIntegerField(default=120)
    is_active = models.BooleanField(default=False)
    auto_resolve_on_reply = models.BooleanField(
        default=True,
        help_text="Automatically mark messages as resolved when a reply is sent.",
    )

    class Meta:
        db_table = "inbox_sla_config"

    def __str__(self):
        return f"SLA Config for {self.workspace} ({self.target_response_minutes}min)"
