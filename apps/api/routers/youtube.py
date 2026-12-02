"""YouTube captions and playlists (DROIX).

* ``POST   /posts/{post_id}/youtube/captions``               — upload or replace a track (multipart)
* ``GET    /posts/{post_id}/youtube/captions``               — the post's tracks and their status
* ``DELETE /posts/{post_id}/youtube/captions/{caption_id}``  — remove a track (from YouTube too)
* ``GET    /posts/{post_id}/youtube/playlists``              — the playlists the video goes into, with status
* ``PUT    /posts/{post_id}/youtube/playlists``              — set them
* ``GET    /accounts/{account_id}/youtube/playlists``        — the channel's playlists (cached 1 h; ``?refresh=true``)
* ``GET    /posts/{post_id}/youtube/video``                  — the video as last read back from YouTube
* ``POST   /posts/{post_id}/youtube/refresh``                — read it back now (and its Analytics, on request)
* ``GET    /posts/{post_id}/youtube/analytics``              — per-video YouTube Analytics (``?refresh=true``)

Tracks and playlists are sent to YouTube by a background task once the video
exists (a normal publish, or an "upload now" early upload), and straight away
when added after that. See ``apps.publisher.youtube_followups``.

Mounted at the API root by one ``add_router`` line in ``apps/api/api.py``, so
the paths here are full paths.
"""

from __future__ import annotations

import uuid

from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Field, File, Form, Router, Schema, Status
from ninja.errors import HttpError
from ninja.files import UploadedFile

from apps.api.limits import enforce_http_rate_limits
from apps.api.middleware import log_audit_entry
from apps.api.routers.posts import _get_workspace_post, _require_perm, _resolve_account
from apps.publisher import youtube_followups as followups
from apps.publisher.models import YouTubeCaptionTrack

