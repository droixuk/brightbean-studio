"""YouTube follow-ups (DROIX): caption tracks and playlists, once the video exists.

Both need the video's id, so they run after the upload: a normal publish
(``PublishEngine._publish_platform_post``) or an "upload now" early upload
(``PublishEngine.upload_for_publish_at``). Each calls :func:`request_followups`,
which enqueues :func:`youtube_followups_task` when the row has work. Tracks and
playlists added after the video exists enqueue it straight away.

State lives in ``YouTubeCaptionTrack`` and ``YouTubePlaylistItem`` (see
``apps.publisher.models``), one row per track and per playlist, never in
``platform_extra``. ``platform_extra["playlist_ids"]`` is accepted as an input
too: when present it is the wanted set and the rows follow it.

Idempotency and quota:

* ``captions.insert`` costs 400 units, so a track's caption id is stored the
  moment YouTube returns it. Replacing the file afterwards is ``captions.update``
  (450), never a second insert. A re-upload of identical bytes changes nothing.
* An insert whose outcome is unknown (timeout, 5xx) sets ``needs_reconcile``;
  the retry looks the track up with ``captions.list`` (50) before inserting.
* A playlist add first asks ``playlistItems.list`` (1 unit) whether the video
  is already there, so a retry never adds it twice.
* A spent daily quota stops the run, trips the shared breaker
  (``apps.common.quota``) and puts every due item back for the Pacific-midnight
  reset. It does not count against an item's attempts.
* Anything else retries on ``RETRY_BACKOFF`` up to ``MAX_ATTEMPTS``, then fails
  visibly: the error is on the row (composer panel, REST, MCP) and the post's
  author gets a notification.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta

from background_task import background
from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.composer.models import PlatformPost
from providers.exceptions import (
    APIError,
    OAuthError,
    PublishError,
    QuotaExceededError,
    RateLimitError,
    TokenExpiredError,
    is_long_quota_window,
)

from . import youtube_publish_at, youtube_video
from .models import YouTubeCaptionTrack, YouTubePlaylistItem
from .youtube_languages import InvalidYouTubeLanguageError, normalize_youtube_language, youtube_language_name

logger = logging.getLogger(__name__)

PLAYLIST_IDS_KEY = "playlist_ids"
MAX_ATTEMPTS = getattr(settings, "YOUTUBE_FOLLOWUP_MAX_ATTEMPTS", 5)
RETRY_BACKOFF = [120, 600, 1800, 7200]  # 2 min, 10 min, 30 min, 2 h
# A row left "uploading"/"adding" this long had its worker die mid-call.
STALE_IN_FLIGHT = timedelta(minutes=10)
LOCK_TIMEOUT_SECONDS = 900
BUSY_RETRY_SECONDS = 60
PLAYLIST_CACHE_SECONDS = 3600
MAX_PLAYLISTS_PER_POST = 20
MAX_CAPTION_NAME_LENGTH = 150

_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")


class FollowupError(ValueError):
    """A request the caller can fix; the message is safe to show."""


class FollowupBusyError(FollowupError):
    """The row is being sent to YouTube right now; try again shortly."""


class FollowupUnavailableError(Exception):
    """YouTube could not be asked (quota, connection); the message is safe to show."""


# ---------------------------------------------------------------------------
# The video and the row
# ---------------------------------------------------------------------------


def youtube_video_id(platform_post) -> str:
    """The id of this row's video on YouTube, or "" while it doesn't exist yet."""
    if platform_post.social_account.platform != "youtube":
        return ""
    if platform_post.status == PlatformPost.Status.PUBLISHED and platform_post.platform_post_id:
        return platform_post.platform_post_id
    state = youtube_publish_at.early_upload(platform_post)
    return state.video_id if state else ""


def youtube_platform_post(post, social_account_id=None):
    """The post's YouTube ``PlatformPost``; ``social_account_id`` picks one when there are several."""
    rows = [
        pp for pp in post.platform_posts.select_related("social_account") if pp.social_account.platform == "youtube"
    ]
    if social_account_id is not None:
        rows = [pp for pp in rows if str(pp.social_account_id) == str(social_account_id)]
        if not rows:
            raise FollowupError("This post has no YouTube channel with that social_account_id.")
    if not rows:
        raise FollowupError("This post has no YouTube channel.")
    if len(rows) > 1:
        raise FollowupError("This post targets several YouTube channels; pass social_account_id to pick one.")
    return rows[0]


# ---------------------------------------------------------------------------
# Captions
# ---------------------------------------------------------------------------


