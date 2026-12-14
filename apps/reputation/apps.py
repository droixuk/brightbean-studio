from django.apps import AppConfig


class ReputationConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.reputation"
    verbose_name = "Reputation"

    def ready(self):
        from django.db.models.signals import post_migrate

        post_migrate.connect(self._register_tasks, sender=self)

    @staticmethod
    def _register_tasks(sender, **kwargs):
        from apps.common.background import register_recurring_task
        from apps.reputation.tasks import REPUTATION_CYCLE_SECONDS, run_reputation_cycle

        register_recurring_task(
            run_reputation_cycle,
            repeat=REPUTATION_CYCLE_SECONDS,
            verbose_name="run_reputation_cycle",
        )
