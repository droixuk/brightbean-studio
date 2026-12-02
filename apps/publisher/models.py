"""Publishing Engine models (F-2.4) - publish logs and rate limiting."""

import uuid

from django.db import models


class PublishLog(models.Model):
    """Log entry for every publish attempt (including retries).

    Retained for 90 days, then cleaned up by a background job.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="publish_logs",
    )
    attempt_number = models.PositiveIntegerField(default=1)
    status_code = models.IntegerField(null=True, blank=True, help_text="HTTP status from platform API.")
    response_body = models.TextField(
        blank=True,
        default="",
        help_text="Truncated response body (max 1000 chars).",
    )
    error_message = models.TextField(blank=True, default="")
    duration_ms = models.PositiveIntegerField(default=0, help_text="Request duration in milliseconds.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "publisher_publish_log"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["platform_post", "-created_at"], name="idx_publog_pp_created"),
        ]

    def __str__(self):
        return f"PublishLog(attempt={self.attempt_number}, status={self.status_code})"


class RateLimitState(models.Model):
    """Track API rate limit state per social account per platform.

    Updated from API response headers after each call.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="rate_limit_states",
    )
    platform = models.CharField(max_length=30)
    requests_remaining = models.IntegerField(default=-1, help_text="-1 means unknown.")
    window_resets_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the rate limit window resets.",
    )
    last_updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "publisher_rate_limit_state"
        unique_together = [("social_account", "platform")]

    def __str__(self):
        return f"RateLimitState({self.platform}): {self.requests_remaining} remaining"

    @property
    def is_rate_limited(self):
        """Check if we're currently rate-limited."""
        from django.utils import timezone

        if self.requests_remaining == 0 and self.window_resets_at:
            return timezone.now() < self.window_resets_at
        return False

    @property
    def can_publish(self):
        """Check if there's headroom for a publish attempt."""
        if self.requests_remaining == -1:
            return True  # Unknown - try anyway
        if self.requests_remaining > 0:
            return True
        return not self.is_rate_limited


# ---------------------------------------------------------------------------
# YouTube follow-ups (DROIX): caption tracks and playlist membership
#
# Work that can only happen once the video exists on YouTube, after a normal
# publish or an "upload now" early upload. Kept in their own tables, never in
# ``PlatformPost.platform_extra``: that field is an input channel merged into
# the publish payload, and these rows carry status (see the first_comment_*
# columns on PlatformPost for the same reasoning). Driven by
# apps.publisher.youtube_followups.
# ---------------------------------------------------------------------------


def youtube_caption_upload_to(instance, filename):
    """``youtube_captions/<platform_post>/<language>-<random>.<srt|vtt>``.

    Never the uploader's name: the extension is the one validation settled on,
    and the prefix is outside ``config.urls.PUBLIC_MEDIA_PREFIXES``, so the
    file is never served from the app's origin.
    """
    extension = "vtt" if str(filename).lower().endswith(".vtt") else "srt"
    language = "".join(ch for ch in instance.language if ch.isalnum() or ch == "-") or "caption"
    return f"youtube_captions/{instance.platform_post_id}/{language}-{uuid.uuid4().hex[:12]}.{extension}"


class YouTubeCaptionTrack(models.Model):
    """A caption file to put on a YouTube video, one per (language, name)."""

    class Status(models.TextChoices):
        # Waiting for the video to exist, for its turn, or for a retry.
        PENDING = "pending", "Pending"
        # A worker is talking to YouTube about it right now.
        UPLOADING = "uploading", "Uploading"
        UPLOADED = "uploaded", "Uploaded"
        FAILED = "failed", "Failed"
        # Removed by the user; the track is still on YouTube until the worker deletes it.
        DELETING = "deleting", "Deleting"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="youtube_caption_tracks",
    )
    language = models.CharField(max_length=20, help_text="YouTube i18nLanguages id, e.g. 'en', 'es', 'pt', 'zh-CN'.")
    name = models.CharField(max_length=150, blank=True, default="", help_text="Track name shown to viewers.")
    file = models.FileField(upload_to=youtube_caption_upload_to, max_length=500)
    original_filename = models.CharField(max_length=255, blank=True, default="")
    file_size = models.PositiveIntegerField(default=0)
    content_sha256 = models.CharField(max_length=64, blank=True, default="")
    # Hash of the file last sent to YouTube (set before the call, so after an
    # unknown outcome it says which file the lost attempt carried).
    remote_sha256 = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    youtube_caption_id = models.CharField(max_length=255, blank=True, default="")
    # The video the caption id belongs to.
    youtube_video_id = models.CharField(max_length=64, blank=True, default="")
    error = models.TextField(blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    # A failed insert whose outcome is unknown (timeout, 5xx): look for the
    # track on YouTube before inserting again, or a retry costs another 400
    # units and leaves a duplicate.
    needs_reconcile = models.BooleanField(default=False)
    uploaded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "publisher_youtube_caption_track"
        ordering = ["language", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["platform_post", "language", "name"],
                name="uniq_yt_caption_post_lang_name",
            ),
        ]

    def __str__(self):
        return f"YouTubeCaptionTrack({self.language}{f' {self.name}' if self.name else ''}): {self.status}"


class YouTubePlaylistItem(models.Model):
    """A playlist the post's YouTube video goes into, with the outcome."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ADDING = "adding", "Adding"
        ADDED = "added", "Added"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="youtube_playlist_items",
    )
    playlist_id = models.CharField(max_length=64)
    playlist_title = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    youtube_playlist_item_id = models.CharField(max_length=255, blank=True, default="")
    youtube_video_id = models.CharField(max_length=64, blank=True, default="")
    error = models.TextField(blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    added_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "publisher_youtube_playlist_item"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["platform_post", "playlist_id"],
                name="uniq_yt_playlist_post_playlist",
            ),
        ]

    def __str__(self):
        return f"YouTubePlaylistItem({self.playlist_id}): {self.status}"


class YouTubeVideoSnapshot(models.Model):
    """The latest read-back of a YouTube post's video from ``videos.list`` (DROIX).

    One row per ``PlatformPost`` whose video is on YouTube (published, or
    uploaded early with "upload now"). ``data`` is the normalized item
    (``providers.youtube.youtube_video_readback``: status, processing progress,
    file details, suggestions, statistics, content rating, localizations, …);
    ``captions`` is ``captions.list`` (ASR tracks included). Written by
    ``apps.publisher.youtube_readback`` on a quota-aware cadence and on demand.

    A copy of YouTube API data, so it follows the same retention as every other
    copy (``apps.social_accounts.youtube_compliance``): ``fetched_at`` is the
    last *successful* retrieval, a row not refreshed for ``DELETE_DAYS`` is
    deleted, a video YouTube no longer returns has its copy dropped, and the
    row goes with the post (FK cascade) when the connection is purged.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform_post = models.OneToOneField(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="youtube_snapshot",
    )
    video_id = models.CharField(max_length=64)
    data = models.JSONField(default=dict, blank=True)
    captions = models.JSONField(default=list, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    captions_fetched_at = models.DateTimeField(null=True, blank=True)
    # YouTube stopped returning the video (deleted there, or no longer this channel's).
    missing_since = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    captions_error = models.TextField(blank=True, default="")
    failure_count = models.PositiveSmallIntegerField(default=0)
    # When the background sweep reads the video again; null = not automatically.
    next_sync_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "publisher_youtube_video_snapshot"

    def __str__(self):
        return f"YouTubeVideoSnapshot({self.video_id})"
