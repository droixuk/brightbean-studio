"""Read a YouTube post's video back from YouTube (DROIX).

What BrightBean shows about a video that is on YouTube — its URL, embed code
and live state (processing, private until its publish time, public, failed,
rejected, deleted) — and the snapshot behind it.

* :func:`video_state` — the state badge, links and embed for one row. Works
  without a snapshot (from BrightBean's own record), and with one says what
  YouTube says now. Used by every screen that lists a YouTube post, and by the
  REST/MCP ``youtube`` block.
* :func:`refresh` — "Refresh from YouTube": ``videos.list`` with every part
  (1 unit) and ``captions.list`` (50 units), now.
* :func:`sweep` — the recurring task. Gives every YouTube row with a video a
  ``YouTubeVideoSnapshot`` and re-reads the due ones, up to 50 videos per
  ``videos.list`` call per channel:

  ====================================  ==============
  processing (upload or transcode)      every 3 min
  private, waiting for its publish time every 10 min
  first 48 h after it went public       every 30 min
  afterwards                            daily
  gone from YouTube                     daily, 7 days
  ====================================  ==============

  ``captions.list`` costs 50 units, so it runs only when processing has
  finished (first read), once more a day after publishing (YouTube's automatic
  captions are there by then) and on demand.

Quota: everything here spends the Data API's regular pool, so it honours and
trips the shared breaker (``apps.common.quota``, scope ``data``) like the
inbox, analytics and health checks.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.composer.models import PlatformPost
from providers.exceptions import QuotaExceededError
from providers.youtube import (
    PROCESSING_FAILURE_REASONS,
    REJECTION_REASONS,
    UPLOAD_FAILURE_REASONS,
    youtube_caption_readback,
    youtube_embed_html,
    youtube_video_readback,
)

from . import youtube_publish_at, youtube_video
from .models import YouTubeVideoSnapshot

logger = logging.getLogger(__name__)

PROCESSING_INTERVAL = timedelta(minutes=3)
SCHEDULED_INTERVAL = timedelta(minutes=10)
FRESH_INTERVAL = timedelta(minutes=30)
FRESH_WINDOW = timedelta(hours=48)
SETTLED_INTERVAL = timedelta(hours=24)
MISSING_RECHECK = timedelta(hours=24)
MISSING_GIVE_UP = timedelta(days=7)
FAILURE_BACKOFF_BASE = timedelta(minutes=5)
FAILURE_BACKOFF_MAX = timedelta(hours=6)
# The second automatic captions.list, for YouTube's automatic (ASR) tracks.
CAPTIONS_SECOND_LOOK = timedelta(hours=24)
# A "Refresh" click re-reads captions only if the last read is older than this.
MANUAL_CAPTIONS_MIN_GAP = timedelta(minutes=2)
SWEEP_INTERVAL_SECONDS = 60
SWEEP_BATCH = 500

# Quota units, for the docs and the API response.
VIDEOS_LIST_UNITS = 1
CAPTIONS_LIST_UNITS = 50


class ReadbackError(Exception):
    """A refresh could not be done; the message is for the team."""

    def __init__(self, message: str, *, precondition: bool = False):
        super().__init__(message)
        self.precondition = precondition


# ---------------------------------------------------------------------------
# Which rows have a video
# ---------------------------------------------------------------------------


def current_video_id(pp) -> str:
    """The video BrightBean put on YouTube for this row, unless deleted through BrightBean."""
    if not youtube_video.is_youtube(pp) or youtube_video.is_deleted(pp):
        return ""
    return youtube_video.video_id(pp)


def _rows_with_a_video():
    return PlatformPost.objects.filter(social_account__platform="youtube").filter(
        Q(status=PlatformPost.Status.PUBLISHED, platform_post_id__gt="")
        | Q(platform_extra__has_key=youtube_publish_at.VIDEO_ID_KEY)
    )


def snapshot_of(pp) -> YouTubeVideoSnapshot | None:
    try:
        return pp.youtube_snapshot
    except YouTubeVideoSnapshot.DoesNotExist:
        return None


def ensure_snapshot(pp, *, now=None) -> YouTubeVideoSnapshot | None:
    """This row's snapshot row, created (due now) if missing; reset if the video changed."""
    vid = current_video_id(pp)
    if not vid:
        return None
    now = now or timezone.now()
    snap, created = YouTubeVideoSnapshot.objects.get_or_create(
        platform_post=pp, defaults={"video_id": vid, "next_sync_at": now}
    )
    if not created and snap.video_id != vid:
        # A new upload (re-scheduled after a delete): nothing of the old copy applies.
        snap.video_id = vid
        snap.data, snap.captions = {}, []
        snap.fetched_at = snap.captions_fetched_at = snap.missing_since = None
        snap.error = snap.captions_error = ""
        snap.failure_count = 0
        snap.next_sync_at = now
        snap.save()
    pp.youtube_snapshot = snap
    return snap


