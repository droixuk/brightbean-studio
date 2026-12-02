import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 3600  # hourly


class AnalyticsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.analytics"
    verbose_name = "Analytics"

    def ready(self):
        from django.db.models.signals import post_migrate

        from . import signals  # noqa: F401

        # Register the recurring sync task with django-background-tasks. We
        # use ``post_migrate`` so the task table exists before we touch it;
        # mirrors the pattern in apps/publisher/apps.py.
        post_migrate.connect(self._register_sync_task, sender=self)
        post_migrate.connect(self._register_channel_insights_task, sender=self)
        post_migrate.connect(self._register_youtube_video_reports_task, sender=self)
        post_migrate.connect(self._register_youtube_reach_tasks, sender=self)

    @staticmethod
    def _register_youtube_reach_tasks(sender, **kwargs):
        """Idempotently register the YouTube Reporting API jobs check and reach sweep (DROIX).

        Both first run right after the migrate that registers them, so a deploy
        adopts (or creates) each channel's reporting jobs straight away.
        """
        from apps.analytics.tasks import ensure_youtube_reporting_jobs, sync_youtube_reach_reports
        from apps.analytics.youtube_reach import ENSURE_INTERVAL_SECONDS, SWEEP_INTERVAL_SECONDS
        from apps.common.background import register_recurring_task

        register_recurring_task(
            ensure_youtube_reporting_jobs,
            repeat=ENSURE_INTERVAL_SECONDS,
            verbose_name="ensure_youtube_reporting_jobs",
        )
        register_recurring_task(
            sync_youtube_reach_reports,
            repeat=SWEEP_INTERVAL_SECONDS,
            verbose_name="sync_youtube_reach_reports",
        )

    @staticmethod
    def _register_youtube_video_reports_task(sender, **kwargs):
        """Idempotently register the per-video YouTube Analytics sweep (DROIX)."""
        from apps.analytics.tasks import sync_youtube_video_reports
        from apps.analytics.youtube_video_reports import SWEEP_INTERVAL_SECONDS
        from apps.common.background import register_recurring_task

        register_recurring_task(
            sync_youtube_video_reports,
            repeat=SWEEP_INTERVAL_SECONDS,
            verbose_name="sync_youtube_video_reports",
        )

    @staticmethod
    def _register_channel_insights_task(sender, **kwargs):
        """Idempotently register the daily channel-insights fan-out."""
        from apps.analytics.tasks import CHANNEL_INSIGHTS_INTERVAL_SECONDS, sync_all_channel_insights
        from apps.common.background import register_recurring_task

        register_recurring_task(
            sync_all_channel_insights,
            repeat=CHANNEL_INSIGHTS_INTERVAL_SECONDS,
            verbose_name="sync_all_channel_insights",
        )

    @staticmethod
    def _register_sync_task(sender, **kwargs):
        """Idempotently register the hourly analytics sync cron."""
        try:
            from background_task.models import Task

            from apps.analytics.tasks import sync_all_account_analytics

            if not Task.objects.filter(verbose_name="sync_all_account_analytics").exists():
                sync_all_account_analytics(
                    repeat=SYNC_INTERVAL_SECONDS,
                    verbose_name="sync_all_account_analytics",
                )
                logger.info(
                    "Registered recurring analytics sync (every %ss)",
                    SYNC_INTERVAL_SECONDS,
                )
        except Exception:
            logger.debug("Skipping analytics sync registration (database not ready)")