def caption_tracks(platform_post):
    return YouTubeCaptionTrack.objects.filter(platform_post=platform_post).order_by("language", "name")


def attach_caption(platform_post, *, uploaded_file, language, name="") -> tuple[YouTubeCaptionTrack, str]:
    """Add or replace the (language, name) caption track. Returns ``(track, outcome)``.

    ``outcome`` is ``"created"``, ``"replaced"`` or ``"unchanged"`` (same bytes as
    the current file: nothing to send). Raises :class:`FollowupError` for a bad
    language or file, :class:`FollowupBusyError` while that track is uploading.
    """
    from apps.media_library.validators import validate_caption_file

    if platform_post.social_account.platform != "youtube":
        raise FollowupError("Captions can only be added to a YouTube post.")
    try:
        language = normalize_youtube_language(language)
    except InvalidYouTubeLanguageError as exc:
        raise FollowupError(str(exc)) from exc
    name = (name or "").strip()
    if len(name) > MAX_CAPTION_NAME_LENGTH:
        raise FollowupError(f"The caption name can be at most {MAX_CAPTION_NAME_LENGTH} characters.")
    if uploaded_file is None:
        raise FollowupError("A caption file (.srt or .vtt) is required.")
    content, errors = validate_caption_file(uploaded_file)
    if errors:
        raise FollowupError(" ".join(errors))

    sha = hashlib.sha256(content).hexdigest()
    filename = (getattr(uploaded_file, "name", "") or "")[:255]
    old_file_name = ""
    with transaction.atomic():
        track = (
            YouTubeCaptionTrack.objects.select_for_update()
            .filter(platform_post=platform_post, language=language, name=name)
            .first()
        )
        if track is not None and track.status == YouTubeCaptionTrack.Status.UPLOADING:
            raise FollowupBusyError("This caption track is being sent to YouTube right now; try again in a minute.")
        if (
            track is not None
            and track.content_sha256 == sha
            and track.status in (YouTubeCaptionTrack.Status.PENDING, YouTubeCaptionTrack.Status.UPLOADED)
        ):
            return track, "unchanged"

        outcome = "replaced" if track is not None else "created"
        if track is None:
            track = YouTubeCaptionTrack(platform_post=platform_post, language=language, name=name)
        else:
            old_file_name = track.file.name
        track.original_filename = filename
        track.file_size = len(content)
        track.content_sha256 = sha
        track.status = YouTubeCaptionTrack.Status.PENDING
        track.error = ""
        track.attempts = 0
        track.next_attempt_at = None
        track.file.save(f"caption.{_extension(filename)}", ContentFile(content), save=False)
        try:
            with transaction.atomic():
                track.save()
        except IntegrityError as exc:
            # The same (language, name) was created by a concurrent request.
            _delete_stored_file(track.file.name)
            raise FollowupBusyError("This caption track was just added by another request; try again.") from exc
        if old_file_name and old_file_name != track.file.name:
            transaction.on_commit(lambda n=old_file_name: _delete_stored_file(n))
        _enqueue_after_commit(platform_post)
    return track, outcome


def remove_caption(track) -> str:
    """Remove a track: ``"deleted"`` at once, or ``"deleting"`` when it must come off YouTube first."""
    with transaction.atomic():
        track = YouTubeCaptionTrack.objects.select_for_update().select_related("platform_post").get(pk=track.pk)
        if track.status == YouTubeCaptionTrack.Status.UPLOADING:
            raise FollowupBusyError("This caption track is being sent to YouTube right now; try again in a minute.")
        if track.youtube_caption_id:
            track.status = YouTubeCaptionTrack.Status.DELETING
            track.error = ""
            track.attempts = 0
            track.next_attempt_at = None
            track.save(update_fields=["status", "error", "attempts", "next_attempt_at", "updated_at"])
            _enqueue_after_commit(track.platform_post, force=True)
            return "deleting"
        file_name = track.file.name
        track.delete()
        transaction.on_commit(lambda: _delete_stored_file(file_name))
    return "deleted"


def serialize_caption(track, *, video_exists: bool | None = None) -> dict:
    return {
        "id": str(track.id),
        "language": track.language,
        "language_name": youtube_language_name(track.language),
        "name": track.name,
        "filename": track.original_filename,
        "file_size": track.file_size,
        "status": track.status,
        "waiting_for_video": bool(video_exists is False and track.status == YouTubeCaptionTrack.Status.PENDING),
        "youtube_caption_id": track.youtube_caption_id or None,
        "error": track.error or None,
        "attempts": track.attempts,
        "next_attempt_at": _iso(track.next_attempt_at),
        "uploaded_at": _iso(track.uploaded_at),
        "created_at": _iso(track.created_at),
        "updated_at": _iso(track.updated_at),
    }


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