# ---------------------------------------------------------------------------
# Cadence
# ---------------------------------------------------------------------------


def _parse_dt(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _launch_at(pp) -> datetime | None:
    """When BrightBean makes an "unlisted until launch" video public, while it is still waiting."""
    if pp.status not in (PlatformPost.Status.SCHEDULED, PlatformPost.Status.PUBLISHING):
        return None
    early = youtube_publish_at.early_upload(pp)
    if early is None or not early.unlisted_mode:
        return None
    return youtube_publish_at.effective_scheduled_at(pp)


def _went_public_at(data: dict, pp) -> datetime | None:
    """When the video became public (or unlisted), if it has."""
    status = data.get("status") or {}
    privacy = status.get("privacy_status")
    if privacy == "private":
        when = _parse_dt(status.get("publish_at"))
        # YouTube flips it at publishAt; until the next read still says private.
        return when if when and when <= timezone.now() else None
    if privacy in ("public", "unlisted"):
        return pp.published_at or _parse_dt((data.get("snippet") or {}).get("published_at"))
    return pp.published_at if pp.status == PlatformPost.Status.PUBLISHED else None


def phase(data: dict, pp, now=None) -> str:
    """``processing``, ``scheduled``, ``fresh``, ``settled`` or ``failed``."""
    now = now or timezone.now()
    status = data.get("status") or {}
    processing = (data.get("processing") or {}).get("status")
    upload = status.get("upload_status")
    if upload in ("failed", "rejected", "deleted") or processing in ("failed", "terminated"):
        return "failed"
    if processing == "processing" or (upload == "uploaded" and processing != "succeeded"):
        return "processing"
    publish_at = _parse_dt(status.get("publish_at"))
    if status.get("privacy_status") == "private" and publish_at and publish_at > now:
        return "scheduled"
    if _launch_at(pp) is not None:
        return "scheduled"  # unlisted until BrightBean makes it public
    went_public = _went_public_at(data, pp)
    if went_public and now - went_public < FRESH_WINDOW:
        return "fresh"
    return "settled"


def next_sync_after(snap: YouTubeVideoSnapshot, pp, now=None) -> datetime | None:
    """When the sweep should read this video again, after a successful read."""
    now = now or timezone.now()
    if snap.missing_since:
        return None if now - snap.missing_since >= MISSING_GIVE_UP else now + MISSING_RECHECK
    return now + {
        "processing": PROCESSING_INTERVAL,
        "scheduled": SCHEDULED_INTERVAL,
        "fresh": FRESH_INTERVAL,
    }.get(phase(snap.data or {}, pp, now), SETTLED_INTERVAL)


def failure_backoff(failure_count: int) -> timedelta:
    doublings = min(max(failure_count - 1, 0), 10)
    return min(FAILURE_BACKOFF_BASE * (2**doublings), FAILURE_BACKOFF_MAX)


def wants_captions(snap: YouTubeVideoSnapshot, pp, now=None, *, manual: bool = False) -> bool:
    """Whether this read should also spend 50 units on ``captions.list``."""
    now = now or timezone.now()
    if snap.missing_since or not snap.data:
        return False
    last = snap.captions_fetched_at
    if manual:
        return last is None or now - last >= MANUAL_CAPTIONS_MIN_GAP
    if phase(snap.data, pp, now) in ("processing", "failed"):
        return False
    if last is None:
        return True
    went_public = _went_public_at(snap.data, pp)
    if went_public is None:
        return False
    second_look = went_public + CAPTIONS_SECOND_LOOK
    return last < second_look <= now


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _generation_holds(account, generation) -> bool:
    """The grant the read used is still the account's (not purged or replaced meanwhile)."""
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.select_for_update().filter(pk=account.pk, youtube_data_generation=generation).exists()


def _sync_account(
    account, snaps: list[YouTubeVideoSnapshot], *, manual: bool, now, captions: bool | None = None
) -> dict[str, str]:
    """Read ``snaps`` (all on ``account``) back from YouTube. Returns ``{snapshot id: outcome}``.

    ``captions=False`` skips ``captions.list``; ``None`` leaves it to :func:`wants_captions`.
    """
    from apps.common import quota
    from apps.publisher.engine import _provider_and_access_token
    from apps.social_accounts.error_messages import friendly_publish_error

    outcomes: dict[str, str] = {}

    def back_off(exc: Exception) -> dict[str, str]:
        message = friendly_publish_error(exc)[:1000]
        logger.warning("YouTube read-back failed for account %s: %s", account.pk, exc)
        for snap in snaps:
            snap.failure_count += 1
            YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(
                error=message,
                failure_count=snap.failure_count,
                next_sync_at=now + failure_backoff(snap.failure_count),
            )
            snap.error = message
        if manual:
            raise ReadbackError(message) from exc
        return {str(s.pk): "error" for s in snaps}

    try:
        provider, access_token = _provider_and_access_token(account)
    except Exception as exc:
        return back_off(exc)
    key = quota.credential_key(getattr(provider, "credentials", None))
    blocked_until = quota.quota_blocked_until("youtube", key, "data")
    if blocked_until:
        if manual:
            raise ReadbackError(
                f"YouTube's daily quota is spent; reading the video works again after {blocked_until:%H:%M} UTC."
            )
        YouTubeVideoSnapshot.objects.filter(pk__in=[s.pk for s in snaps]).update(
            next_sync_at=blocked_until + timedelta(minutes=1)
        )
        return {str(s.pk): "quota_blocked" for s in snaps}

    generation = account.youtube_data_generation
    ids = [s.video_id for s in snaps]
    try:
        items = provider.get_videos_readback(access_token, ids)
    except QuotaExceededError as exc:
        quota.trip_from_exception("youtube", key, exc)
        if manual:
            raise ReadbackError("YouTube's daily quota is spent; try again after it resets.") from exc
        until = getattr(exc, "resets_at", None) or now + timedelta(hours=1)
        YouTubeVideoSnapshot.objects.filter(pk__in=[s.pk for s in snaps]).update(
            next_sync_at=until + timedelta(minutes=1)
        )
        return {str(s.pk): "quota_blocked" for s in snaps}
    except Exception as exc:
        return back_off(exc)

    with transaction.atomic():
        if not _generation_holds(account, generation):
            return {str(s.pk): "stale_grant" for s in snaps}
        live_ids = set(
            PlatformPost.objects.filter(pk__in=[s.platform_post_id for s in snaps]).values_list("pk", flat=True)
        )
        for snap in snaps:
            if snap.platform_post_id not in live_ids:
                outcomes[str(snap.pk)] = "missing_row"
                continue
            pp = snap.platform_post
            item = items.get(snap.video_id)
            if item is None:
                # Gone from YouTube (or not this channel's): drop the copy.
                snap.data, snap.captions = {}, []
                snap.captions_fetched_at = None
                snap.missing_since = snap.missing_since or now
                outcomes[str(snap.pk)] = "missing"
            else:
                snap.data = youtube_video_readback(item)
                snap.fetched_at = now
                snap.missing_since = None
                outcomes[str(snap.pk)] = "fetched"
            snap.error = ""
            snap.failure_count = 0
            snap.next_sync_at = next_sync_after(snap, pp, now)
            snap.save(
                update_fields=[
                    "data",
                    "captions",
                    "captions_fetched_at",
                    "fetched_at",
                    "missing_since",
                    "error",
                    "failure_count",
                    "next_sync_at",
                    "updated_at",
                ]
            )

    for snap in snaps:
        if captions is False or outcomes.get(str(snap.pk)) != "fetched":
            continue
        if not wants_captions(snap, snap.platform_post, now, manual=manual):
            continue
        try:
            tracks = youtube_caption_readback(provider.list_captions(access_token, snap.video_id))
        except QuotaExceededError as exc:
            quota.trip_from_exception("youtube", key, exc)
            YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(
                captions_error="YouTube's daily quota is spent; caption tracks are read again after it resets."
            )
            break
        except Exception as exc:
            logger.warning("captions.list failed for video %s: %s", snap.video_id, exc)
            YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(captions_error=friendly_publish_error(exc)[:1000])
            continue
        with transaction.atomic():
            if not _generation_holds(account, generation):
                break
            YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(
                captions=tracks, captions_fetched_at=now, captions_error=""
            )
        snap.captions, snap.captions_fetched_at, snap.captions_error = tracks, now, ""
    return outcomes


def refresh(pp, *, captions: bool = True) -> YouTubeVideoSnapshot:
    """Read this row's video back from YouTube now (the "Refresh from YouTube" action).

    ``videos.list`` (1 unit) and, unless read in the last two minutes or
    ``captions=False``, ``captions.list`` (50). Raises :class:`ReadbackError`.
    """
    from apps.social_accounts.models import SocialAccount

    if not youtube_video.is_youtube(pp):
        raise ReadbackError("This isn't a YouTube post.", precondition=True)
    snap = ensure_snapshot(pp)
    if snap is None:
        if youtube_video.is_deleted(pp):
            raise ReadbackError("This video was deleted from YouTube.", precondition=True)
        raise ReadbackError("This post has no video on YouTube yet.", precondition=True)
    if pp.social_account.connection_status != SocialAccount.ConnectionStatus.CONNECTED:
        raise ReadbackError("Reconnect this YouTube channel to read its videos.", precondition=True)
    snap.platform_post = pp
    _sync_account(pp.social_account, [snap], manual=True, now=timezone.now(), captions=None if captions else False)
    snap.refresh_from_db()
    pp.youtube_snapshot = snap
    return snap


def sweep(now=None, *, limit: int = SWEEP_BATCH) -> int:
    """Give new rows a snapshot, then read the due ones. Returns how many videos were read."""
    from apps.social_accounts.models import SocialAccount

    now = now or timezone.now()
    connected = SocialAccount.ConnectionStatus.CONNECTED
    for pp in (
        _rows_with_a_video()
        .filter(youtube_snapshot__isnull=True, social_account__connection_status=connected)
        .select_related("social_account")
        .order_by("-created_at")[:limit]
    ):
        try:
            ensure_snapshot(pp, now=now)
        except Exception:
            logger.exception("Could not create the YouTube snapshot row for PlatformPost %s", pp.pk)

    due = list(
        YouTubeVideoSnapshot.objects.filter(
            next_sync_at__lte=now,
            platform_post__social_account__connection_status=connected,
            platform_post__social_account__platform="youtube",
        )
        .select_related("platform_post__social_account", "platform_post__post")
        .order_by("next_sync_at")[:limit]
    )
    by_account: dict = defaultdict(list)
    for snap in due:
        pp = snap.platform_post
        vid = current_video_id(pp)
        if not vid:
            # Deleted through BrightBean, or the early upload was forgotten: stop.
            YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(
                data={}, captions=[], captions_fetched_at=None, next_sync_at=None
            )
            continue
        if vid != snap.video_id:
            snap = ensure_snapshot(pp, now=now)
            snap.platform_post = pp
        by_account[pp.social_account_id].append(snap)

    read = 0
    for snaps in by_account.values():
        account = snaps[0].platform_post.social_account
        try:
            outcomes = _sync_account(account, snaps, manual=False, now=now)
        except Exception:
            logger.exception("YouTube read-back sweep failed for account %s", account.pk)
            continue
        read += sum(1 for outcome in outcomes.values() if outcome in ("fetched", "missing"))
    return read


def request_soon(pp) -> None:
    """Have the sweep read this row's video on its next pass (after an upload or a change)."""
    try:
        snap = ensure_snapshot(pp)
        if snap is not None and (snap.next_sync_at is None or snap.next_sync_at > timezone.now()):
            YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(next_sync_at=timezone.now())
    except Exception:
        logger.warning("Could not queue a YouTube read-back for PlatformPost %s", pp.pk, exc_info=True)


# ---------------------------------------------------------------------------
# What to show
# ---------------------------------------------------------------------------


def _as_zone(tz) -> ZoneInfo | None:
    if tz is None or tz == "":
        return None
    if isinstance(tz, ZoneInfo):
        return tz
    try:
        return ZoneInfo(str(tz))
    except Exception:
        return None


def local_label(when: datetime, tz=None) -> str:
    """``3 Dec, 18:00 GMT`` in ``tz`` (the workspace's time zone by default)."""
    zone = _as_zone(tz) or ZoneInfo("UTC")
    local = when.astimezone(zone)
    return f"{local.day} {local:%b}, {local:%H:%M} {local.tzname() or ''}".strip()


def _duration_label(ms) -> str:
    try:
        seconds = int(ms) // 1000
    except (TypeError, ValueError):
        return ""
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min"


def video_state(pp, *, tz=None, snapshot=None, use_snapshot: bool = True) -> dict | None:
    """Badge, links and embed for a YouTube row with a video; None for anything else.

    With a snapshot the state is YouTube's (``live``); without one it comes
    from BrightBean's own record of the upload. ``tz`` names the zone for the
    publish time (the workspace's when omitted).
    """
    if not youtube_video.is_youtube(pp):
        return None
    deleted = youtube_video.is_deleted(pp)
    vid = "" if deleted else youtube_video.video_id(pp)
    if not vid and not deleted:
        return None
    if tz is None:
        try:
            tz = pp.post.workspace.effective_timezone
        except Exception:
            tz = None
    snap = snapshot if snapshot is not None else (snapshot_of(pp) if use_snapshot and vid else None)
    if snap is not None and snap.video_id != vid:
        snap = None
    data = (snap.data or {}) if snap is not None else {}
    status = data.get("status") or {}
    processing = data.get("processing") or {}
    extra = pp.platform_extra or {}
    early = youtube_publish_at.early_upload(pp)
    now = timezone.now()

    privacy = status.get("privacy_status") or ""
    publish_at = _parse_dt(status.get("publish_at")) if data else None
    if not data:
        # BrightBean's own record of what it asked YouTube for.
        if pp.status == PlatformPost.Status.PUBLISHED:
            privacy = extra.get("privacy_status") or "public"
        elif early is not None and early.unlisted_mode:
            privacy = early.privacy or "unlisted"
        elif early is not None:
            privacy, publish_at = "private", early.publish_at
    launch_at = _launch_at(pp)
    upload = status.get("upload_status") or ""
    proc_status = processing.get("status") or ""

    state, tone, detail = "", "stone", ""
    percent = processing.get("percent")
    time_left = _duration_label(processing.get("time_left_ms")) if processing.get("time_left_ms") else ""
    if deleted or (snap is not None and snap.missing_since and not data) or upload == "deleted":
        state, label, tone = "deleted", "Deleted", "stone"
        detail = "Deleted through BrightBean." if deleted else "YouTube no longer has this video."
    elif upload == "rejected":
        state, label, tone = "rejected", "Rejected", "red"
        reason = status.get("rejection_reason") or ""
        detail = f"YouTube rejected it: {REJECTION_REASONS.get(reason, reason)}." if reason else "YouTube rejected it."
    elif upload == "failed" or proc_status in ("failed", "terminated"):
        state, label, tone = "failed", "Failed", "red"
        reason = status.get("failure_reason") or processing.get("failure_reason") or ""
        text = UPLOAD_FAILURE_REASONS.get(reason) or PROCESSING_FAILURE_REASONS.get(reason) or reason
        detail = f"YouTube couldn't process it: {text}." if text else "YouTube couldn't process it."
    elif proc_status == "processing" or (upload == "uploaded" and proc_status != "succeeded"):
        state, tone = "processing", "blue"
        label = f"Processing {percent}%" if percent is not None else "Processing"
        detail = f"About {time_left} left." if time_left else ""
    elif privacy == "private" and publish_at and publish_at > now:
        state, tone = "scheduled", "amber"
        label = f"Uploaded · private · public at {local_label(publish_at, tz)}"
    elif privacy == "unlisted" and launch_at is not None and launch_at > now:
        state, tone = "unlisted_until_launch", "violet"
        label = f"Unlisted · public at {local_label(launch_at, tz)} (BrightBean will publish)"
        detail = (
            "Anyone with the link can watch it now. Whether YouTube notifies subscribers when it goes "
            "public hasn't been verified."
        )
    elif privacy == "unlisted" and launch_at is not None:
        state, tone = "unlisted_until_launch", "red"
        label = f"Still unlisted · launch was {local_label(launch_at, tz)}"
        detail = pp.publish_error or "BrightBean is making it public now."
    elif privacy == "private":
        state, label, tone = "private", "Private", "stone"
        if publish_at and publish_at <= now:
            detail = "Its publish time has passed; YouTube makes it public within minutes."
    elif privacy == "unlisted":
        state, label, tone = "unlisted", "Unlisted", "violet"
    else:
        state, label, tone = "public", "Public", "green"

    if state == "processing" and privacy == "private" and publish_at and publish_at > now:
        detail = (detail + " " if detail else "") + f"Private; public at {local_label(publish_at, tz)}."
    elif state == "processing" and privacy == "unlisted" and launch_at is not None:
        detail = (detail + " " if detail else "") + (
            f"Unlisted; BrightBean makes it public at {local_label(launch_at, tz)}."
        )

    shown_id = vid or str(youtube_video.remote_state(pp).get("deleted_video_id") or "")
    player = data.get("player") or {}
    snippet = data.get("snippet") or {}
    return {
        "video_id": shown_id,
        "watch_url": youtube_video.watch_url(vid),
        "short_url": f"https://youtu.be/{vid}" if vid else "",
        "studio_url": youtube_video.studio_url(vid),
        "embed_html": youtube_embed_html(vid, player.get("embed_html") or "") if vid else "",
        "state": state,
        "label": label,
        # Short form for a calendar chip, whose time already says when it goes public.
        "chip_label": {
            "scheduled": "Uploaded",
            "unlisted_until_launch": "Unlisted",
            "processing": f"{percent}%" if percent is not None else "Processing",
        }.get(state, label),
        "tone": tone,
        "detail": detail,
        "privacy_status": privacy,
        "upload_status": upload,
        "processing_status": proc_status,
        "processing_percent": percent,
        "time_left": time_left,
        # When it goes public: YouTube's publishAt, or BrightBean's launch time.
        "publish_at": publish_at or launch_at,
        "publish_at_label": local_label(publish_at or launch_at, tz) if (publish_at or launch_at) else "",
        "published_by": "brightbean" if launch_at is not None else ("youtube" if publish_at else ""),
        "deleted": state == "deleted",
        "is_public": state == "public",
        # The link and embed play for anyone who has them.
        "link_works": state in ("public", "unlisted", "unlisted_until_launch"),
        "live": bool(data),
        "synced_at": snap.fetched_at if snap is not None and data else None,
        "sync_error": snap.error if snap is not None else "",
        "thumbnail_url": snippet.get("thumbnail_url") or "",
        "statistics": data.get("statistics") or {},
    }


def panel_details(snap: YouTubeVideoSnapshot | None) -> dict:
    """The snapshot, shaped for the composer panel's "On YouTube now" section."""
    from providers.youtube import SUGGESTION_LABELS

    if snap is None or not snap.data:
        return {}
    data = snap.data
    content = data.get("content") or {}
    file = data.get("file") or {}
    suggestions = data.get("suggestions") or {}
    video = (file.get("video_streams") or [{}])[0] if file.get("video_streams") else {}
    audio = (file.get("audio_streams") or [{}])[0] if file.get("audio_streams") else {}

    def described(codes):
        return [{"code": c, "text": SUGGESTION_LABELS.get(c, c)} for c in codes or []]

    restriction = content.get("region_restriction") or {}
    topics = [
        {"url": url, "label": url.rstrip("/").rsplit("/", 1)[-1].replace("_", " ")}
        for url in data.get("topic_categories") or []
    ]
    return {
        "snippet": data.get("snippet") or {},
        "status": data.get("status") or {},
        "content": content,
        "duration_seconds": content.get("duration_seconds"),
        "statistics": data.get("statistics") or {},
        "processing": data.get("processing") or {},
        "file": file,
        "video_stream": video,
        "audio_stream": audio,
        "errors": described(suggestions.get("processing_errors")),
        "warnings": described(suggestions.get("processing_warnings")),
        "hints": described(suggestions.get("processing_hints")),
        "editor_suggestions": described(suggestions.get("editor_suggestions")),
        "tag_suggestions": [t.get("tag") for t in suggestions.get("tag_suggestions") or [] if t.get("tag")],
        "localizations": sorted((data.get("localizations") or {}).items()),
        "topics": topics,
        "region_allowed": restriction.get("allowed"),
        "region_blocked": restriction.get("blocked"),
        "content_rating": {k: v for k, v in (content.get("content_rating") or {}).items()},
        "age_restricted": bool(content.get("age_restricted")),
        "licensed_content": content.get("licensed_content"),
        "has_paid_product_placement": data.get("has_paid_product_placement"),
        "recording_date": data.get("recording_date") or "",
        "captions": snap.captions or [],
        "captions_fetched_at": snap.captions_fetched_at,
        "captions_error": snap.captions_error,
        "fetched_at": snap.fetched_at,
        "parts": data.get("parts") or [],
    }
