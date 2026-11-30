from django.apps import AppConfig


class BusinessProfilesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.business_profiles"
    verbose_name = "Business Profiles"

    def ready(self):
        from django.db.models.signals import post_migrate

        post_migrate.connect(self._register_tasks, sender=self)

    @staticmethod
    def _register_tasks(sender, **kwargs):
        from apps.common.background import register_recurring_task

        from .tasks import SYNC_INTERVAL_SECONDS, sync_all_business_profiles

        register_recurring_task(
            sync_all_business_profiles,
            repeat=SYNC_INTERVAL_SECONDS,
            verbose_name="sync_all_business_profiles",
        )
