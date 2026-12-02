"""YouTube "upload now, go public at the scheduled time" (DROIX).

Opt-in per YouTube ``PlatformPost`` with ``platform_extra["schedule_mode"] =
"upload_now"``. Such a post is uploaded as soon as it is scheduled, private,
with ``status.publishAt`` set to its scheduled time, and YouTube itself makes it
public at that moment. The team gets the video's URL (and time for captions,
dub tracks and 4K processing) before launch.

The post stays ``scheduled`` throughout; what has happened on YouTube is
recorded in ``platform_extra`` (written by this module only):

* ``publish_at_video_id`` — the uploaded video, kept across cancel and
  re-schedule so it is never uploaded twice.
* ``uploaded_for_publish_at`` — the RFC 3339 UTC time YouTube will publish it
  at; absent when the video is private with no publish time (cancelled).
* ``publish_at_platform_post`` — the row the two above belong to. Clones copy
  ``platform_extra``; a copy must not believe its source's video is its own.

:func:`sync_publish_at` reconciles one row with YouTube (upload, move the
publish time, or make it private on cancel). It runs as the background task
``apps.publisher.tasks.sync_youtube_publish_at``, enqueued by the scheduling
and cancel paths (:func:`request_sync`) and, as a catch-all for every other
path (calendar drag, PATCH, queue, a key set by hand), by the publish cycle's
sweep (:func:`enqueue_pending_syncs`). At the scheduled time the publisher
finds the row due and, instead of uploading, marks it published
(``PublishEngine._finish_youtube_publish_at``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.composer.models import PlatformPost
from providers.youtube import youtube_publish_at

logger = logging.getLogger(__name__)

SCHEDULE_MODE_KEY = "schedule_mode"
UPLOAD_NOW = "upload_now"
UPLOADED_FOR_KEY = "uploaded_for_publish_at"
VIDEO_ID_KEY = "publish_at_video_id"
OWNER_KEY = "publish_at_platform_post"
STATE_KEYS = (UPLOADED_FOR_KEY, VIDEO_ID_KEY, OWNER_KEY)

# YouTube refuses a publishAt in the past, and one only minutes ahead leaves no
# time for the upload itself. Closer than this, the post takes the normal path.
MIN_LEAD = timedelta(minutes=10)

# Held while a sync talks to YouTube, so the due-time publish never starts a
# second upload of a video that is still uploading. Long enough for a 4K file;
# a worker killed mid-upload leaves it to expire.
LOCK_TIMEOUT_SECONDS = 3 * 3600
# How long the sweep leaves an attempted change alone before trying it again,
# so a failing upload is retried every half hour, not every 15 seconds.
SWEEP_RETRY_SECONDS = 1800

EARLY_UPLOAD_FAILED_PREFIX = "The early YouTube upload failed; it will be retried, or uploaded at the scheduled time."


@dataclass(frozen=True)
class EarlyUpload:
    video_id: str
    # When YouTube will make it public; None = private with no publish time.
    publish_at: datetime | None


def wants_upload_now(platform_post) -> bool:
    """Opted in: ``platform_extra["schedule_mode"] == "upload_now"`` on a YouTube row."""
    return (
        platform_post.social_account.platform == "youtube"
        and (platform_post.platform_extra or {}).get(SCHEDULE_MODE_KEY) == UPLOAD_NOW
    )


def is_managed(platform_post) -> bool:
    """Opted in, or already uploaded this way.

    A row whose opt-in was removed after its upload still has a private video
    with a publish time on YouTube; it must keep being finished (and cancelled)
    through that video, never uploaded a second time.
    """
    if platform_post.social_account.platform != "youtube":
        return False
    return wants_upload_now(platform_post) or early_upload(platform_post) is not None


def _parse(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def early_upload(platform_post) -> EarlyUpload | None:
    """The video this row already put on YouTube, or None."""
    extra = platform_post.platform_extra or {}
    video_id = extra.get(VIDEO_ID_KEY)
    if not video_id or extra.get(OWNER_KEY) != str(platform_post.id):
        return None
    return EarlyUpload(video_id=str(video_id), publish_at=_parse(extra.get(UPLOADED_FOR_KEY)))


def effective_scheduled_at(platform_post) -> datetime | None:
    return platform_post.scheduled_at or platform_post.post.scheduled_at


def same_instant(a: datetime | None, b: datetime | None) -> bool:
    """Equal to the second — YouTube's publishAt carries no fractions."""
    if a is None or b is None:
        return a is b
    return abs((a - b).total_seconds()) < 1


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def pending_action(platform_post, now: datetime | None = None) -> str | None:
    """What :func:`sync_publish_at` would do for this row right now.

    ``"upload"``, ``"reschedule"`` (move YouTube's publish time),
    ``"make_private"`` (cancelled: never go public), ``"restore"`` (DB only:
    put the video id back after a re-schedule cleared it), or None.
    """
    if not is_managed(platform_post):
        return None
    now = now or timezone.now()
    state = early_upload(platform_post)
    status = platform_post.status

    if status == PlatformPost.Status.SCHEDULED:
        target = effective_scheduled_at(platform_post)
        # Too close (or no time): the normal flow handles it at the due time —
        # and for an uploaded video it flips it public then without re-uploading.
        if target is None or target - now < MIN_LEAD:
            return None
        if state is None:
            return "upload" if wants_upload_now(platform_post) else None
        if same_instant(state.publish_at, target):
            return "restore" if platform_post.platform_post_id != state.video_id else None
        if state.publish_at is not None and state.publish_at <= now:
            # YouTube already published it; making it private again would
            # take a live video down.
            return None
        return "reschedule"

    if status in (PlatformPost.Status.PUBLISHING, PlatformPost.Status.PUBLISHED):
        return None

    # Cancelled (draft) or otherwise off the schedule: stop YouTube publishing
    # it — but only while that is still in the future.
    if state is not None and state.publish_at is not None and state.publish_at > now:
        return "make_private"
    return None


