"""Persistent snapshot tables for analytics.

These tables ARE the cache — there's no separate Django cache layer. The
``captured_at`` column is the freshness signal the sync layer uses to
decide whether a re-fetch is needed.
"""

from __future__ import annotations

from django.db import models


class AccountInsightsSnapshot(models.Model):
    """One row per (account, metric, day) — the daily account-level series.

    Populated by ``apps.analytics.tasks.sync_account_analytics`` and the
    on-connect backfill. Read by the hero chart and KPI cards.
    """

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="analytics_snapshots",
    )
    metric_key = models.CharField(max_length=40)
    date = models.DateField()
    # Stored as float so we can hold both counts (integers) and rates (e.g.
    # avg_view_pct, engagement). Templates format based on metrics.METRICS[kind].
    value = models.FloatField(default=0.0)
    raw = models.JSONField(default=dict, blank=True)
    errors = models.JSONField(default=dict, blank=True)
    captured_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_account_insights_snapshot"
        unique_together = [("social_account", "metric_key", "date")]
        indexes = [
            models.Index(fields=["social_account", "metric_key", "date"]),
        ]

    def __str__(self) -> str:
        return f"{self.social_account_id} · {self.metric_key} · {self.date} = {self.value}"


class YouTubePeriodReport(models.Model):
    """Native channel totals returned for an exact YouTube reporting window."""

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount", on_delete=models.CASCADE, related_name="youtube_period_reports"
    )
    start_date = models.DateField()
    end_date = models.DateField()
    metrics = models.JSONField(default=dict)
    captured_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["social_account", "start_date", "end_date"], name="youtube_period_unique")
        ]


class GBPSearchKeywordsReport(models.Model):
    """Google Business Profile search terms for one calendar month.

    ``keywords`` is the Performance API's top terms, biggest first, as
    ``[{"keyword", "value", "threshold"}]``: ``value`` is an exact count, or
    ``None`` with ``threshold`` set when Google only says "fewer than N". An
    empty list means Google had not published that month yet when we asked.
    """

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount", on_delete=models.CASCADE, related_name="gbp_search_keyword_reports"
    )
    month = models.DateField(help_text="First day of the month the terms cover.")
    keywords = models.JSONField(default=list, blank=True)
    captured_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_gbp_search_keywords_report"
        constraints = [models.UniqueConstraint(fields=["social_account", "month"], name="gbp_keywords_month_unique")]

    def __str__(self) -> str:
        return f"{self.social_account_id} · {self.month:%Y-%m} · {len(self.keywords)} terms"


class PostInsightsSnapshot(models.Model):
    """One row per (platform_post, metric, day) — daily history per post.

    Sync writes are UPSERTs keyed on the unique tuple. Multiple hourly ticks
    in the same day overwrite today's row with the latest cumulative value,
    so the per-post growth sparkline shows one data point per day.
    """

    platform_post = models.ForeignKey(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="analytics_snapshots",
    )
    metric_key = models.CharField(max_length=40)
    date = models.DateField()
    value = models.FloatField(default=0.0)
    raw = models.JSONField(default=dict, blank=True)
    errors = models.JSONField(default=dict, blank=True)
    captured_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_post_insights_snapshot"
        unique_together = [("platform_post", "metric_key", "date")]
        indexes = [
            models.Index(fields=["platform_post", "metric_key", "date"]),
            models.Index(fields=["platform_post", "date"]),
        ]

    def __str__(self) -> str:
        return f"{self.platform_post_id} · {self.metric_key} · {self.date} = {self.value}"


class ProviderQuotaBlock(models.Model):
    """A platform API quota we know is spent, and when it comes back.

    The grain is the *credential*, not the account. YouTube charges Data API
    quota to the Google Cloud project behind the OAuth client, so one exhausted
    project must stop every account that shares it — a per-account breaker would
    let the second account keep burning a budget the first one already emptied.
    Per-platform would be too coarse in the other direction: an org that brings
    its own credentials has its own project and must not be blocked by someone
    else's exhaustion. ``credential_key`` is a hash of the resolved client_id,
    never the client_id itself, so the same project maps to the same row without
    storing a secret.

    ``quota_scope`` separates budgets the same platform meters independently —
    YouTube's Data API and Analytics API have separate quotas, and blocking the
    cheap batched Analytics call because the Data API ran dry would throw away
    the part of the sync that was never the problem. ``videos.insert`` has a
    third, "upload", since YouTube gave it its own bucket. Empty for platforms
    with a single pool.

    Deliberately not ``apps.publisher.models.RateLimitState``: that table is
    read by the publish engine as a hard gate on *publishing*, so writing a
    read-side analytics block into it would silently stop the account posting.
    """

    platform = models.CharField(max_length=30)
    credential_key = models.CharField(max_length=64)
    quota_scope = models.CharField(max_length=20, blank=True, default="")
    blocked_until = models.DateTimeField()
    reason = models.TextField(blank=True, default="")
    tripped_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_provider_quota_block"
        unique_together = [("platform", "credential_key", "quota_scope")]

    def __str__(self) -> str:
        scope = f"/{self.quota_scope}" if self.quota_scope else ""
        return f"{self.platform}{scope} blocked until {self.blocked_until:%Y-%m-%d %H:%M}"