def playlist_items(platform_post):
    return YouTubePlaylistItem.objects.filter(platform_post=platform_post).order_by("created_at")


def clean_playlist_ids(values) -> list[str]:
    """Validated, de-duplicated playlist ids in the order given."""
    if values is None:
        values = []
    if isinstance(values, str):
        values = [v for v in re.split(r"[\s,]+", values) if v]
    if not isinstance(values, (list, tuple)):
        raise FollowupError("playlist_ids must be a list of YouTube playlist ids.")
    cleaned: list[str] = []
    for value in values:
        playlist_id = str(value or "").strip()
        if not _PLAYLIST_ID_RE.match(playlist_id):
            raise FollowupError(f"'{playlist_id}' isn't a YouTube playlist id.")
        if playlist_id not in cleaned:
            cleaned.append(playlist_id)
    if len(cleaned) > MAX_PLAYLISTS_PER_POST:
        raise FollowupError(f"At most {MAX_PLAYLISTS_PER_POST} playlists per video.")
    return cleaned


def set_playlists(platform_post, playlist_ids, *, titles: dict | None = None) -> list[YouTubePlaylistItem]:
    """Make ``playlist_ids`` the playlists this video goes into.

    New ids become pending rows; a failed one is retried; one no longer wanted
    is dropped (a video already added stays in that playlist on YouTube:
    remove it in YouTube Studio). Also written to
    ``platform_extra["playlist_ids"]`` so that input channel agrees.
    """
    if platform_post.social_account.platform != "youtube":
        raise FollowupError("Playlists can only be set on a YouTube post.")
    ids = clean_playlist_ids(playlist_ids)
    titles = titles if titles is not None else _cached_playlist_titles(platform_post.social_account_id)
    with transaction.atomic():
        row = PlatformPost.objects.select_for_update().get(pk=platform_post.pk)
        _apply_playlist_selection(row, ids, titles)
        extra = dict(row.platform_extra or {})
        if ids:
            extra[PLAYLIST_IDS_KEY] = ids
        else:
            extra.pop(PLAYLIST_IDS_KEY, None)
        row.platform_extra = extra
        row.save(update_fields=["platform_extra", "updated_at"])
        platform_post.platform_extra = row.platform_extra
        _enqueue_after_commit(platform_post)
    return list(playlist_items(platform_post))


def ensure_playlist_rows(platform_post) -> None:
    """Bring the rows in line with ``platform_extra["playlist_ids"]`` when that key is set."""
    extra = platform_post.platform_extra or {}
    if PLAYLIST_IDS_KEY not in extra:
        return
    try:
        ids = clean_playlist_ids(extra.get(PLAYLIST_IDS_KEY))
    except FollowupError:
        logger.warning("Ignoring invalid playlist_ids on PlatformPost %s", platform_post.id)
        return
    current = list(playlist_items(platform_post).values_list("playlist_id", flat=True))
    if current == ids or (set(current) == set(ids) and len(current) == len(ids)):
        return
    with transaction.atomic():
        _apply_playlist_selection(platform_post, ids, _cached_playlist_titles(platform_post.social_account_id))


def _apply_playlist_selection(platform_post, ids: list[str], titles: dict) -> None:
    existing = {item.playlist_id: item for item in YouTubePlaylistItem.objects.filter(platform_post=platform_post)}
    stale = [item.pk for pid, item in existing.items() if pid not in ids]
    if stale:
        YouTubePlaylistItem.objects.filter(pk__in=stale).delete()
    for playlist_id in ids:
        item = existing.get(playlist_id)
        title = (titles.get(playlist_id) or "")[:255]
        if item is None:
            YouTubePlaylistItem.objects.create(
                platform_post=platform_post, playlist_id=playlist_id, playlist_title=title
            )
            continue
        fields = []
        if title and item.playlist_title != title:
            item.playlist_title = title
            fields.append("playlist_title")
        if item.status == YouTubePlaylistItem.Status.FAILED:
            item.status = YouTubePlaylistItem.Status.PENDING
            item.error = ""
            item.attempts = 0
            item.next_attempt_at = None
            fields += ["status", "error", "attempts", "next_attempt_at"]
        if fields:
            item.save(update_fields=[*fields, "updated_at"])


