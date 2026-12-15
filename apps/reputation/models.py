"""Reputation: what people say about a workspace's brands outside its own accounts.

A workspace lists the words and domains that mean "us" (``BrandMonitor``). A
background job looks for them on Reddit and stores each post or comment it
finds once (``Mention``). A discussion the team has heard enough about can be
muted (``MutedThread``): its mentions are still collected, but nobody is
notified about them.
"""

import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.workspaces.models import Workspace

CHECK_INTERVAL_CHOICES = [
    (1, "Every hour"),
    (3, "Every 3 hours"),
    (6, "Every 6 hours"),
    (12, "Every 12 hours"),
    (24, "Once a day"),
]
DEFAULT_CHECK_INTERVAL_HOURS = 6


def _bare(name: str) -> str:
    return "".join(char for char in name.lower() if char.isalnum())


class BrandMonitor(models.Model):
    """One workspace's brand terms, where to look for them, and how the last look went."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.OneToOneField(Workspace, on_delete=models.CASCADE, related_name="brand_monitor")

    # What counts as a mention. Keywords match whole words, any case; a domain
    # matches anywhere in the text or in the address a post links to.
    keywords = models.JSONField(default=list, blank=True)
    domains = models.JSONField(default=list, blank=True)
    # Reddit cannot search comments, so comments are read from these
    # subreddits and matched here.
    subreddits = models.JSONField(default=list, blank=True)
    # Authors that are us: their posts and comments are not mentions.
    ignored_authors = models.JSONField(default=list, blank=True)

    check_interval_hours = models.PositiveSmallIntegerField(
        choices=CHECK_INTERVAL_CHOICES, default=DEFAULT_CHECK_INTERVAL_HOURS
    )
    is_enabled = models.BooleanField(default=True)

    # True until a check has run with the current terms. The first look with
    # new terms finds a backlog; nobody is notified about a backlog.
    baseline_pending = models.BooleanField(default=True)
    check_requested_at = models.DateTimeField(null=True, blank=True)
    # Set while a check runs, so the scheduled job and "Check now" never run
    # the same monitor at once (and notify twice).
    check_started_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    # How far the subreddit comment listings have been read.
    comments_read_until = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    last_stats = models.JSONField(default=dict, blank=True)

    # {domain: {"url": the icon its site declares, "checked_at": ISO time}}
    domain_icons = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "reputation_brand_monitor"

    def __str__(self):
        return f"Brand monitor for {self.workspace_id}"

    @property
    def has_terms(self) -> bool:
        return bool(self.keywords or self.domains)

    @property
    def terms(self) -> list[str]:
        return [*self.keywords, *self.domains]

    @property
    def term_icons(self) -> dict[str, str]:
        """The logo to show beside each term that has one.

        A keyword has no site of its own, so it borrows the icon of the first
        domain called the same: "Acme" that of acme.com.
        """
        icons = {domain: entry["url"] for domain, entry in self.domain_icons.items() if entry.get("url")}
        by_name: dict[str, str] = {}
        for domain in self.domains:
            if domain in icons:
                by_name.setdefault(_bare(domain.split(".")[0]), icons[domain])
        for keyword in self.keywords:
            if _bare(keyword) in by_name:
                icons.setdefault(keyword, by_name[_bare(keyword)])
        return icons

    @property
    def next_check_at(self):
        if not self.last_checked_at:
            return None
        return self.last_checked_at + timedelta(hours=self.check_interval_hours)

    def is_due(self, now=None) -> bool:
        if not self.is_enabled or not self.has_terms:
            return False
        if self.check_requested_at or not self.last_checked_at:
            return True
        return (now or timezone.now()) >= self.next_check_at


class Mention(models.Model):
    """A post or comment, written by someone else, that mentions the brand."""

    class Kind(models.TextChoices):
        POST = "post", "Post"
        COMMENT = "comment", "Comment"

    class Source(models.TextChoices):
        SEARCH = "search", "Reddit search"
        DOMAIN = "domain", "Link to a watched domain"
        SUBREDDIT = "subreddit", "Watched subreddit"
        THREAD = "thread", "Reply in a thread about the brand"

    class Status(models.TextChoices):
        NEW = "new", "New"
        REVIEWED = "reviewed", "Reviewed"
        DISMISSED = "dismissed", "Dismissed"

    class Sentiment(models.TextChoices):
        POSITIVE = "positive", "Positive"
        NEUTRAL = "neutral", "Neutral"
        NEGATIVE = "negative", "Negative"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="brand_mentions")
    platform = models.CharField(max_length=30, default="reddit")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    source = models.CharField(max_length=12, choices=Source.choices)
    # The platform's own id for the post or comment (Reddit: t3_… / t1_…).
    platform_id = models.CharField(max_length=64)
    # The discussion it belongs to: the post's id, for a post and its comments alike.
    thread_id = models.CharField(max_length=64)
    thread_title = models.CharField(max_length=300, blank=True, default="")
    # Where it was said (Reddit: the subreddit's name, without "r/").
    community = models.CharField(max_length=100, blank=True, default="")
    author = models.CharField(max_length=100, blank=True, default="")
    title = models.CharField(max_length=300, blank=True, default="")
    body = models.TextField(blank=True, default="")
    url = models.URLField(max_length=1000, blank=True, default="")
    link_url = models.URLField(max_length=2000, blank=True, default="")
    # Which of the workspace's terms the text contains. Empty when the platform
    # matched something we cannot see (text in an image) or when it is a reply
    # in a thread about the brand that does not name it.
    matched_terms = models.JSONField(default=list, blank=True)
    sentiment = models.CharField(max_length=10, choices=Sentiment.choices, default=Sentiment.NEUTRAL)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.NEW)

    # Posts only: how many comments the post had when last seen, and how many
    # it had when its comments were last read.
    num_comments = models.PositiveIntegerField(default=0)
    comments_read_at_count = models.PositiveIntegerField(null=True, blank=True)

    published_at = models.DateTimeField()
    found_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    # Somebody on the team upvoted it on the platform and said so here. Kept
    # apart from ``status``: a mention can be upvoted and still need an answer.
    upvoted_at = models.DateTimeField(null=True, blank=True)
    upvoted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        db_table = "reputation_mention"
        ordering = ["-published_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "platform", "platform_id"], name="uniq_reputation_mention_per_workspace"
            ),
        ]
        indexes = [
            models.Index(fields=["workspace", "status", "-published_at"], name="idx_rep_mention_ws_status"),
            models.Index(fields=["workspace", "platform", "thread_id"], name="idx_rep_mention_ws_thread"),
        ]

    def __str__(self):
        return f"{self.kind} {self.platform_id} in {self.community}"

    @property
    def is_post(self) -> bool:
        return self.kind == self.Kind.POST


class MutedThread(models.Model):
    """A discussion nobody wants to be notified about again."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="muted_brand_threads")
    platform = models.CharField(max_length=30, default="reddit")
    thread_id = models.CharField(max_length=64)
    title = models.CharField(max_length=300, blank=True, default="")
    muted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "reputation_muted_thread"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "platform", "thread_id"], name="uniq_reputation_muted_thread"),
        ]

    def __str__(self):
        return f"Muted {self.thread_id}"