# ---------------------------------------------------------------------------
# Locks (best-effort: the cache is Redis in production)
# ---------------------------------------------------------------------------


def _lock_key(platform_post_id) -> str:
    return f"yt-publish-at-lock:{platform_post_id}"


def _sweep_key(platform_post, action: str) -> str:
    target = effective_scheduled_at(platform_post)
    return f"yt-publish-at-sweep:{platform_post.id}:{action}:{youtube_publish_at(target) if target else '-'}"


def sync_in_progress(platform_post) -> bool:
    """Whether a sync is talking to YouTube about this row right now."""
    try:
        return bool(cache.get(_lock_key(platform_post.id)))
    except Exception:
        logger.warning("Could not read the YouTube publish-at lock", exc_info=True)
        return False


def _acquire(platform_post) -> bool:
    try:
        return bool(cache.add(_lock_key(platform_post.id), 1, LOCK_TIMEOUT_SECONDS))
    except Exception:
        # No cache, no lock: the general task lane runs one task at a time, so
        # going ahead is the lesser risk than never uploading.
        logger.warning("Could not take the YouTube publish-at lock", exc_info=True)
        return True


def _release(platform_post) -> None:
    try:
        cache.delete(_lock_key(platform_post.id))
    except Exception:
        logger.warning("Could not release the YouTube publish-at lock", exc_info=True)


def _hold_off_sweep(platform_post, action: str) -> None:
    try:
        cache.set(_sweep_key(platform_post, action), 1, SWEEP_RETRY_SECONDS)
    except Exception:
        logger.warning("Could not record the YouTube publish-at attempt", exc_info=True)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def record_state(platform_post, *, video_id: str, publish_at: datetime | None, set_handle: bool) -> None:
    """Write the YouTube state keys (and, with ``set_handle``, the video id/URL) onto the row.

    Re-reads the row under a lock and merges only our keys, so a composer save
    that landed during a long upload keeps its own changes.
    """
    with transaction.atomic():
        row = PlatformPost.objects.select_for_update().get(pk=platform_post.pk)
        extra = dict(row.platform_extra or {})
        extra[VIDEO_ID_KEY] = video_id
        extra[OWNER_KEY] = str(row.id)
        if publish_at is not None:
            extra[UPLOADED_FOR_KEY] = youtube_publish_at(publish_at)
        else:
            extra.pop(UPLOADED_FOR_KEY, None)
        row.platform_extra = extra
        fields = ["platform_extra", "updated_at"]
        if set_handle and row.status not in (PlatformPost.Status.PUBLISHING, PlatformPost.Status.PUBLISHED):
            row.platform_post_id = video_id
            row.permalink = watch_url(video_id)
            row.publish_error = ""
            fields += ["platform_post_id", "permalink", "publish_error"]
        row.save(update_fields=fields)
    platform_post.platform_extra = row.platform_extra
    platform_post.platform_post_id = row.platform_post_id
    platform_post.permalink = row.permalink
    platform_post.publish_error = row.publish_error


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def sync_publish_at(platform_post_id) -> str:
    """Bring YouTube in line with this row's schedule. Returns what it did."""
    try:
        pp = PlatformPost.objects.select_related("social_account", "post__workspace", "post__author").get(
            pk=platform_post_id
        )
    except PlatformPost.DoesNotExist:
        return "missing"

    action = pending_action(pp)
    if action is None:
        return "noop"
    state = early_upload(pp)
    target = effective_scheduled_at(pp)

    if action == "restore":
        record_state(pp, video_id=state.video_id, publish_at=state.publish_at, set_handle=True)
        return "restored"

    if not _acquire(pp):
        return "busy"
    try:
        # Read again under the lock: the publisher may have taken the row for
        # its due-time publish (it checks this lock after doing so).
        pp.refresh_from_db()
        if pending_action(pp) != action:
            return "noop"
        state = early_upload(pp)
        target = effective_scheduled_at(pp)
        _hold_off_sweep(pp, action)
        if action == "upload":
            from apps.publisher.engine import PublishEngine

            ok = PublishEngine().upload_for_publish_at(pp, target)
            return "uploaded" if ok else "upload_failed"
        return _change_youtube_schedule(pp, state, target if action == "reschedule" else None, action)
    finally:
        _release(pp)