def serialize_playlist_item(item, *, video_exists: bool | None = None) -> dict:
    return {
        "id": str(item.id),
        "playlist_id": item.playlist_id,
        "title": item.playlist_title,
        "status": item.status,
        "waiting_for_video": bool(video_exists is False and item.status == YouTubePlaylistItem.Status.PENDING),
        "youtube_playlist_item_id": item.youtube_playlist_item_id or None,
        "error": item.error or None,
        "attempts": item.attempts,
        "next_attempt_at": _iso(item.next_attempt_at),
        "added_at": _iso(item.added_at),
    }


def _playlists_cache_key(social_account_id) -> str:
    return f"yt-channel-playlists:{social_account_id}"


def _cached_playlist_titles(social_account_id) -> dict:
    try:
        cached = cache.get(_playlists_cache_key(social_account_id))
    except Exception:
        return {}
    return {p["id"]: p.get("title", "") for p in (cached or {}).get("playlists", [])}


def channel_playlists(account, *, refresh: bool = False) -> dict:
    """The channel's playlists, cached for an hour: ``{"playlists", "fetched_at", "cached"}``.

    ``refresh`` asks YouTube again (``playlists.list``, 1 unit per 50).
    Raises :class:`FollowupUnavailableError` when YouTube can't be asked and
    nothing is cached.
    """
    from apps.common.quota import credential_key, quota_blocked_until

    if account.platform != "youtube":
        raise FollowupError("Playlists are only available for YouTube channels.")
    key = _playlists_cache_key(account.id)
    cached = None
    try:
        cached = cache.get(key)
    except Exception:
        logger.warning("Playlist cache read failed", exc_info=True)
    if cached is not None and not refresh:
        return {**cached, "cached": True}

    from apps.publisher.engine import _provider_and_access_token, _resolve_publish_credentials

    blocked = quota_blocked_until("youtube", credential_key(_resolve_publish_credentials(account)), "data")
    if blocked is not None:
        if cached is not None:
            return {**cached, "cached": True}
        raise FollowupUnavailableError(f"YouTube's daily API quota is used up.{_reset_phrase(blocked)}")
    try:
        provider, access_token = _provider_and_access_token(account)
        playlists = provider.list_playlists(access_token)
    except Exception as exc:
        logger.warning("Could not list YouTube playlists for %s: %s", account.id, exc)
        if cached is not None:
            return {**cached, "cached": True}
        raise FollowupUnavailableError(_friendly_error(exc, subject="playlists")) from exc
    value = {"playlists": playlists, "fetched_at": timezone.now().isoformat()}
    try:
        cache.set(key, value, PLAYLIST_CACHE_SECONDS)
    except Exception:
        logger.warning("Playlist cache write failed", exc_info=True)
    return {**value, "cached": False}


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


def _due_filter(now):
    return Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)


def has_pending_work(platform_post) -> bool:
    extra = platform_post.platform_extra or {}
    return (
        bool(extra.get(PLAYLIST_IDS_KEY))
        or YouTubeCaptionTrack.objects.filter(
            platform_post=platform_post,
            status__in=[YouTubeCaptionTrack.Status.PENDING, YouTubeCaptionTrack.Status.DELETING],
        ).exists()
        or YouTubePlaylistItem.objects.filter(
            platform_post=platform_post, status=YouTubePlaylistItem.Status.PENDING
        ).exists()
    )


def request_followups(platform_post) -> bool:
    """Enqueue the follow-up task for a row whose video now exists. Never raises.

    Called by both upload paths right after they record the video id; safe to
    call when there is nothing to do.
    """
    try:
        if platform_post.social_account.platform != "youtube":
            return False
        if not has_pending_work(platform_post):
            return False
        _enqueue_after_commit(platform_post, force=True)
        return True
    except Exception:
        logger.exception("Could not request YouTube follow-ups for PlatformPost %s", platform_post.id)
        return False


def _enqueue_after_commit(platform_post, *, force: bool = False) -> None:
    """Run the task once the current transaction commits, if the video exists (or ``force``)."""
    if not force and not youtube_video_id(platform_post):
        return
    transaction.on_commit(lambda pid=str(platform_post.id): enqueue(pid))


def enqueue(platform_post_id, run_at: datetime | None = None) -> None:
    """(Re)schedule this row's task for ``run_at`` (default now); one queued task per row."""
    from background_task.tasks import TaskSchedule

    try:
        youtube_followups_task(
            str(platform_post_id),
            schedule={"run_at": run_at or timezone.now(), "action": TaskSchedule.RESCHEDULE_EXISTING},
        )
    except Exception:
        logger.exception("Could not enqueue YouTube follow-ups for PlatformPost %s", platform_post_id)


