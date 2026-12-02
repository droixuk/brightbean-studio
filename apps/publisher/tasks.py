"""Background tasks for the publishing engine."""

import logging

from background_task import background

logger = logging.getLogger(__name__)

# Both tasks are registered on these intervals by apps.publisher.apps.
PUBLISH_CYCLE_INTERVAL_SECONDS = 15
# The confirmation sweep only touches rows in ``publishing``, which is a handful
# at any moment, so a minute is frequent enough to feel immediate without
# polling TikTok harder than it wants.
PUBLISH_CONFIRM_INTERVAL_SECONDS = 60


@background(schedule=0)
def run_publish_cycle():
    """Poll for due posts and publish them.

    Registered as a recurring task (every 15s) so that
    ``python manage.py run_studio_worker`` handles publishing
    without needing a separate ``run_publisher`` process.
    """
    from apps.publisher.engine import PublishEngine

    engine = PublishEngine()
    published = engine.poll_and_publish()
    if published:
        logger.info("Publish cycle completed - %d post(s) published", published)

    # YouTube "upload now" posts out of line with YouTube (scheduled, re-timed
    # or cancelled through a path that doesn't enqueue a sync itself). Only
    # enqueues: the upload runs on the general lane, never this one.
    try:
        from apps.publisher.youtube_publish_at import enqueue_pending_syncs

        enqueue_pending_syncs()
    except Exception:
        logger.exception("YouTube publish-at sweep failed")


@background(schedule=0)
def sync_youtube_publish_at(platform_post_id):
    """Upload a YouTube "upload now" post, or move/cancel its YouTube publish time.

    See ``apps.publisher.youtube_publish_at``. Idempotent: it acts only on what
    differs between the row and YouTube, so a duplicate enqueue is a no-op.
    """
    from apps.publisher.youtube_publish_at import sync_publish_at

    outcome = sync_publish_at(platform_post_id)
    logger.info("YouTube publish-at sync for PlatformPost %s: %s", platform_post_id, outcome)


@background(schedule=0)
def set_youtube_thumbnail(platform_post_id, asset_id, attempt=0):
    """Set a YouTube Short's custom thumbnail once YouTube has processed the video.

    See ``apps.publisher.youtube_video.run_deferred_thumbnail``; it re-queues
    itself while the video is still processing.
    """
    from apps.publisher.youtube_video import run_deferred_thumbnail

    outcome = run_deferred_thumbnail(platform_post_id, asset_id, attempt)
    logger.info("Deferred YouTube thumbnail for PlatformPost %s: %s", platform_post_id, outcome)


@background(schedule=0)
def confirm_pending_publishes():
    """Settle posts left in ``publishing``.

    Confirms asynchronous publishes against the platform (TikTok transcodes
    after accepting the upload) and fails rows whose worker died mid-publish —
    the only thing that ever gets those out of a status the UI shows as
    read-only. See ``PublishEngine.confirm_pending_publishes``.
    """
    from apps.publisher.engine import PublishEngine

    settled = PublishEngine().confirm_pending_publishes()
    if settled:
        logger.info("Publish confirmation sweep settled %d platform post(s)", settled)


@background(schedule=0)
def sync_youtube_readback():
    """Read YouTube posts' videos back from YouTube on their cadence (DROIX).

    See ``apps.publisher.youtube_readback``: a DB query when nothing is due,
    else one ``videos.list`` (1 unit) per 50 due videos per channel.
    """
    from apps.publisher.youtube_readback import sweep

    read = sweep()
    if read:
        logger.info("YouTube read-back: %d video(s) read", read)