def _change_youtube_schedule(pp, state: EarlyUpload, publish_at: datetime | None, action: str) -> str:
    """videos.update: private + the new publishAt, or private with none (cancel)."""
    from apps.publisher.engine import _provider_and_access_token
    from apps.social_accounts.error_messages import friendly_publish_error

    try:
        provider, access_token = _provider_and_access_token(pp.social_account)
        provider.update_video_status(access_token, state.video_id, privacy_status="private", publish_at=publish_at)
    except Exception as exc:
        logger.warning("YouTube %s failed for PlatformPost %s: %s", action, pp.id, exc)
        if action == "make_private":
            message = (
                "Couldn't stop YouTube publishing this video at its old time; it will be retried. "
                "Make it private in YouTube Studio if it must not go out. " + friendly_publish_error(exc)
            )
        else:
            message = "Couldn't move the YouTube video's publish time; it will be retried. " + friendly_publish_error(
                exc
            )
        _record_failure(pp, message)
        return f"{action}_failed"

    # Only a scheduled row gets its handle back; a cancelled one keeps whatever
    # it has, and the video id survives in platform_extra for the next schedule.
    record_state(pp, video_id=state.video_id, publish_at=publish_at, set_handle=publish_at is not None)
    logger.info("YouTube %s for PlatformPost %s (video %s, publishAt %s)", action, pp.id, state.video_id, publish_at)
    return "rescheduled" if publish_at is not None else "made_private"


def _record_failure(pp, message: str) -> None:
    """Show the failure where a publish failure shows, and tell the author once."""
    from apps.publisher.engine import PublishEngine

    message = message[:2000]
    already_told = pp.publish_error == message
    PlatformPost.objects.filter(pk=pp.pk).update(publish_error=message, updated_at=timezone.now())
    pp.publish_error = message
    if not already_told:
        PublishEngine._notify_publish_failed(pp)


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


def _enqueue(platform_post_id: str) -> None:
    from apps.publisher.tasks import sync_youtube_publish_at

    try:
        sync_youtube_publish_at(platform_post_id)
    except Exception:
        # The publish cycle's sweep picks it up within seconds anyway.
        logger.exception("Could not enqueue the YouTube publish-at sync for %s", platform_post_id)


def request_sync(platform_posts) -> int:
    """Enqueue a sync, after commit, for each opted-in YouTube row given.

    Called by the scheduling and cancel paths so the upload (or the YouTube
    status change) starts at once instead of on the next sweep. Never raises.
    """
    count = 0
    try:
        for pp in platform_posts:
            if not is_managed(pp):
                continue
            transaction.on_commit(lambda pid=str(pp.id): _enqueue(pid))
            count += 1
    except Exception:
        logger.exception("Could not request YouTube publish-at syncs")
    return count


def request_sync_for_post(post) -> int:
    """:func:`request_sync` for every child of ``post``, read fresh."""
    return request_sync(post.platform_posts.select_related("social_account"))


def enqueue_pending_syncs(now: datetime | None = None) -> int:
    """The catch-all: enqueue a sync for every opted-in row out of line with YouTube.

    Runs on the publish cycle. Each (row, action, time) is enqueued at most
    once per ``SWEEP_RETRY_SECONDS``; without a working cache it enqueues
    nothing rather than risk a stream of uploads.
    """
    now = now or timezone.now()
    rows = (
        PlatformPost.objects.filter(social_account__platform="youtube")
        .filter(Q(platform_extra__schedule_mode=UPLOAD_NOW) | Q(platform_extra__has_key=VIDEO_ID_KEY))
        .filter(Q(status=PlatformPost.Status.SCHEDULED) | Q(platform_extra__has_key=UPLOADED_FOR_KEY))
        .exclude(status__in=[PlatformPost.Status.PUBLISHING, PlatformPost.Status.PUBLISHED])
        .select_related("social_account", "post")
    )
    enqueued = 0
    for pp in rows:
        action = pending_action(pp, now)
        if action is None:
            continue
        try:
            if not cache.add(_sweep_key(pp, action), 1, SWEEP_RETRY_SECONDS):
                continue
        except Exception:
            logger.warning("Cache unavailable; not sweeping YouTube publish-at syncs", exc_info=True)
            return enqueued
        _enqueue(str(pp.id))
        enqueued += 1
    return enqueued