@background(schedule=0)
def youtube_followups_task(platform_post_id):
    """Upload pending caption tracks and add the video to its playlists. See the module docstring."""
    outcome = process_followups(platform_post_id)
    logger.info("YouTube follow-ups for PlatformPost %s: %s", platform_post_id, outcome)


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------


class _QuotaStopError(Exception):
    def __init__(self, until, message):
        super().__init__(message)
        self.until = until
        self.message = message


def process_followups(platform_post_id) -> str:
    """Do whatever is due for one row. Returns a short summary for the log."""
    try:
        pp = PlatformPost.objects.select_related("social_account__workspace", "post__author").get(pk=platform_post_id)
    except PlatformPost.DoesNotExist:
        return "missing"
    if pp.social_account.platform != "youtube":
        return "not_youtube"

    lock_key = f"yt-followups-lock:{pp.id}"
    try:
        acquired = bool(cache.add(lock_key, 1, LOCK_TIMEOUT_SECONDS))
    except Exception:
        # No cache, no lock: the general worker lane runs one task at a time.
        acquired = True
    if not acquired:
        enqueue(pp.id, timezone.now() + timedelta(seconds=BUSY_RETRY_SECONDS))
        return "busy"

    video_id = youtube_video_id(pp)
    try:
        return _FollowupRun(pp, video_id).run()
    finally:
        try:
            cache.delete(lock_key)
        except Exception:
            logger.warning("Could not release the YouTube follow-up lock", exc_info=True)
        _schedule_next(pp, video_id)


