"""A YouTube post's video after the upload (DROIX).

Everything here acts on a video BrightBean already put on YouTube:

* :func:`push_changes` — the explicit "Push changes to YouTube" action. Sends
  the post's title, description, tags, category, languages, translations,
  status flags and thumbnail with ``videos.update`` / ``thumbnails.set`` and
  reports what changed. Never automatic: the team also edits in YouTube Studio,
  and a silent write would undo that.
* :func:`unlist_video` and :func:`delete_video`.
* :func:`after_upload` — records the custom thumbnail's outcome, tells the
  author when it failed, and hands a Short's thumbnail to
  :func:`run_deferred_thumbnail`, which waits for YouTube's processing.
* :func:`studio_checklist` — the settings only YouTube Studio can change.

What happened is recorded in ``platform_extra["youtube_remote"]`` (see
:func:`record_remote`) and as a ``PublishLog`` row per action. The key is never
read by the publisher, survives composer saves and is dropped from clones.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.composer.youtube_settings import REMOTE_KEY
from providers.youtube import (
    fit_youtube_tags,
    thumbnail_error_message,
    youtube_description,
    youtube_localizations,
    youtube_recording_date,
    youtube_title,
)

from . import youtube_publish_at

logger = logging.getLogger(__name__)

STUDIO_BASE = "https://studio.youtube.com/video/{video_id}/edit"
WATCH_URL = "https://www.youtube.com/watch?v={video_id}"

THUMBNAIL_FAILED_PREFIX = "Published, but the custom thumbnail wasn't set:"

# Waits between checks of a Short's processing before its thumbnail is set
# (seconds). About eight hours in all; a video still processing after that
# gets its thumbnail by hand.
DEFERRED_THUMBNAIL_BACKOFF = (60, 120, 300, 600, 900, 1800, 1800, 3600, 3600, 3600, 7200)

# A YouTube Short is at most 3 minutes and square or vertical.
SHORT_MAX_SECONDS = 180


class YouTubeVideoError(Exception):
    """An action on the uploaded video failed; the message is for the team.

    ``precondition`` marks a refusal before YouTube was asked (no video yet,
    already deleted, busy, wrong state), as opposed to YouTube failing.
    """

    def __init__(self, message: str, *, precondition: bool = False):
        super().__init__(message)
        self.precondition = precondition


@dataclass
class PushResult:
    video_id: str
    changed: list[str] = field(default_factory=list)
    not_updatable: list[str] = field(default_factory=list)
    dry_run: bool = False

    def as_dict(self) -> dict:
        return {
            "video_id": self.video_id,
            "changed": list(self.changed),
            "not_updatable": list(self.not_updatable),
            "dry_run": self.dry_run,
        }


# ---------------------------------------------------------------------------
# Reading the row
# ---------------------------------------------------------------------------


def is_youtube(pp) -> bool:
    return pp.social_account.platform == "youtube"


def remote_state(pp) -> dict:
    """This row's ``youtube_remote`` record, or {}.

    The record names the row it belongs to: a copy of ``platform_extra`` (a
    recurrence, a clone) must not believe its source's video was deleted or its
    thumbnail already set.
    """
    value = (pp.platform_extra or {}).get(REMOTE_KEY)
    if not isinstance(value, dict) or value.get("platform_post") != str(pp.id):
        return {}
    return dict(value)


def video_id(pp) -> str:
    """The YouTube video this row put on YouTube, or "".

    A published row's ``platform_post_id``; an "upload now" row's early upload
    while it waits for its publish time (or after it was cancelled).
    """
    if not is_youtube(pp):
        return ""
    if pp.status == PlatformPost.Status.PUBLISHED and pp.platform_post_id:
        return pp.platform_post_id
    state = youtube_publish_at.early_upload(pp)
    return state.video_id if state else ""


def is_deleted(pp) -> bool:
    return bool(remote_state(pp).get("deleted_at"))


def watch_url(vid: str) -> str:
    return WATCH_URL.format(video_id=vid) if vid else ""


def studio_url(vid: str) -> str:
    return STUDIO_BASE.format(video_id=vid) if vid else ""


def notification_links(pp) -> dict:
    """``video_url`` / ``studio_url`` for a notification about this row, when its video exists."""
    try:
        vid = "" if is_deleted(pp) else video_id(pp)
    except Exception:
        return {}
    return {"video_url": watch_url(vid), "studio_url": studio_url(vid)} if vid else {}


def waiting_for_publish_at(pp) -> bool:
    """An "upload now" video YouTube has yet to make public at its publish time."""
    if pp.status == PlatformPost.Status.PUBLISHED:
        return False
    state = youtube_publish_at.early_upload(pp)
    return bool(state and state.publish_at and state.publish_at > timezone.now())


def waiting_for_launch_unlisted(pp) -> bool:
    """An "unlisted until launch" video BrightBean has yet to make public."""
    if pp.status in (PlatformPost.Status.PUBLISHED, PlatformPost.Status.DRAFT):
        return False
    state = youtube_publish_at.early_upload(pp)
    return bool(state and state.unlisted_mode and state.privacy == "unlisted")


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def record_remote(pp, **updates) -> dict:
    """Merge ``updates`` into the row's ``youtube_remote`` record, under a row lock.

    Re-reads the row so a save that landed meanwhile keeps its own changes; a
    ``None`` value removes that entry.
    """
    with transaction.atomic():
        row = PlatformPost.objects.select_for_update().get(pk=pp.pk)
        extra = dict(row.platform_extra or {})
        state = remote_state(row)
        state["platform_post"] = str(row.id)
        for key, value in updates.items():
            if value is None:
                state.pop(key, None)
            else:
                state[key] = value
        extra[REMOTE_KEY] = state
        row.platform_extra = extra
        row.save(update_fields=["platform_extra", "updated_at"])
    pp.platform_extra = row.platform_extra
    return state


def _log(pp, action: str, *, ok: bool, detail: str, started: float) -> None:
    from .models import PublishLog

    try:
        PublishLog.objects.create(
            platform_post=pp,
            attempt_number=1,
            status_code=200 if ok else None,
            response_body=(f"YouTube {action}: {detail}" if ok else "")[:1000],
            error_message="" if ok else f"YouTube {action}: {detail}"[:2000],
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception:
        logger.warning("Could not log YouTube %s for PlatformPost %s", action, pp.id, exc_info=True)


def _user_label(user) -> str:
    if user is None or getattr(user, "is_anonymous", False):
        return ""
    return getattr(user, "email", "") or str(getattr(user, "pk", ""))


def _notify(pp, title: str, body: str) -> None:
    try:
        from apps.notifications.engine import notify
        from apps.notifications.models import EventType

        author = pp.post.author
        if author:
            notify(
                author,
                EventType.POST_FAILED,
                title=title,
                body=body,
                data={
                    "post_id": str(pp.post_id),
                    "platform_post_id": str(pp.id),
                    "platform": "youtube",
                    **notification_links(pp),
                },
            )
    except Exception:
        logger.exception("Could not notify the author about PlatformPost %s", pp.id)


# ---------------------------------------------------------------------------
# Thumbnail after the upload
# ---------------------------------------------------------------------------


def likely_short(width, height, duration) -> bool:
    """Whether YouTube will treat the video as a Short (vertical/square, 3 minutes or less)."""
    try:
        width, height, duration = int(width or 0), int(height or 0), float(duration or 0)
    except (TypeError, ValueError):
        return False
    return bool(width and height and duration and height >= width and duration <= SHORT_MAX_SECONDS)


def after_upload(pp, thumbnail: dict | None) -> None:
    """Record what became of the custom thumbnail sent with the upload.

    ``thumbnail`` is the provider's ``youtube_thumbnail`` outcome plus the
    ``asset_id`` the engine resolved. A failure is put where the team sees it
    (``publish_error`` and a notification) instead of only in the worker log; a
    Short's thumbnail is handed to :func:`run_deferred_thumbnail`.
    """
    if not thumbnail:
        return
    try:
        entry = {
            "asset_id": str(thumbnail.get("asset_id") or ""),
            "status": thumbnail.get("status") or "",
            "error": thumbnail.get("error") or "",
            "at": timezone.now().isoformat(),
        }
        record_remote(pp, thumbnail=entry)
        if entry["status"] == "failed":
            _surface_thumbnail_failure(pp, entry["error"])
        elif entry["status"] == "pending" and entry["asset_id"]:
            from .tasks import set_youtube_thumbnail

            set_youtube_thumbnail(str(pp.id), entry["asset_id"], 0, schedule=DEFERRED_THUMBNAIL_BACKOFF[0])
    except Exception:
        # The video is up; nothing here may turn that into a failed publish.
        logger.exception("Could not record the thumbnail outcome for PlatformPost %s", pp.id)


def _surface_thumbnail_failure(pp, error: str) -> None:
    message = (
        f"{THUMBNAIL_FAILED_PREFIX} {error or 'YouTube refused it.'} "
        'Set it again with "Push changes to YouTube" on the post, or in YouTube Studio.'
    )[:2000]
    PlatformPost.objects.filter(pk=pp.pk).update(publish_error=message, updated_at=timezone.now())
    pp.publish_error = message
    _notify(pp, "YouTube thumbnail not set", message)


def _clear_thumbnail_failure(pp) -> None:
    if (pp.publish_error or "").startswith(THUMBNAIL_FAILED_PREFIX):
        PlatformPost.objects.filter(pk=pp.pk).update(publish_error="", updated_at=timezone.now())
        pp.publish_error = ""


def _download_asset(asset_id: str) -> tuple[str, str]:
    """``(temp path, asset id)`` for a thumbnail asset; the caller deletes the file."""
    from apps.media_library.models import MediaAsset
    from apps.media_library.storage import download_to_path

    asset = MediaAsset.objects.get(id=asset_id)
    if not asset.file:
        raise OSError("The thumbnail asset has no file.")
    suffix = os.path.splitext(asset.filename)[1] or ".jpg"
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)  # noqa: SIM115
    tmp.close()
    try:
        download_to_path(asset.file, tmp.name)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp.name)
        raise
    return tmp.name, str(asset.id)


def _set_thumbnail(provider, access_token, vid: str, asset_id: str) -> None:
    path, _ = _download_asset(asset_id)
    try:
        provider.set_thumbnail(access_token, vid, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def run_deferred_thumbnail(platform_post_id, asset_id: str, attempt: int = 0) -> str:
    """Set a Short's custom thumbnail once YouTube has processed the video.

    Since 2026-11-03 a Short's ``thumbnails.set`` only takes after processing
    has succeeded, so this checks ``videos.list`` (1 unit) and re-queues itself
    on :data:`DEFERRED_THUMBNAIL_BACKOFF` until it has. Returns what it did.
    """
    from apps.publisher.engine import _provider_and_access_token
    from providers.exceptions import QuotaExceededError

    try:
        pp = PlatformPost.objects.select_related("social_account", "post__author").get(pk=platform_post_id)
    except PlatformPost.DoesNotExist:
        return "missing"
    vid = video_id(pp)
    if not vid or is_deleted(pp):
        return "no_video"
    thumb = remote_state(pp).get("thumbnail") or {}
    if thumb.get("asset_id") and thumb.get("asset_id") != str(asset_id):
        return "superseded"  # a newer thumbnail was chosen and pushed since
    if thumb.get("status") == "set":
        return "already_set"

    def retry(delay: int | None = None) -> str:
        from .tasks import set_youtube_thumbnail

        if delay is None:
            if attempt + 1 >= len(DEFERRED_THUMBNAIL_BACKOFF):
                fail("YouTube was still processing the video hours later.")
                return "gave_up"
            delay = DEFERRED_THUMBNAIL_BACKOFF[attempt + 1]
        set_youtube_thumbnail(str(pp.id), str(asset_id), attempt + 1, schedule=max(1, int(delay)))
        return "waiting"

    def fail(error: str) -> None:
        record_remote(
            pp,
            thumbnail={"asset_id": str(asset_id), "status": "failed", "error": error, "at": timezone.now().isoformat()},
        )
        _surface_thumbnail_failure(pp, error)

    try:
        provider, access_token = _provider_and_access_token(pp.social_account)
        processed = provider.video_processed(access_token, vid)
        if processed == "processing":
            return retry()
        if processed == "failed":
            fail("YouTube couldn't process the video, so the thumbnail can't be set.")
            return "failed"
        _set_thumbnail(provider, access_token, vid, str(asset_id))
    except QuotaExceededError as exc:
        resets_at = getattr(exc, "resets_at", None)
        delay = (resets_at - timezone.now()).total_seconds() + 60 if resets_at else 3600
        return retry(int(delay))
    except Exception as exc:
        logger.warning("Deferred thumbnail for PlatformPost %s failed: %s", pp.id, exc)
        fail(thumbnail_error_message(exc))
        return "failed"

    record_remote(
        pp, thumbnail={"asset_id": str(asset_id), "status": "set", "error": "", "at": timezone.now().isoformat()}
    )
    _clear_thumbnail_failure(pp)
    return "set"


# ---------------------------------------------------------------------------
# Push changes
# ---------------------------------------------------------------------------


def desired_state(pp, *, include_privacy: bool) -> dict:
    """What BrightBean holds for this video, in ``update_video``'s shape.

    Mirrors what the upload sent (``PublishEngine._dispatch_to_provider`` +
    ``build_video_resource``). Optional settings BrightBean doesn't hold are
    left out, so they stay as they are on YouTube.
    """
    extra = pp.platform_extra or {}
    title = pp.effective_title or pp.effective_caption or ""
    if extra.get("post_type") == "short" and "#Shorts" not in title:
        title = f"{title} #Shorts".strip()
    tags = extra.get("tags", pp.post.tags or [])
    snippet: dict = {
        "title": youtube_title(title),
        "description": youtube_description(pp.effective_caption or ""),
        "tags": fit_youtube_tags(tags),
    }
    if extra.get("category_id"):
        snippet["categoryId"] = str(extra["category_id"])
    default_language = str(extra.get("default_language") or "")
    if default_language:
        snippet["defaultLanguage"] = default_language
    if extra.get("default_audio_language"):
        snippet["defaultAudioLanguage"] = str(extra["default_audio_language"])

    status: dict = {}
    if include_privacy and extra.get("privacy_status"):
        status["privacyStatus"] = extra["privacy_status"]
    if "self_declared_made_for_kids" in extra:
        status["selfDeclaredMadeForKids"] = bool(extra["self_declared_made_for_kids"])
    for key, api_key in (
        ("contains_synthetic_media", "containsSyntheticMedia"),
        ("embeddable", "embeddable"),
        ("public_stats_viewable", "publicStatsViewable"),
    ):
        if extra.get(key) is not None:
            status[api_key] = bool(extra[key])
    if extra.get("license"):
        status["license"] = extra["license"]

    desired: dict = {
        "snippet": snippet,
        "status": status,
        "localizations": youtube_localizations(extra.get("localizations"), default_language=default_language),
    }
    recording_date = youtube_recording_date(extra.get("recording_date"))
    if recording_date:
        desired["recordingDate"] = recording_date
    if extra.get("has_paid_product_placement") is not None:
        desired["hasPaidProductPlacement"] = bool(extra["has_paid_product_placement"])
    return desired


def _require_video(pp) -> str:
    if not is_youtube(pp):
        raise YouTubeVideoError("This isn't a YouTube post.", precondition=True)
    vid = video_id(pp)
    if not vid:
        raise YouTubeVideoError("This post has no video on YouTube yet.", precondition=True)
    if is_deleted(pp):
        raise YouTubeVideoError("This video was deleted from YouTube.", precondition=True)
    return vid


def stage_title_description(pp, *, title: str | None = None, description: str | None = None) -> None:
    """Set the title/description this row sends to YouTube, in memory.

    Kept as the row's own override, never written to the post's shared fields
    (other platforms' published records use them); a value equal to the post's
    own clears the override.
    """
    if title is not None:
        pp.platform_specific_title = None if title == pp.post.title else title
    if description is not None:
        pp.platform_specific_caption = None if description == pp.post.caption else description


def _friendly(exc: Exception) -> str:
    if isinstance(exc, YouTubeVideoError):
        return str(exc)
    from apps.social_accounts.error_messages import friendly_publish_error

    return friendly_publish_error(exc)


@contextlib.contextmanager
def _video_lock(pp):
    """Don't talk to YouTube about a video an early upload or a reschedule is busy with."""
    if not youtube_publish_at._acquire(pp):
        raise YouTubeVideoError(
            "BrightBean is already talking to YouTube about this video (an upload or a schedule change); "
            "try again in a minute.",
            precondition=True,
        )
    try:
        yield
    finally:
        youtube_publish_at._release(pp)


def push_changes(pp, *, user=None, dry_run: bool = False) -> PushResult:
    """Send the post's YouTube metadata and thumbnail to its uploaded video.

    Privacy is only sent for a published post: an "upload now" video waiting
    for its publish time keeps YouTube's private + ``publishAt``, which only
    the schedule changes. ``dry_run`` compares without writing (1 unit).
    Raises :class:`YouTubeVideoError` with a sentence for the team.
    """
    from apps.publisher.engine import _provider_and_access_token

    vid = _require_video(pp)
    started = time.monotonic()
    result = PushResult(video_id=vid, dry_run=dry_run)
    try:
        with _video_lock(pp):
            provider, access_token = _provider_and_access_token(pp.social_account)
            desired = desired_state(pp, include_privacy=pp.status == PlatformPost.Status.PUBLISHED)
            outcome = provider.update_video(access_token, vid, desired, dry_run=dry_run)
            result.changed = list(outcome.get("changed") or [])
            result.not_updatable = list(outcome.get("not_updatable") or [])

            asset_id = str((pp.platform_extra or {}).get("thumbnail_asset_id") or "")
            thumb = remote_state(pp).get("thumbnail") or {}
            if asset_id and (thumb.get("asset_id") != asset_id or thumb.get("status") != "set"):
                if not dry_run:
                    try:
                        _set_thumbnail(provider, access_token, vid, asset_id)
                    except Exception as exc:
                        error = thumbnail_error_message(exc)
                        record_remote(
                            pp,
                            thumbnail={
                                "asset_id": asset_id,
                                "status": "failed",
                                "error": error,
                                "at": timezone.now().isoformat(),
                            },
                        )
                        raise YouTubeVideoError(
                            f"The other changes were sent ({', '.join(result.changed) or 'nothing else differed'}), "
                            f"but the thumbnail wasn't: {error}"
                        ) from exc
                    record_remote(
                        pp,
                        thumbnail={
                            "asset_id": asset_id,
                            "status": "set",
                            "error": "",
                            "at": timezone.now().isoformat(),
                        },
                    )
                    _clear_thumbnail_failure(pp)
                result.changed.append("thumbnail")
    except YouTubeVideoError as exc:
        if exc.precondition:
            raise
        message = str(exc)
        if not dry_run:
            record_remote(
                pp,
                last_action={
                    "action": "push",
                    "at": timezone.now().isoformat(),
                    "changed": result.changed,
                    "error": message,
                    "by": _user_label(user),
                },
            )
            _log(pp, "push", ok=False, detail=message, started=started)
        raise
    except Exception as exc:
        message = _friendly(exc)
        if not dry_run:
            record_remote(
                pp,
                last_action={
                    "action": "push",
                    "at": timezone.now().isoformat(),
                    "changed": result.changed,
                    "error": message,
                    "by": _user_label(user),
                },
            )
            _log(pp, "push", ok=False, detail=f"{message} ({exc})", started=started)
        logger.warning("Push to YouTube failed for PlatformPost %s: %s", pp.id, exc)
        raise YouTubeVideoError(message) from exc

    if not dry_run:
        record_remote(
            pp,
            last_action={
                "action": "push",
                "at": timezone.now().isoformat(),
                "changed": result.changed,
                "not_updatable": result.not_updatable,
                "error": "",
                "by": _user_label(user),
            },
        )
        _log(pp, "push", ok=True, detail="changed " + (", ".join(result.changed) or "nothing"), started=started)
        _read_back_soon(pp)
    return result


def _read_back_soon(pp) -> None:
    from .youtube_readback import request_soon

    request_soon(pp)


def unlist_video(pp, *, user=None) -> list[str]:
    """Make a published video unlisted; the post's privacy follows, so a later push keeps it."""
    from apps.publisher.engine import _provider_and_access_token

    vid = _require_video(pp)
    if pp.status != PlatformPost.Status.PUBLISHED:
        raise YouTubeVideoError(
            "Only a published video can be unlisted here. Before its publish time, change the post's visibility "
            "and push it, or cancel the schedule.",
            precondition=True,
        )
    started = time.monotonic()
    try:
        with _video_lock(pp):
            provider, access_token = _provider_and_access_token(pp.social_account)
            outcome = provider.update_video(access_token, vid, {"status": {"privacyStatus": "unlisted"}})
    except YouTubeVideoError as exc:
        if exc.precondition:
            raise
        message = str(exc)
        record_remote(
            pp,
            last_action={
                "action": "unlist",
                "at": timezone.now().isoformat(),
                "error": message,
                "by": _user_label(user),
            },
        )
        _log(pp, "unlist", ok=False, detail=message, started=started)
        raise
    except Exception as exc:
        message = _friendly(exc)
        record_remote(
            pp,
            last_action={
                "action": "unlist",
                "at": timezone.now().isoformat(),
                "error": message,
                "by": _user_label(user),
            },
        )
        _log(pp, "unlist", ok=False, detail=f"{message} ({exc})", started=started)
        raise YouTubeVideoError(message) from exc

    with transaction.atomic():
        row = PlatformPost.objects.select_for_update().get(pk=pp.pk)
        row.platform_extra = {**(row.platform_extra or {}), "privacy_status": "unlisted"}
        row.save(update_fields=["platform_extra", "updated_at"])
    pp.platform_extra = row.platform_extra
    changed = list(outcome.get("changed") or [])
    record_remote(
        pp,
        last_action={
            "action": "unlist",
            "at": timezone.now().isoformat(),
            "changed": changed,
            "error": "",
            "by": _user_label(user),
        },
    )
    _log(pp, "unlist", ok=True, detail="privacy is now unlisted", started=started)
    _read_back_soon(pp)
    return changed


def delete_video(pp, *, user=None) -> None:
    """Delete the video from YouTube (``videos.delete``). The post stays as the record.

    Allowed for a published post, and for an "upload now" video whose post is
    no longer scheduled (cancelled); a scheduled one must be cancelled first, or
    its publish time would come round for a video that no longer exists.
    """
    from apps.publisher.engine import _provider_and_access_token

    vid = _require_video(pp)
    if pp.status in (PlatformPost.Status.SCHEDULED, PlatformPost.Status.PUBLISHING):
        raise YouTubeVideoError("Cancel the post's schedule before deleting its video from YouTube.", precondition=True)
    started = time.monotonic()
    try:
        with _video_lock(pp):
            provider, access_token = _provider_and_access_token(pp.social_account)
            provider.delete_video(access_token, vid)
    except YouTubeVideoError as exc:
        if exc.precondition:
            raise
        message = str(exc)
        record_remote(
            pp,
            last_action={
                "action": "delete",
                "at": timezone.now().isoformat(),
                "error": message,
                "by": _user_label(user),
            },
        )
        _log(pp, "delete", ok=False, detail=message, started=started)
        raise
    except Exception as exc:
        message = _friendly(exc)
        record_remote(
            pp,
            last_action={
                "action": "delete",
                "at": timezone.now().isoformat(),
                "error": message,
                "by": _user_label(user),
            },
        )
        _log(pp, "delete", ok=False, detail=f"{message} ({exc})", started=started)
        raise YouTubeVideoError(message) from exc

    now = timezone.now().isoformat()
    with transaction.atomic():
        row = PlatformPost.objects.select_for_update().get(pk=pp.pk)
        extra = dict(row.platform_extra or {})
        state = remote_state(row)
        state["platform_post"] = str(row.id)
        state["deleted_at"] = now
        state["deleted_video_id"] = vid
        state["last_action"] = {"action": "delete", "at": now, "error": "", "by": _user_label(user)}
        extra[REMOTE_KEY] = state
        fields = ["platform_extra", "updated_at"]
        if row.status != PlatformPost.Status.PUBLISHED:
            # A cancelled early upload: forget it, so scheduling the post again
            # uploads afresh instead of finishing a video that is gone.
            for key in youtube_publish_at.STATE_KEYS:
                extra.pop(key, None)
            state.pop("deleted_at", None)
            if row.platform_post_id == vid:
                row.platform_post_id = ""
                fields.append("platform_post_id")
        if row.permalink:
            row.permalink = ""
            fields.append("permalink")
        row.platform_extra = extra
        row.save(update_fields=fields)
    pp.platform_extra = row.platform_extra
    pp.platform_post_id = row.platform_post_id
    pp.permalink = row.permalink
    _log(pp, "delete", ok=True, detail=f"deleted video {vid}", started=started)


# ---------------------------------------------------------------------------
# Finish in YouTube Studio
# ---------------------------------------------------------------------------

# Studio deep links are not documented by Google. ``/video/<id>/edit`` (the
# video's Details page) is the one used here for every item. Other patterns
# seen in Studio — ``/translations`` (Languages / dubs), ``/editor`` (end
# screens, cards), ``/monetization`` (ad breaks), ``/comments`` — are
# unverified and deliberately not linked.


def _video_shape(pp) -> tuple[bool, float]:
    """``(likely a Short, duration in seconds)`` from the post's first video."""
    extra = pp.platform_extra or {}
    try:
        video = next((asset for asset in pp.effective_media_assets() if asset.media_type == "video"), None)
    except Exception:
        video = None
    duration = float(getattr(video, "duration", 0) or 0)
    short = extra.get("post_type") == "short" or (
        video is not None and likely_short(video.width, video.height, video.duration)
    )
    return short, duration


def studio_checklist(pp) -> list[dict]:
    """The settings YouTube's API can't set, as ``[{key, label, help, url}]`` for this video.

    Only what applies: no end screens, cards or comments on a made-for-kids
    video, no Test & Compare or end screens on a Short, ad breaks only from 8
    minutes, a premiere only before the video is public.
    """
    vid = video_id(pp)
    if not vid or is_deleted(pp):
        return []
    extra = pp.platform_extra or {}
    edit = studio_url(vid)
    kids = bool(extra.get("self_declared_made_for_kids"))
    short, duration = _video_shape(pp)
    published = pp.status == PlatformPost.Status.PUBLISHED
    public = published and (extra.get("privacy_status") or "public") == "public"
    items: list[dict] = []

    audio = "" if extra.get("default_audio_language") else " Set the audio language first."
    items.append(
        {
            "key": "dubs",
            "label": "Dubs and languages",
            "help": "Languages → Add language → Dub: upload each language's audio track." + audio,
            "url": edit,
        }
    )
    if not short and not kids:
        items.append(
            {
                "key": "test_compare",
                "label": "Test & Compare",
                "help": "Details → Thumbnail → Test & Compare."
                + ("" if public else " Available once the video is public."),
                "url": edit,
            }
        )
    if not short and not kids and (not duration or duration >= 25):
        items.append(
            {"key": "end_screen", "label": "End screen", "help": "Details → End screen (Editor).", "url": edit}
        )
    if not short and not kids:
        items.append({"key": "cards", "label": "Cards", "help": "Details → Cards (Editor).", "url": edit})
    if not kids:
        comment_id = pp.first_comment_id or ""
        items.append(
            {
                "key": "pin_comment",
                "label": "Pin the first comment",
                "help": "Open the comment, ⋮ → Pin." if comment_id else "Pin a comment: ⋮ → Pin.",
                # The ``lc`` parameter opens the watch page on that comment.
                "url": f"{watch_url(vid)}&lc={comment_id}" if comment_id else watch_url(vid),
            }
        )
        items.append(
            {
                "key": "age_restriction",
                "label": "Age restriction",
                "help": "Details → Show more → Age restriction (only if the video needs it).",
                "url": edit,
            }
        )
    if not short and duration >= 8 * 60:
        items.append(
            {
                "key": "ad_breaks",
                "label": "Ad breaks",
                "help": "Monetisation → Ad breaks (monetised channels, videos of 8 minutes or more).",
                "url": edit,
            }
        )
    if not published and not short:
        items.append(
            {
                "key": "premiere",
                "label": "Premiere",
                "help": "Visibility → Set as Premiere, before the publish time.",
                "url": edit,
            }
        )
    return items


def panel_context(pp) -> dict:
    """What the composer's "YouTube video" panel shows for one row."""
    from .youtube_readback import panel_details, snapshot_of, video_state

    vid = video_id(pp)
    state = remote_state(pp)
    snapshot = snapshot_of(pp) if vid and not is_deleted(pp) else None
    last_action = state.get("last_action") or {}
    last_action_at = None
    if last_action.get("at"):
        with contextlib.suppress(ValueError, TypeError):
            last_action_at = dt.datetime.fromisoformat(str(last_action["at"]))
    return {
        "pp": pp,
        "video_id": vid or state.get("deleted_video_id", ""),
        "watch_url": watch_url(vid),
        "studio_url": studio_url(vid),
        "deleted": is_deleted(pp),
        "published": pp.status == PlatformPost.Status.PUBLISHED,
        "waiting_for_publish_at": waiting_for_publish_at(pp),
        "waiting_for_launch_unlisted": waiting_for_launch_unlisted(pp),
        "thumbnail": state.get("thumbnail") or {},
        "last_action": last_action,
        "last_action_at": last_action_at,
        "can_delete": bool(vid)
        and not is_deleted(pp)
        and pp.status not in (PlatformPost.Status.SCHEDULED, PlatformPost.Status.PUBLISHING),
        "checklist": studio_checklist(pp),
        # Read back from YouTube (DROIX): the state badge, URL and embed, and
        # the latest videos.list / captions.list snapshot.
        "yt": video_state(pp, snapshot=snapshot, use_snapshot=False),
        "snapshot": snapshot,
        "live": panel_details(snapshot),
        "next_sync_in": _next_sync_in(snapshot),
        # Impressions and CTR from the Reporting API (DROIX).
        "reach": _reach_summary(pp) if vid and not is_deleted(pp) else None,
    }


def _reach_summary(pp) -> dict | None:
    from apps.analytics.youtube_reach import reach_context

    try:
        return reach_context(pp)
    except Exception:
        logger.exception("YouTube reach summary failed for PlatformPost %s", pp.pk)
        return None


def _next_sync_in(snapshot) -> str:
    """When the background read comes round again, as text for the panel."""
    from django.utils.timesince import timeuntil

    if snapshot is None or snapshot.next_sync_at is None:
        return ""
    if snapshot.next_sync_at <= timezone.now() + dt.timedelta(minutes=1):
        return "within a minute"
    return f"in {timeuntil(snapshot.next_sync_at)}"
