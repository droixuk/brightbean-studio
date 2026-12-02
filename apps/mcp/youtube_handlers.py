"""MCP tools for YouTube captions and playlists (DROIX).

The same service layer as the REST routes in ``apps/api/routers/youtube.py``
(``apps.publisher.youtube_followups``), behind the same allowlist and
permission checks. Imported for its ``register_tool`` side effects by
``apps.mcp.apps``.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from apps.mcp.handlers import (
    _MCP_UPLOAD_MAX_BYTES,
    _get_post_for_key,
    _parse_uuid,
    _require_perm,
    _resolve_allowed_account,
    _wrap_text,
)
from apps.mcp.protocol import INVALID_PARAMS, JsonRpcError
from apps.mcp.tools import Tool, register_tool
from apps.publisher import youtube_followups as followups

_UUID = {"type": "string", "format": "uuid"}
_ACCOUNT_PICK = {
    "type": "string",
    "format": "uuid",
    "description": "The YouTube social account, only needed when the post targets several YouTube channels.",
}


def _youtube_row(args: dict, context: dict[str, Any]):
    post = _get_post_for_key(context["api_key"], args.get("post_id"))
    account_id = args.get("social_account_id")
    if account_id is not None:
        account_id = _parse_uuid(account_id, "social_account_id")
    try:
        return followups.youtube_platform_post(post, account_id)
    except followups.FollowupError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc


def _captions_payload(pp) -> dict:
    video_id = followups.youtube_video_id(pp)
    return {
        "post_id": str(pp.post_id),
        "social_account_id": str(pp.social_account_id),
        "video_id": video_id or None,
        "captions": [followups.serialize_caption(t, video_exists=bool(video_id)) for t in followups.caption_tracks(pp)],
    }


def _playlists_payload(pp) -> dict:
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


def _list_youtube_captions(args: dict, context: dict[str, Any]) -> dict:
    return _wrap_text(_captions_payload(_youtube_row(args, context)))


def _upload_youtube_caption(args: dict, context: dict[str, Any]) -> dict:
    from django.core.files.uploadedfile import SimpleUploadedFile

    _require_perm(context, "create_posts")
    pp = _youtube_row(args, context)
    if ("content" in args) == ("content_base64" in args):
        raise JsonRpcError(INVALID_PARAMS, "Pass exactly one of content (the file's text) or content_base64.")
    if "content" in args:
        if not isinstance(args["content"], str):
            raise JsonRpcError(INVALID_PARAMS, "content must be a string")
        raw = args["content"].encode("utf-8")
    else:
        try:
            raw = base64.b64decode(args["content_base64"], validate=True)
        except (TypeError, ValueError, binascii.Error) as exc:
            raise JsonRpcError(INVALID_PARAMS, "content_base64 is not valid base64") from exc
    if len(raw) > _MCP_UPLOAD_MAX_BYTES:
        raise JsonRpcError(
            INVALID_PARAMS,
            "MCP caption uploads are limited to 1 MB. Use POST /api/v1/posts/{post_id}/youtube/captions for larger files.",
        )
    uploaded = SimpleUploadedFile(name=str(args.get("filename") or ""), content=raw, content_type="text/plain")
    try:
        track, outcome = followups.attach_caption(
            pp, uploaded_file=uploaded, language=args.get("language"), name=args.get("name") or ""
        )
    except followups.FollowupError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    body = followups.serialize_caption(track, video_exists=bool(followups.youtube_video_id(pp)))
    return _wrap_text({**body, "outcome": outcome})


def _delete_youtube_caption(args: dict, context: dict[str, Any]) -> dict:
    from apps.publisher.models import YouTubeCaptionTrack

    _require_perm(context, "create_posts")
    post = _get_post_for_key(context["api_key"], args.get("post_id"))
    caption_id = _parse_uuid(args.get("caption_id"), "caption_id")
    track = YouTubeCaptionTrack.objects.filter(id=caption_id, platform_post__post=post).first()
    if track is None:
        raise JsonRpcError(INVALID_PARAMS, "Caption track not found")
    try:
        outcome = followups.remove_caption(track)
    except followups.FollowupError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    return _wrap_text({"id": str(caption_id), "status": outcome})


register_tool(
    Tool(
        name="list_youtube_captions",
        description=(
            "List the caption tracks attached to a post's YouTube video, with each track's upload status "
            "(pending, uploading, uploaded, failed, deleting) and any error."
        ),
        input_schema={
            "type": "object",
            "properties": {"post_id": _UUID, "social_account_id": _ACCOUNT_PICK},
            "required": ["post_id"],
            "additionalProperties": False,
        },
        handler=_list_youtube_captions,
        read_only=True,
    )
)

register_tool(
    Tool(
        name="upload_youtube_caption",
        description=(
            "Attach a caption file (.srt or .vtt, UTF-8, up to 1 MB here) to a post's YouTube video. "
            "`language` is a YouTube language id: en, en-GB, de, fr, it, es (Spain), es-419, pt (Brazil), "
            "pt-PT, ro, ru, ja, zh-CN, zh-TW. Not es-ES / pt-BR / zh-Hans. One track per language and name: "
            "sending the same pair again replaces the file. Tracks upload once the video is on YouTube "
            "(published, or uploaded early with 'upload now'); 400 quota units each, 450 to replace. "
            "Requires create_posts."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "post_id": _UUID,
                "language": {"type": "string", "minLength": 1, "maxLength": 20},
                "name": {"type": "string", "maxLength": 150, "description": "Track name viewers see (optional)."},
                "filename": {"type": "string", "pattern": "\\.([sS][rR][tT]|[vV][tT][tT])$"},
                "content": {"type": "string", "description": "The file's text."},
                "content_base64": {"type": "string", "description": "The file's bytes, base64-encoded."},
                "social_account_id": _ACCOUNT_PICK,
            },
            "required": ["post_id", "language", "filename"],
            "additionalProperties": False,
        },
        handler=_upload_youtube_caption,
    )
)

register_tool(
    Tool(
        name="delete_youtube_caption",
        description=(
            "Remove a caption track from a post. A track already on YouTube is queued for deletion there "
            "(status 'deleting'); otherwise it is removed at once. Requires create_posts."
        ),
        input_schema={
            "type": "object",
            "properties": {"post_id": _UUID, "caption_id": _UUID},
            "required": ["post_id", "caption_id"],
            "additionalProperties": False,
        },
        handler=_delete_youtube_caption,
    )
)


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


def _list_youtube_playlists(args: dict, context: dict[str, Any]) -> dict:
    account = _resolve_allowed_account(context["api_key"], args.get("account_id"))
    if account.platform != "youtube":
        raise JsonRpcError(INVALID_PARAMS, "account_id is not a YouTube channel")
    try:
        result = followups.channel_playlists(account, refresh=bool(args.get("refresh")))
    except followups.FollowupUnavailableError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    return _wrap_text({"account_id": str(account.id), **result})


def _get_youtube_playlists(args: dict, context: dict[str, Any]) -> dict:
    pp = _youtube_row(args, context)
    followups.ensure_playlist_rows(pp)
    return _wrap_text(_playlists_payload(pp))


def _set_youtube_playlists(args: dict, context: dict[str, Any]) -> dict:
    _require_perm(context, "create_posts")
    pp = _youtube_row(args, context)
    try:
        followups.set_playlists(pp, args.get("playlist_ids"))
    except followups.FollowupError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    return _wrap_text(_playlists_payload(pp))


register_tool(
    Tool(
        name="list_youtube_playlists",
        description=(
            "List a YouTube channel's own playlists (id, title, privacy, item count). Cached for an hour; "
            "pass refresh=true to ask YouTube again (1 quota unit per 50 playlists)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "account_id": {**_UUID, "description": "A YouTube social account in this key's allowlist."},
                "refresh": {"type": "boolean"},
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
        handler=_list_youtube_playlists,
        read_only=True,
    )
)

register_tool(
    Tool(
        name="get_youtube_playlists",
        description="The playlists a post's YouTube video goes into, with each one's status (pending, added, failed).",
        input_schema={
            "type": "object",
            "properties": {"post_id": _UUID, "social_account_id": _ACCOUNT_PICK},
            "required": ["post_id"],
            "additionalProperties": False,
        },
        handler=_get_youtube_playlists,
        read_only=True,
    )
)

register_tool(
    Tool(
        name="set_youtube_playlists",
        description=(
            "Set the playlists a post's YouTube video goes into (replaces the selection; [] clears it). "
            "The video is added once it is on YouTube, 50 quota units per playlist; a failed playlist is "
            "retried when set again. Dropping a playlist the video is already in does not remove it on "
            "YouTube. Requires create_posts."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "post_id": _UUID,
                "playlist_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                "social_account_id": _ACCOUNT_PICK,
            },
            "required": ["post_id", "playlist_ids"],
            "additionalProperties": False,
        },
        handler=_set_youtube_playlists,
    )
)


# ---------------------------------------------------------------------------
# Read-back: the video as YouTube reports it, and its Analytics (DROIX)
# ---------------------------------------------------------------------------


def _get_youtube_video(args: dict, context: dict[str, Any]) -> dict:
    from apps.api.routers.youtube import _video_body

    return _wrap_text(_video_body(_youtube_row(args, context)))


def _refresh_youtube_video(args: dict, context: dict[str, Any]) -> dict:
    from apps.analytics import youtube_video_reports
    from apps.api.routers.youtube import _video_body
    from apps.publisher import youtube_readback

    _require_perm(context, "create_posts")
    if args.get("analytics"):
        _require_perm(context, "view_analytics")
    pp = _youtube_row(args, context)
    before = youtube_readback.snapshot_of(pp)
    captions_before = before.captions_fetched_at if before else None
    try:
        snap = youtube_readback.refresh(pp, captions=bool(args.get("captions", True)))
    except youtube_readback.ReadbackError as exc:
        raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    units = youtube_readback.VIDEOS_LIST_UNITS
    if snap.captions_fetched_at and snap.captions_fetched_at != captions_before:
        units += youtube_readback.CAPTIONS_LIST_UNITS
    if args.get("analytics"):
        try:
            youtube_video_reports.refresh_report(pp)
        except youtube_video_reports.ReportUnavailableError as exc:
            raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    return _wrap_text(_video_body(pp, units=units))


def _get_youtube_video_analytics(args: dict, context: dict[str, Any]) -> dict:
    from apps.analytics import youtube_video_reports
    from apps.api.routers.youtube import _analytics_body

    _require_perm(context, "view_analytics")
    pp = _youtube_row(args, context)
    if args.get("refresh"):
        try:
            youtube_video_reports.refresh_report(pp)
        except youtube_video_reports.ReportUnavailableError as exc:
            raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
    return _wrap_text(_analytics_body(pp))


register_tool(
    Tool(
        name="get_youtube_video",
        description=(
            "A post's YouTube video as BrightBean last read it from YouTube: URL, Studio link, embed code, live "
            "state (processing %, private until publishAt, public, unlisted, failed/rejected and why, deleted), "
            "and the stored videos.list snapshot (status, processing, file details, suggestions, statistics, "
            "content rating, region restriction, licensed content, localizations, topics, player) plus "
            "captions.list (automatic tracks included). No YouTube call."
        ),
        input_schema={
            "type": "object",
            "properties": {"post_id": _UUID, "social_account_id": _ACCOUNT_PICK},
            "required": ["post_id"],
            "additionalProperties": False,
        },
        handler=_get_youtube_video,
        read_only=True,
    )
)

register_tool(
    Tool(
        name="refresh_youtube_video",
        description=(
            "Read a post's YouTube video back from YouTube now: videos.list with every part (1 quota unit) and "
            "captions.list (50 units; captions=false skips it). analytics=true also fetches its per-video "
            "YouTube Analytics (needs view_analytics). Requires create_posts. Returns what get_youtube_video does."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "post_id": _UUID,
                "social_account_id": _ACCOUNT_PICK,
                "captions": {"type": "boolean", "default": True},
                "analytics": {"type": "boolean", "default": False},
            },
            "required": ["post_id"],
            "additionalProperties": False,
        },
        handler=_refresh_youtube_video,
    )
)

register_tool(
    Tool(
        name="get_youtube_video_analytics",
        description=(
            "Per-video YouTube Analytics for a published post: lifetime totals (views, watch time, average view "
            "duration and percentage, likes, dislikes, comments, shares, subscribers gained/lost), daily views, the "
            "audience retention curve, traffic sources and their detail (search terms, suggesting videos, external "
            "sites), playback locations, devices, operating systems, top countries, age/gender and card metrics; "
            "plus reach: thumbnail impressions and impressions click-through rate (ratio 0-1), total and daily, by "
            "traffic source and device, from YouTube's bulk Reporting API (daily files a day or two behind, read "
            "every 6 hours; reach.state says when YouTube's first report is still pending). refresh=true fetches "
            "the Analytics part now. Requires view_analytics."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "post_id": _UUID,
                "social_account_id": _ACCOUNT_PICK,
                "refresh": {"type": "boolean", "default": False},
            },
            "required": ["post_id"],
            "additionalProperties": False,
        },
        handler=_get_youtube_video_analytics,
        read_only=True,
    )
)