class _FollowupRun:
    def __init__(self, platform_post, video_id: str):
        self.pp = platform_post
        self.video_id = video_id
        self.provider = None
        self.access_token = ""
        self.done: list[str] = []
        self.credential_key = ""

    # -- orchestration --------------------------------------------------

    def run(self) -> str:
        from apps.common.quota import credential_key, quota_blocked_until
        from apps.publisher.engine import _resolve_publish_credentials

        now = timezone.now()
        if self.video_id:
            ensure_playlist_rows(self.pp)
        self._recover_stale(now)

        deletes = list(
            YouTubeCaptionTrack.objects.filter(
                platform_post=self.pp, status=YouTubeCaptionTrack.Status.DELETING
            ).filter(_due_filter(now))
        )
        playlists, uploads = [], []
        if self.video_id:
            playlists = list(
                YouTubePlaylistItem.objects.filter(platform_post=self.pp, status=YouTubePlaylistItem.Status.PENDING)
                .filter(_due_filter(now))
                .order_by("created_at")
            )
            uploads = list(
                YouTubeCaptionTrack.objects.filter(platform_post=self.pp, status=YouTubeCaptionTrack.Status.PENDING)
                .filter(_due_filter(now))
                .order_by("language", "name")
            )
        if not (deletes or playlists or uploads):
            return "nothing_due" if self.video_id else "no_video"

        self.credential_key = credential_key(_resolve_publish_credentials(self.pp.social_account))
        blocked = quota_blocked_until("youtube", self.credential_key, "data")
        if blocked is not None:
            self._defer(deletes + playlists + uploads, blocked, _quota_message(blocked))
            return "quota_blocked"

        from apps.publisher.engine import _provider_and_access_token

        try:
            self.provider, self.access_token = _provider_and_access_token(self.pp.social_account)
        except Exception as exc:
            try:
                for item in deletes + playlists + uploads:
                    self._failed(item, exc, op="connect")
            except _QuotaStopError as stop:
                self._defer(deletes + playlists + uploads, stop.until, stop.message)
            return "no_provider"

        # Cheapest first: a nearly spent quota still lets the 50-unit calls through.
        try:
            for track in deletes:
                self._delete_caption(track)
            for item in playlists:
                self._add_to_playlist(item)
            for track in uploads:
                self._upload_caption(track)
        except _QuotaStopError as stop:
            remaining = [
                *YouTubeCaptionTrack.objects.filter(
                    platform_post=self.pp,
                    status__in=[YouTubeCaptionTrack.Status.PENDING, YouTubeCaptionTrack.Status.DELETING],
                ).filter(_due_filter(timezone.now())),
                *YouTubePlaylistItem.objects.filter(
                    platform_post=self.pp, status=YouTubePlaylistItem.Status.PENDING
                ).filter(_due_filter(timezone.now())),
            ]
            self._defer(remaining, stop.until, stop.message)
            self.done.append("quota_exhausted")
        return ", ".join(self.done) or "nothing_done"

    def _recover_stale(self, now) -> None:
        """Rows left in flight by a dead worker go back to pending; an insert's outcome is unknown."""
        cutoff = now - STALE_IN_FLIGHT
        YouTubeCaptionTrack.objects.filter(
            platform_post=self.pp, status=YouTubeCaptionTrack.Status.UPLOADING, updated_at__lt=cutoff
        ).update(status=YouTubeCaptionTrack.Status.PENDING, needs_reconcile=True, updated_at=now)
        YouTubePlaylistItem.objects.filter(
            platform_post=self.pp, status=YouTubePlaylistItem.Status.ADDING, updated_at__lt=cutoff
        ).update(status=YouTubePlaylistItem.Status.PENDING, updated_at=now)

    @staticmethod
    def _defer(items, until, message) -> None:
        for item in items:
            type(item).objects.filter(pk=item.pk).update(
                next_attempt_at=until, error=message, updated_at=timezone.now()
            )

    # -- captions ---------------------------------------------------------

    def _upload_caption(self, track) -> None:
        claimed = YouTubeCaptionTrack.objects.filter(pk=track.pk, status=YouTubeCaptionTrack.Status.PENDING).update(
            status=YouTubeCaptionTrack.Status.UPLOADING, updated_at=timezone.now()
        )
        if not claimed:
            return
        track.refresh_from_db()
        try:
            with track.file.open("rb") as handle:
                content = handle.read()
        except Exception as exc:
            logger.warning("Caption file for track %s is unreadable: %s", track.id, exc)
            self._failed(
                track, PublishError("The caption file is missing from storage; upload it again.", retryable=False)
            )
            return

        filename = track.file.name
        caption_id = track.youtube_caption_id if track.youtube_video_id == self.video_id else ""
        inserting = not caption_id
        try:
            if caption_id:
                try:
                    resource = self.provider.update_caption(
                        self.access_token, caption_id, content=content, filename=filename
                    )
                    caption_id = resource.get("id") or caption_id
                except APIError as exc:
                    if exc.status_code != 404:
                        raise
                    # Deleted on YouTube since: put it back.
                    inserting, caption_id = True, ""
            if inserting:
                if track.needs_reconcile:
                    caption_id = self._find_caption(track)
                    if caption_id:
                        # The lost attempt did land. Send the current file only if it differs.
                        YouTubeCaptionTrack.objects.filter(pk=track.pk).update(
                            youtube_caption_id=caption_id, youtube_video_id=self.video_id, needs_reconcile=False
                        )
                        inserting = False
                        if track.remote_sha256 and track.remote_sha256 != track.content_sha256:
                            self.provider.update_caption(
                                self.access_token, caption_id, content=content, filename=filename
                            )
                if inserting:
                    YouTubeCaptionTrack.objects.filter(pk=track.pk).update(remote_sha256=track.content_sha256)
                    resource = self.provider.upload_caption(
                        self.access_token,
                        self.video_id,
                        language=track.language,
                        name=track.name,
                        content=content,
                        filename=filename,
                    )
                    caption_id = resource.get("id", "")
        except Exception as exc:
            self._failed(track, exc, op="caption_insert" if inserting else "caption_update")
            return

        now = timezone.now()
        YouTubeCaptionTrack.objects.filter(pk=track.pk).update(
            youtube_caption_id=caption_id,
            youtube_video_id=self.video_id,
            remote_sha256=track.content_sha256,
            needs_reconcile=False,
            uploaded_at=now,
        )
        YouTubeCaptionTrack.objects.filter(pk=track.pk, status=YouTubeCaptionTrack.Status.UPLOADING).update(
            status=YouTubeCaptionTrack.Status.UPLOADED, error="", next_attempt_at=None, updated_at=now
        )
        self.done.append(f"caption {track.language}{' updated' if not inserting else ''}")

    def _find_caption(self, track) -> str:
        for item in self.provider.list_captions(self.access_token, self.video_id):
            snippet = item.get("snippet") or {}
            if (
                (snippet.get("trackKind") or "standard").lower() == "standard"
                and snippet.get("language") == track.language
                and (snippet.get("name") or "") == track.name
            ):
                return item.get("id", "")
        return ""

    def _delete_caption(self, track) -> None:
        try:
            self.provider.delete_caption(self.access_token, track.youtube_caption_id)
        except APIError as exc:
            if exc.status_code != 404:
                self._failed(track, exc, op="caption_delete")
                return
        except Exception as exc:
            self._failed(track, exc, op="caption_delete")
            return
        file_name = track.file.name
        deleted, _ = YouTubeCaptionTrack.objects.filter(
            pk=track.pk, status=YouTubeCaptionTrack.Status.DELETING
        ).delete()
        if deleted:
            _delete_stored_file(file_name)
        else:
            # Re-attached while it was being deleted: it is gone from YouTube, so insert it again.
            YouTubeCaptionTrack.objects.filter(pk=track.pk).update(youtube_caption_id="", youtube_video_id="")
        self.done.append(f"caption {track.language} deleted")

    # -- playlists ----------------------------------------------------------

    def _add_to_playlist(self, item) -> None:
        claimed = YouTubePlaylistItem.objects.filter(pk=item.pk, status=YouTubePlaylistItem.Status.PENDING).update(
            status=YouTubePlaylistItem.Status.ADDING, updated_at=timezone.now()
        )
        if not claimed:
            return
        item.refresh_from_db()
        try:
            item_id = self.provider.find_playlist_item(self.access_token, item.playlist_id, self.video_id)
            if not item_id:
                try:
                    item_id = self.provider.add_to_playlist(self.access_token, item.playlist_id, self.video_id)
                except APIError as exc:
                    if exc.status_code != 409:
                        raise
                    item_id = ""  # YouTube says it is already there.
        except Exception as exc:
            self._failed(item, exc, op="playlist_add")
            return
        now = timezone.now()
        YouTubePlaylistItem.objects.filter(pk=item.pk).update(
            youtube_playlist_item_id=item_id or "",
            youtube_video_id=self.video_id,
            status=YouTubePlaylistItem.Status.ADDED,
            error="",
            next_attempt_at=None,
            added_at=now,
            updated_at=now,
        )
        self.done.append(f"playlist {item.playlist_id}")

    # -- failures -------------------------------------------------------------

    def _failed(self, item, exc, *, op: str = "") -> None:
        """Record a failure on ``item``: wait for the quota, retry with backoff, or fail and tell the author."""
        model = type(item)
        is_caption = model is YouTubeCaptionTrack
        in_flight = YouTubeCaptionTrack.Status.UPLOADING if is_caption else YouTubePlaylistItem.Status.ADDING
        if is_caption and (op == "caption_delete" or item.status == YouTubeCaptionTrack.Status.DELETING):
            back_to = YouTubeCaptionTrack.Status.DELETING
        else:
            back_to = YouTubeCaptionTrack.Status.PENDING if is_caption else YouTubePlaylistItem.Status.PENDING
        subject = _subject(item, op)
        now = timezone.now()

        if isinstance(exc, RateLimitError):
            # A refusal before the write: nothing was created, and the item is not to blame.
            until = getattr(exc, "resets_at", None) or now + timedelta(seconds=RETRY_BACKOFF[0])
            message = _friendly_error(exc, subject=subject)
            if isinstance(exc, QuotaExceededError):
                from apps.common.quota import trip_from_exception

                try:
                    trip_from_exception("youtube", self.credential_key, exc)
                except Exception:
                    logger.warning("Could not trip the YouTube quota breaker", exc_info=True)
            model.objects.filter(pk=item.pk).filter(Q(status=in_flight) | Q(status=back_to)).update(
                status=back_to, next_attempt_at=until, error=message, updated_at=now
            )
            raise _QuotaStopError(until, message)

        attempts = item.attempts + 1
        ambiguous = _is_ambiguous(exc)
        retryable = _is_retryable(exc, op=op)
        message = _friendly_error(exc, subject=subject)
        log = logger.warning if isinstance(exc, (APIError, OAuthError, PublishError)) else logger.exception
        log("YouTube follow-up (%s) for %s %s failed (attempt %d): %s", op, model.__name__, item.pk, attempts, exc)

        fields = {"attempts": attempts, "updated_at": now}
        if is_caption and op == "caption_insert" and ambiguous:
            fields["needs_reconcile"] = True
        if retryable and attempts < MAX_ATTEMPTS:
            retry_at = now + timedelta(seconds=RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)])
            fields.update(
                status=back_to, next_attempt_at=retry_at, error=f"{message} Retrying at {retry_at:%H:%M} UTC."
            )
            model.objects.filter(pk=item.pk).filter(Q(status=in_flight) | Q(status=back_to)).update(**fields)
            return

        failed = YouTubeCaptionTrack.Status.FAILED if is_caption else YouTubePlaylistItem.Status.FAILED
        fields.update(status=failed, next_attempt_at=None, error=message)
        settled = model.objects.filter(pk=item.pk).filter(Q(status=in_flight) | Q(status=back_to)).update(**fields)
        if settled:
            _notify_failure(self.pp, subject, message)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _schedule_next(platform_post, video_id: str) -> None:
    """Queue the next run for the earliest item still waiting, if any."""
    try:
        statuses = [YouTubeCaptionTrack.Status.DELETING]
        if video_id:
            statuses.append(YouTubeCaptionTrack.Status.PENDING)
        times = list(
            YouTubeCaptionTrack.objects.filter(platform_post=platform_post, status__in=statuses).values_list(
                "next_attempt_at", flat=True
            )
        )
        if video_id:
            times += list(
                YouTubePlaylistItem.objects.filter(
                    platform_post=platform_post, status=YouTubePlaylistItem.Status.PENDING
                ).values_list("next_attempt_at", flat=True)
            )
        if not times:
            return
        now = timezone.now()
        enqueue(platform_post.id, max(min(t or now for t in times), now))
    except Exception:
        logger.exception("Could not schedule the next YouTube follow-up run for %s", platform_post.id)