router = Router(tags=["youtube"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CaptionTrackOut(Schema):
    id: str
    language: str
    language_name: str
    name: str
    filename: str
    file_size: int
    status: str
    waiting_for_video: bool
    youtube_caption_id: str | None = None
    error: str | None = None
    attempts: int
    next_attempt_at: str | None = None
    uploaded_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class CaptionUploadOut(CaptionTrackOut):
    # "created", "replaced" or "unchanged" (identical bytes: nothing re-sent).
    outcome: str


class CaptionListOut(Schema):
    post_id: str
    social_account_id: str
    video_id: str | None = None
    captions: list[CaptionTrackOut]


class PlaylistItemOut(Schema):
    id: str
    playlist_id: str
    title: str
    status: str
    waiting_for_video: bool
    youtube_playlist_item_id: str | None = None
    error: str | None = None
    attempts: int
    next_attempt_at: str | None = None
    added_at: str | None = None


class PostPlaylistsOut(Schema):
    post_id: str
    social_account_id: str
    video_id: str | None = None
    playlists: list[PlaylistItemOut]


class SetPlaylistsIn(Schema):
    playlist_ids: list[str]
    social_account_id: uuid.UUID | None = None


class ChannelPlaylistOut(Schema):
    id: str
    title: str
    privacy_status: str = ""
    item_count: int | None = None


class ChannelPlaylistsOut(Schema):
    account_id: str
    playlists: list[ChannelPlaylistOut]
    fetched_at: str | None = None
    cached: bool


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _youtube_row(request: HttpRequest, post_id: uuid.UUID, social_account_id=None):
    post = _get_workspace_post(request, post_id)
    try:
        return followups.youtube_platform_post(post, social_account_id)
    except followups.FollowupError as exc:
        raise HttpError(422, str(exc)) from exc


def _captions_body(pp) -> dict:
    video_id = followups.youtube_video_id(pp)
    return {
        "post_id": str(pp.post_id),
        "social_account_id": str(pp.social_account_id),
        "video_id": video_id or None,
        "captions": [followups.serialize_caption(t, video_exists=bool(video_id)) for t in followups.caption_tracks(pp)],
    }


def _playlists_body(pp) -> dict:
    video_id = followups.youtube_video_id(pp)
    return {
        "post_id": str(pp.post_id),
        "social_account_id": str(pp.social_account_id),
        "video_id": video_id or None,
        "playlists": [
            followups.serialize_playlist_item(i, video_exists=bool(video_id)) for i in followups.playlist_items(pp)
        ],
    }


# ---------------------------------------------------------------------------
# Captions
# ---------------------------------------------------------------------------


@router.post(
    "/posts/{post_id}/youtube/captions",
    response={201: CaptionUploadOut, 200: CaptionUploadOut},
    summary="Upload or replace a YouTube caption track (multipart/form-data)",
)
def upload_caption(
    request,
    post_id: uuid.UUID,
    file: UploadedFile = File(...),  # noqa: B008 — Ninja's way of declaring a multipart field
    language: str = Form(...),  # noqa: B008
    name: str = Form(""),  # noqa: B008
    social_account_id: uuid.UUID | None = Form(None),  # noqa: B008
):
    """Attach a .srt or .vtt file to the post's YouTube video.

    ``language`` is a YouTube language id (``en``, ``de``, ``es``, ``pt``,
    ``zh-CN``; not ``es-ES`` / ``pt-BR``). One track per (language, name):
    posting the same pair again replaces the file, which YouTube receives as a
    ``captions.update`` once the track is up. Returns 201 for a new track, 200
    for a replacement or an identical re-upload (``outcome`` says which).
    """
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    pp = _youtube_row(request, post_id, social_account_id)
    try:
        track, outcome = followups.attach_caption(pp, uploaded_file=file, language=language, name=name)
    except followups.FollowupBusyError as exc:
        raise HttpError(409, str(exc)) from exc
    except followups.FollowupError as exc:
        raise HttpError(422, str(exc)) from exc
    status_code = 201 if outcome == "created" else 200
    log_audit_entry(request, action=f"youtube.caption.{outcome}", target_id=track.id, status_code=status_code)
    body = followups.serialize_caption(track, video_exists=bool(followups.youtube_video_id(pp)))
    return Status(status_code, {**body, "outcome": outcome})


@router.get(
    "/posts/{post_id}/youtube/captions",
    response=CaptionListOut,
    summary="List a post's YouTube caption tracks and their upload status",
)
def list_captions(request, post_id: uuid.UUID, social_account_id: uuid.UUID | None = None):
    enforce_http_rate_limits(request, is_write=False)
    pp = _youtube_row(request, post_id, social_account_id)
    log_audit_entry(request, action="youtube.caption.list", target_id=post_id, status_code=200)
    return _captions_body(pp)


@router.delete(
    "/posts/{post_id}/youtube/captions/{caption_id}",
    response={204: None, 202: CaptionTrackOut},
    summary="Remove a YouTube caption track",
)
def delete_caption(request, post_id: uuid.UUID, caption_id: uuid.UUID):
    """204 when the track never reached YouTube (removed at once); 202 when it
    is queued for ``captions.delete`` (the body shows it as ``deleting``)."""
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    post = _get_workspace_post(request, post_id)
    track = get_object_or_404(
        YouTubeCaptionTrack.objects.select_related("platform_post__social_account"),
        id=caption_id,
        platform_post__post=post,
    )
    try:
        outcome = followups.remove_caption(track)
    except followups.FollowupBusyError as exc:
        raise HttpError(409, str(exc)) from exc
    if outcome == "deleted":
        log_audit_entry(request, action="youtube.caption.delete", target_id=caption_id, status_code=204)
        return Status(204, None)
    track.refresh_from_db()
    log_audit_entry(request, action="youtube.caption.delete", target_id=caption_id, status_code=202)
    return Status(202, followups.serialize_caption(track, video_exists=True))


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


@router.get(
    "/posts/{post_id}/youtube/playlists",
    response=PostPlaylistsOut,
    summary="The playlists a post's YouTube video goes into, with status",
)
def get_post_playlists(request, post_id: uuid.UUID, social_account_id: uuid.UUID | None = None):
    enforce_http_rate_limits(request, is_write=False)
    pp = _youtube_row(request, post_id, social_account_id)
    followups.ensure_playlist_rows(pp)
    log_audit_entry(request, action="youtube.playlists.read", target_id=post_id, status_code=200)
    return _playlists_body(pp)


@router.put(
    "/posts/{post_id}/youtube/playlists",
    response=PostPlaylistsOut,
    summary="Set the playlists a post's YouTube video goes into",
)
def set_post_playlists(request, post_id: uuid.UUID, payload: SetPlaylistsIn):
    """Replace the selection with ``playlist_ids`` (an empty list clears it).

    A failed playlist is retried when sent again. Dropping a playlist the video
    was already added to does not take it out on YouTube.
    """
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    pp = _youtube_row(request, post_id, payload.social_account_id)
    try:
        followups.set_playlists(pp, payload.playlist_ids)
    except followups.FollowupError as exc:
        raise HttpError(422, str(exc)) from exc
    log_audit_entry(request, action="youtube.playlists.set", target_id=post_id, status_code=200)
    return _playlists_body(pp)


@router.get(
    "/accounts/{account_id}/youtube/playlists",
    response=ChannelPlaylistsOut,
    summary="List a YouTube channel's playlists (cached for an hour)",
)
def list_channel_playlists(request, account_id: uuid.UUID, refresh: bool = False):
    """``playlists.list?mine=true`` (1 quota unit per 50), cached for an hour; ``refresh=true`` re-reads it."""
    enforce_http_rate_limits(request, is_write=False)
    account = _resolve_account(request, account_id)
    if account.platform != "youtube":
        raise HttpError(422, "This account is not a YouTube channel.")
    try:
        result = followups.channel_playlists(account, refresh=refresh)
    except followups.FollowupUnavailableError as exc:
        raise HttpError(503, str(exc)) from exc
    log_audit_entry(request, action="youtube.channel_playlists.list", target_id=account_id, status_code=200)
    return {"account_id": str(account.id), **result}


# ---------------------------------------------------------------------------
# Read-back: the video as YouTube reports it (DROIX)
# ---------------------------------------------------------------------------


class YouTubeVideoOut(Schema):
    post_id: str
    platform_post_id: str
    social_account_id: str
    video_id: str = ""
    video_url: str = ""
    short_url: str = ""
    studio_url: str = ""
    embed_html: str = ""
    status: dict | None = Field(None, description="The live state (same as the post's youtube.status).")
    fetched_at: str | None = Field(None, description="Last successful videos.list.")
    next_sync_at: str | None = Field(None, description="When BrightBean reads it again by itself.")
    error: str = ""
    missing: bool = Field(False, description="YouTube no longer returns the video.")
    data: dict = Field(
        default_factory=dict,
        description=(
            "videos.list with snippet, status, contentDetails, statistics, processingDetails, fileDetails, "
            "suggestions, localizations, topicDetails, recordingDetails, player and paidProductPlacementDetails, "
            "normalized (snake_case; a part YouTube left out has no key)."
        ),
    )
    captions: list[dict] = Field(default_factory=list, description="captions.list, automatic (ASR) tracks included.")
    captions_fetched_at: str | None = None
    captions_error: str = ""
    quota_units_spent: int = Field(0, description="Data API units this request spent (refresh only).")


class RefreshVideoIn(Schema):
    social_account_id: uuid.UUID | None = None
    captions: bool = Field(True, description="Also captions.list (50 units; skipped if read in the last 2 minutes).")
    analytics: bool = Field(False, description="Also the per-video Analytics reports (needs view_analytics).")


class YouTubeReachDayOut(Schema):
    date: str
    impressions: int | None = Field(None, description="Null: no report covers the day yet.")
    impressions_ctr: float | None = Field(None, description="Ratio, 0–1. Null on a day without impressions.")


class YouTubeReachRowOut(Schema):
    key: str = Field(description="YouTube's code: a traffic source type (e.g. 7) or a device type (e.g. 104).")
    label: str
    impressions: int
    impressions_ctr: float | None = Field(None, description="Ratio, 0–1.")
    share: float = Field(description="Percent of the video's impressions.")


class YouTubeReachOut(Schema):
    state: str = Field(
        "",
        description=(
            "ready (numbers below); no_data (the channel's reports don't mention this video yet); waiting "
            "(YouTube hasn't delivered its first report, ~48 h after the reporting job was created); "
            "not_set_up (no reporting job yet); unavailable (analytics off, or the job couldn't be set up)."
        ),
    )
    message: str = ""
    error: str = Field("", description="The last Reporting API error for this channel, if any.")
    impressions: int | None = Field(None, description="Thumbnail impressions over first_date..last_date.")
    impressions_ctr: float | None = Field(
        None, description="Impressions click-through rate over the same days, impression-weighted. Ratio, 0–1."
    )
    first_date: str | None = None
    last_date: str | None = None
    data_through: str | None = Field(None, description="The newest day (UTC-8) YouTube has reported for the channel.")
    waiting_since: str | None = Field(None, description="When the reporting job was created (state waiting).")
    expected_by: str | None = Field(None, description="When the first report is due, ~48 h later (state waiting).")
    daily: list[YouTubeReachDayOut] = Field(default_factory=list)
    traffic_sources: list[YouTubeReachRowOut] = Field(default_factory=list)
    devices: list[YouTubeReachRowOut] = Field(default_factory=list)
    latency_note: str = ""


class YouTubeAnalyticsOut(Schema):
    post_id: str
    platform_post_id: str
    video_id: str = ""
    captured_at: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    next_sync_at: str | None = None
    error: str = ""
    data: dict = Field(
        default_factory=dict,
        description=(
            "totals, engagement (cards), daily, retention (elapsedVideoTimeRatio → audienceWatchRatio, "
            "relativeRetentionPerformance, startedWatching, stoppedWatching), traffic_sources, traffic_details, "
            "playback_locations, devices, operating_systems, countries, demographics; errors per refused kind."
        ),
    )
    reach: YouTubeReachOut = Field(
        default_factory=YouTubeReachOut,
        description=(
            "Impressions and impressions CTR from YouTube's bulk Reporting API (daily files, a day or two "
            "behind; read every 6 hours, not by refresh=true)."
        ),
    )


def _iso(value) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def _video_body(pp, *, units: int = 0) -> dict:
    from apps.api.schemas import YouTubeVideoInfo
    from apps.publisher.youtube_readback import snapshot_of

    info = YouTubeVideoInfo.from_platform_post(pp)
    snap = snapshot_of(pp)
    return {
        "post_id": str(pp.post_id),
        "platform_post_id": str(pp.id),
        "social_account_id": str(pp.social_account_id),
        "video_id": info.video_id,
        "video_url": info.video_url,
        "short_url": info.short_url,
        "studio_url": info.studio_url,
        "embed_html": info.embed_html,
        "status": info.status.model_dump() if info.status else None,
        "fetched_at": _iso(snap.fetched_at) if snap else None,
        "next_sync_at": _iso(snap.next_sync_at) if snap else None,
        "error": snap.error if snap else "",
        "missing": bool(snap and snap.missing_since),
        "data": (snap.data or {}) if snap else {},
        "captions": (snap.captions or []) if snap else [],
        "captions_fetched_at": _iso(snap.captions_fetched_at) if snap else None,
        "captions_error": snap.captions_error if snap else "",
        "quota_units_spent": units,
    }


def _analytics_body(pp) -> dict:
    from apps.analytics.youtube_reach import reach_api
    from apps.analytics.youtube_video_reports import report_of

    report = report_of(pp)
    return {
        "post_id": str(pp.post_id),
        "platform_post_id": str(pp.id),
        "video_id": (report.video_id if report else pp.platform_post_id) or "",
        "captured_at": _iso(report.captured_at) if report else None,
        "start_date": report.start_date.isoformat() if report and report.start_date else None,
        "end_date": report.end_date.isoformat() if report and report.end_date else None,
        "next_sync_at": _iso(report.next_sync_at) if report else None,
        "error": report.error if report else "",
        "data": (report.data or {}) if report else {},
        "reach": reach_api(pp),
    }


@router.get(
    "/posts/{post_id}/youtube/video",
    response=YouTubeVideoOut,
    summary="The post's YouTube video as last read back from YouTube",
)
def get_video(request, post_id: uuid.UUID, social_account_id: uuid.UUID | None = None):
    """No YouTube call: what the last read-back stored (BrightBean re-reads on its own cadence)."""
    enforce_http_rate_limits(request, is_write=False)
    pp = _youtube_row(request, post_id, social_account_id)
    log_audit_entry(request, action="youtube.video.read", target_id=post_id, status_code=200)
    return _video_body(pp)


@router.post(
    "/posts/{post_id}/youtube/refresh",
    response=YouTubeVideoOut,
    summary="Read the post's YouTube video back from YouTube now",
)
def refresh_video(request, post_id: uuid.UUID, payload: RefreshVideoIn | None = None):
    """``videos.list`` with every part (1 unit) and ``captions.list`` (50 units, unless
    ``captions`` is false or it was read in the last 2 minutes). ``analytics`` also
    fetches the per-video Analytics reports (Analytics quota). The body is optional:
    none means the defaults. 409 when there is no video yet, 502 when YouTube refuses."""
    from apps.analytics import youtube_video_reports
    from apps.publisher import youtube_readback

    payload = payload or RefreshVideoIn()
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    if payload.analytics:
        _require_perm(request, "view_analytics")
    pp = _youtube_row(request, post_id, payload.social_account_id)
    before = youtube_readback.snapshot_of(pp)
    captions_before = before.captions_fetched_at if before else None
    try:
        snap = youtube_readback.refresh(pp, captions=payload.captions)
    except youtube_readback.ReadbackError as exc:
        raise HttpError(409 if exc.precondition else 502, str(exc)) from exc
    units = youtube_readback.VIDEOS_LIST_UNITS
    if snap.captions_fetched_at and snap.captions_fetched_at != captions_before:
        units += youtube_readback.CAPTIONS_LIST_UNITS
    if payload.analytics:
        try:
            youtube_video_reports.refresh_report(pp)
        except youtube_video_reports.ReportUnavailableError as exc:
            raise HttpError(502, str(exc)) from exc
    log_audit_entry(request, action="youtube.video.refresh", target_id=post_id, status_code=200)
    return _video_body(pp, units=units)


@router.get(
    "/posts/{post_id}/youtube/analytics",
    response=YouTubeAnalyticsOut,
    summary="Per-video YouTube Analytics: impressions and CTR, retention, traffic sources, devices, countries",
)
def get_video_analytics(request, post_id: uuid.UUID, social_account_id: uuid.UUID | None = None, refresh: bool = False):
    """What the last fetch stored; ``refresh=true`` fetches it now (about a dozen
    Analytics API queries). YouTube Analytics runs a day or two behind. ``reach``
    (impressions and impressions CTR) comes from the Reporting API's daily files,
    read every 6 hours; ``refresh`` doesn't fetch it."""
    from apps.analytics import youtube_video_reports

    enforce_http_rate_limits(request, is_write=refresh)
    _require_perm(request, "view_analytics")
    pp = _youtube_row(request, post_id, social_account_id)
    if refresh:
        try:
            youtube_video_reports.refresh_report(pp)
        except youtube_video_reports.ReportUnavailableError as exc:
            raise HttpError(409, str(exc)) from exc
    log_audit_entry(request, action="youtube.analytics.read", target_id=post_id, status_code=200)
    return _analytics_body(pp)
