"""Recurring refresh of every connected Google Business Profile location."""

from __future__ import annotations

import logging
import time

from background_task import background

from apps.social_accounts.models import SocialAccount

from .services import GBP_PLATFORM, sync_location

logger = logging.getLogger(__name__)

SYNC_INTERVAL_SECONDS = 6 * 3600
#: Spacing between locations. Each sync costs 3-5 requests from a project-wide
#: Business Profile quota (300 per minute) that publishing also draws on.
SYNC_PAUSE_SECONDS = 0.5


def sync_all_locations() -> dict[str, int]:
    """Sync every GBP location account; one failure never stops the rest."""
    accounts = (
        SocialAccount.objects.filter(platform=GBP_PLATFORM, account_platform_id__startswith="locations/")
        .exclude(connection_status=SocialAccount.ConnectionStatus.DISCONNECTED)
        .select_related("workspace")
        .order_by("pk")
    )
    counts = {"synced": 0, "failed": 0}
    for index, account in enumerate(accounts):
        if index and SYNC_PAUSE_SECONDS:
            time.sleep(SYNC_PAUSE_SECONDS)
        try:
            sync_location(account)
            counts["synced"] += 1
        except Exception as exc:  # Tolerant by design: log and move on.
            counts["failed"] += 1
            logger.warning("Business profile sync failed for account %s: %s", account.pk, exc)
    if counts["synced"] or counts["failed"]:
        logger.info("Business profile sync: %(synced)d synced, %(failed)d failed", counts)
    return counts


@background(schedule=0)
def sync_all_business_profiles():
    sync_all_locations()