def _is_ambiguous(exc) -> bool:
    """Whether YouTube may have acted before the failure (timeout, dropped connection, 5xx)."""
    if isinstance(exc, RateLimitError):
        return False
    status = getattr(exc, "status_code", None)
    return status is None or status >= 500


def _is_retryable(exc, *, op: str) -> bool:
    if not getattr(exc, "retryable", True):
        return False
    if isinstance(exc, RateLimitError | TokenExpiredError):
        return True
    status = getattr(exc, "status_code", None)
    if status is None or status >= 500 or status == 401:
        return True
    # Right after an upload the video can take a moment to be visible to the captions API.
    return status == 404 and op == "caption_insert"


def _subject(item, op: str) -> str:
    if isinstance(item, YouTubePlaylistItem):
        return f"playlist '{item.playlist_title or item.playlist_id}'"
    label = youtube_language_name(item.language) + (f" ({item.name})" if item.name else "")
    if op == "caption_delete":
        return f"removal of the {label} caption track"
    return f"{label} caption track"


def _friendly_error(exc, *, subject: str) -> str:
    """A sentence about ``exc`` that is safe to show (no response bodies)."""
    from providers.google_errors import google_error_message

    detail = google_error_message(getattr(exc, "raw_response", None) or {})
    if len(detail) > 300 or '{"' in detail:
        detail = ""
    suffix = f": {detail}" if detail else "."

    if isinstance(exc, QuotaExceededError):
        if is_long_quota_window(exc):
            return _quota_message(getattr(exc, "resets_at", None))
        return "YouTube is rate-limiting requests for a few minutes."
    if isinstance(exc, RateLimitError):
        return "YouTube is rate-limiting requests for a few minutes."
    status = getattr(exc, "status_code", None)
    if isinstance(exc, TokenExpiredError | OAuthError) or status == 401:
        return "The YouTube connection has expired. Reconnect the channel in BrightBean."
    if type(exc) is PublishError and str(exc) and '{"' not in str(exc):
        return str(exc)
    if status == 403:
        return f"YouTube refused the {subject}{suffix} If this keeps happening, reconnect the channel."
    if status == 404:
        return f"YouTube couldn't find the video or {subject}{suffix}"
    if status is not None and 400 <= status < 500:
        return f"YouTube rejected the {subject}{suffix}"
    return f"YouTube was unavailable while sending the {subject}."


