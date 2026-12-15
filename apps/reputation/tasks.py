"""Background jobs for the Reputation page."""

import logging

from background_task import background

logger = logging.getLogger(__name__)

# How often the worker looks for monitors that are due. This spends no API
# requests on its own: each workspace sets how often it is actually checked.
REPUTATION_CYCLE_SECONDS = 15 * 60


@background(schedule=0)
def run_reputation_cycle():
    from .icons import refresh_due_icons
    from .monitor import run_due_checks

    ran = run_due_checks()
    if ran:
        logger.info("Reputation: checked %d workspace(s)", ran)
    refresh_due_icons()


@background(schedule=0)
def check_brand_monitor(monitor_id: str):
    """Run one workspace's check now (the "Check now" button)."""
    from .models import BrandMonitor
    from .monitor import check_monitor

    monitor = BrandMonitor.objects.filter(pk=monitor_id, is_enabled=True).first()
    if monitor is not None:
        check_monitor(monitor)