class ChannelInsight(models.Model):
    """Latest platform-side insight of one kind for one channel.

    One row per (account, kind), overwritten by the daily channel-insights
    sync (``captured_at`` says when). The shape of ``data`` per kind is the
    contract between the sync and the channel page; see
    ``apps.analytics.channel_insights`` for the documented schemas.
    """

    class Kind(models.TextChoices):
        PROFILE_EXTRAS = "profile_extras", "Profile extras"
        DEMOGRAPHICS = "demographics", "Audience demographics"
        ONLINE_FOLLOWERS = "online_followers", "Followers online by hour"
        CONTENT_SPLIT = "content_split", "Content type split"
        TRAFFIC_SOURCES = "traffic_sources", "Traffic sources"
        TOP_CONTENT = "top_content", "Top content"

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="channel_insights",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    data = models.JSONField(default=dict, blank=True)
    # Empty when the last fetch worked; otherwise why it failed (kept with the
    # previous ``data`` so the page can still show the last good values).
    error = models.TextField(blank=True, default="")
    captured_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_channel_insight"
        unique_together = [("social_account", "kind")]

    def __str__(self) -> str:
        return f"{self.social_account_id} · {self.kind}"


class YouTubeVideoReport(models.Model):
    """Per-video YouTube Analytics reports for one published post (DROIX).

    ``data`` is ``YouTubeProvider.get_video_analytics``: lifetime totals,
    daily views, the audience retention curve, traffic sources (and their
    detail), playback locations, devices, operating systems, countries and
    demographics, plus ``errors`` for any kind YouTube refused. One row per
    post, overwritten by ``apps.analytics.youtube_video_reports``.

    A copy of YouTube API data: deleted with the post (FK cascade) and by the
    retention job when ``captured_at`` (the last successful fetch) is older
    than ``DELETE_DAYS``.
    """

    platform_post = models.OneToOneField(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="youtube_video_report",
    )
    video_id = models.CharField(max_length=64)
    data = models.JSONField(default=dict, blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    failure_count = models.PositiveSmallIntegerField(default=0)
    next_sync_at = models.DateTimeField(null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_youtube_video_report"

    def __str__(self) -> str:
        return f"YouTubeVideoReport({self.video_id})"


# ---------------------------------------------------------------------------
# YouTube Reporting API: impressions and impressions CTR (DROIX)
# ---------------------------------------------------------------------------


class YouTubeReportingJob(models.Model):
    """A YouTube Reporting API job: one channel, one report type (DROIX).

    YouTube generates that report for the channel once a day while the job
    exists. BrightBean adopts a job the channel already has for the type
    (``jobs.list``) and creates one only when there is none, so there is never
    a duplicate. ``last_report_created_at`` is the newest report ``createTime``
    seen: the ``createdAfter`` cursor for the next ``jobs.reports.list``. See
    ``apps.analytics.youtube_reach``.
    """

    class Origin(models.TextChoices):
        CREATED = "created", "Created by BrightBean"
        ADOPTED = "adopted", "Adopted (already on the channel)"

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.CASCADE,
        related_name="youtube_reporting_jobs",
    )
    report_type_id = models.CharField(max_length=64)
    # Empty when YouTube no longer has the job (404) or it expired: the next
    # ensure pass adopts or creates a replacement.
    job_id = models.CharField(max_length=64, blank=True, default="")
    job_name = models.CharField(max_length=100, blank=True, default="")
    origin = models.CharField(max_length=16, choices=Origin.choices, default=Origin.CREATED)
    job_created_at = models.DateTimeField(null=True, blank=True, help_text="The job's createTime on YouTube.")
    expire_time = models.DateTimeField(null=True, blank=True, help_text="The job's expireTime, when YouTube sets one.")
    last_report_created_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    next_check_at = models.DateTimeField(null=True, blank=True, db_index=True)
    error = models.TextField(blank=True, default="")
    failure_count = models.PositiveSmallIntegerField(default=0)
    # How this job's files write video_thumbnail_impressions_ctr ("ratio" for
    # 0–1, "percent" for 0–100); "" until a file has said.
    ctr_scale = models.CharField(max_length=8, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "analytics_youtube_reporting_job"
        constraints = [
            models.UniqueConstraint(fields=["social_account", "report_type_id"], name="uniq_yt_reporting_job_type"),
        ]

    def __str__(self) -> str:
        return f"{self.report_type_id} job {self.job_id or '(none)'}"


class YouTubeReportingReport(models.Model):
    """The ledger: one row per report YouTube listed for a job (DROIX).

    Makes ingestion idempotent (a report id is processed once) and decides
    replacement: YouTube regenerates a day as a new report with the same
    ``startTime``/``endTime`` and a newer ``createTime``, and only the newest
    one's data is kept (``applied``); older ones become ``superseded``.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPLIED = "applied", "Applied"
        SUPERSEDED = "superseded", "Superseded by a newer report"
        FAILED = "failed", "Failed"

    job = models.ForeignKey(YouTubeReportingJob, on_delete=models.CASCADE, related_name="reports")
    report_id = models.CharField(max_length=64)
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    create_time = models.DateTimeField()
    report_date = models.DateField(help_text="The day (UTC-8) the report covers.")
    download_url = models.URLField(max_length=1000)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    rows_read = models.PositiveIntegerField(default=0)
    rows_stored = models.PositiveIntegerField(default=0)
    attempts = models.PositiveSmallIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    processed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "analytics_youtube_reporting_report"
        constraints = [
            models.UniqueConstraint(fields=["job", "report_id"], name="uniq_yt_reporting_report"),
        ]
        indexes = [models.Index(fields=["job", "status", "report_date"], name="yt_reporting_report_status")]

    def __str__(self) -> str:
        return f"{self.report_id} ({self.report_date}, {self.status})"


class YouTubeVideoReachDay(models.Model):
    """Impressions and impressions CTR for one video on one day (DROIX).

    From the ``channel_reach_basic_a1`` report, kept only for videos that are
    BrightBean posts. ``impressions_ctr`` is a ratio (0–1). A day's rows are
    replaced as a whole when a newer report for that day arrives. A copy of
    YouTube API data: see ``apps.social_accounts.youtube_compliance``.
    """

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount", on_delete=models.CASCADE, related_name="youtube_reach_days"
    )
    platform_post = models.ForeignKey(
        "composer.PlatformPost", on_delete=models.CASCADE, related_name="youtube_reach_days"
    )
    video_id = models.CharField(max_length=64)
    date = models.DateField()
    impressions = models.BigIntegerField(default=0)
    impressions_ctr = models.FloatField(default=0.0)
    report = models.ForeignKey(YouTubeReportingReport, on_delete=models.SET_NULL, null=True, blank=True)
    fetched_at = models.DateTimeField()

    class Meta:
        db_table = "analytics_youtube_video_reach_day"
        constraints = [
            models.UniqueConstraint(fields=["platform_post", "date"], name="uniq_yt_reach_day"),
        ]
        indexes = [models.Index(fields=["social_account", "date"], name="yt_reach_day_account_date")]

    def __str__(self) -> str:
        return f"{self.video_id} {self.date}: {self.impressions}"


class YouTubeVideoReachBreakdown(models.Model):
    """Impressions and CTR for one video on one day, by traffic source or device type (DROIX).

    From ``channel_reach_combined_a1``, summed over the dimensions not kept
    (traffic source detail, operating system). ``key`` is YouTube's code (a
    traffic source type such as ``7``, a device type such as ``104``).
    """

    class Dimension(models.TextChoices):
        TRAFFIC_SOURCE = "traffic_source", "Traffic source"
        DEVICE = "device", "Device type"

    social_account = models.ForeignKey(
        "social_accounts.SocialAccount", on_delete=models.CASCADE, related_name="youtube_reach_breakdowns"
    )
    platform_post = models.ForeignKey(
        "composer.PlatformPost", on_delete=models.CASCADE, related_name="youtube_reach_breakdowns"
    )
    video_id = models.CharField(max_length=64)
    date = models.DateField()
    dimension = models.CharField(max_length=16, choices=Dimension.choices)
    key = models.CharField(max_length=16)
    impressions = models.BigIntegerField(default=0)
    impressions_ctr = models.FloatField(default=0.0)
    report = models.ForeignKey(YouTubeReportingReport, on_delete=models.SET_NULL, null=True, blank=True)
    fetched_at = models.DateTimeField()

    class Meta:
        db_table = "analytics_youtube_video_reach_breakdown"
        constraints = [
            models.UniqueConstraint(
                fields=["platform_post", "date", "dimension", "key"], name="uniq_yt_reach_breakdown"
            ),
        ]
        indexes = [models.Index(fields=["social_account", "date"], name="yt_reach_bd_account_date")]

    def __str__(self) -> str:
        return f"{self.video_id} {self.date} {self.dimension}={self.key}: {self.impressions}"