def _quota_message(resets_at) -> str:
    return f"YouTube's daily API quota is used up.{_reset_phrase(resets_at)}"


def _reset_phrase(resets_at) -> str:
    if not resets_at:
        return ""
    try:
        return f" Retrying after {resets_at.astimezone(UTC):%H:%M} UTC."
    except (AttributeError, TypeError, ValueError):
        return ""


def _notify_failure(platform_post, subject: str, message: str) -> None:
    """Tell the post's author, like a failed publish does. Best-effort."""
    try:
        from apps.notifications.engine import notify
        from apps.notifications.models import EventType

        author = platform_post.post.author
        if not author:
            return
        notify(
            author,
            EventType.POST_FAILED,
            title=f"YouTube: {subject} failed",
            body=message,
            data={
                "post_id": str(platform_post.post_id),
                "platform_post_id": str(platform_post.id),
                "platform": "youtube",
                **youtube_video.notification_links(platform_post),
            },
        )
    except Exception:
        logger.exception("Could not notify the author about a YouTube follow-up failure on %s", platform_post.id)


def _delete_stored_file(name: str) -> None:
    if not name:
        return
    try:
        default_storage.delete(name)
    except Exception:
        logger.warning("Could not delete caption file %s", name, exc_info=True)


def _extension(filename: str) -> str:
    return "vtt" if str(filename).lower().endswith(".vtt") else "srt"


def _iso(value) -> str | None:
    return value.isoformat() if value else None
