"""Composer panel for YouTube captions and playlists (DROIX).

HTMX endpoints behind ``templates/composer/partials/youtube_captions_playlists.html``,
which the composer's YouTube settings include. They save on their own (not
with the composer form): a caption file goes to YouTube as soon as the video
exists, whatever state the rest of the post is in.
"""

from __future__ import annotations

import logging

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from apps.composer.models import PlatformPost, Post
from apps.members.decorators import can_edit_post, require_permission, require_post_edit

from . import youtube_followups as followups
from .models import YouTubeCaptionTrack, YouTubePlaylistItem
from .youtube_languages import YOUTUBE_LANGUAGES

logger = logging.getLogger(__name__)

PANEL_TEMPLATE = "composer/partials/youtube_captions_playlists_panel.html"

_LANGUAGE_CHOICES = sorted(YOUTUBE_LANGUAGES.items(), key=lambda kv: kv[1])


def _post(workspace_id, post_id) -> Post:
    return get_object_or_404(Post, id=post_id, workspace_id=workspace_id)


def _row(post, account_id) -> PlatformPost | None:
    return (
        PlatformPost.objects.select_related("social_account", "post")
        .filter(post=post, social_account_id=account_id, social_account__platform="youtube")
        .first()
    )


def _caption_label(track: dict) -> tuple[str, str]:
    status = track["status"]
    if status == YouTubeCaptionTrack.Status.PENDING:
        if track["waiting_for_video"]:
            return "Waits for the upload", "stone"
        return ("Retrying", "amber") if track["error"] else ("Queued", "blue")
    return {
        YouTubeCaptionTrack.Status.UPLOADING: ("Uploading", "blue"),
        YouTubeCaptionTrack.Status.UPLOADED: ("On YouTube", "green"),
        YouTubeCaptionTrack.Status.FAILED: ("Failed", "red"),
        YouTubeCaptionTrack.Status.DELETING: ("Removing from YouTube", "amber"),
    }.get(status, (status, "stone"))


def _playlist_label(item: dict) -> tuple[str, str]:
    status = item["status"]
    if status == YouTubePlaylistItem.Status.PENDING:
        if item["waiting_for_video"]:
            return "Waits for the upload", "stone"
        return ("Retrying", "amber") if item["error"] else ("Queued", "blue")
    return {
        YouTubePlaylistItem.Status.ADDING: ("Adding", "blue"),
        YouTubePlaylistItem.Status.ADDED: ("Added", "green"),
        YouTubePlaylistItem.Status.FAILED: ("Failed", "red"),
    }.get(status, (status, "stone"))


def _render(request, workspace_id, post, account_id, *, message="", error="", refresh_playlists=False):
    pp = _row(post, account_id)
    if pp is None:
        return render(
            request,
            PANEL_TEMPLATE,
            {"pp": None, "notice": "Save the post with this YouTube channel selected to add captions and playlists."},
        )
    video_id = followups.youtube_video_id(pp)
    followups.ensure_playlist_rows(pp)

    captions = []
    for track in followups.caption_tracks(pp):
        data = followups.serialize_caption(track, video_exists=bool(video_id))
        data["label"], data["color"] = _caption_label(data)
        captions.append(data)

    selected = []
    for item in followups.playlist_items(pp):
        data = followups.serialize_playlist_item(item, video_exists=bool(video_id))
        data["label"], data["color"] = _playlist_label(data)
        selected.append(data)
    selected_by_id = {item["playlist_id"]: item for item in selected}

    channel, playlists_error, fetched_at = [], "", None
    try:
        result = followups.channel_playlists(pp.social_account, refresh=refresh_playlists)
        channel, fetched_at = result["playlists"], result.get("fetched_at")
    except followups.FollowupUnavailableError as exc:
        playlists_error = str(exc)
    playlist_rows = [{**p, "selected": selected_by_id.get(p["id"])} for p in channel]
    known = {p["id"] for p in channel}
    # Chosen playlists the channel no longer lists (deleted, or not loaded): still shown, still removable.
    playlist_rows += [
        {"id": pid, "title": item["title"] or pid, "privacy_status": "", "item_count": None, "selected": item}
        for pid, item in selected_by_id.items()
        if pid not in known
    ]

    return render(
        request,
        PANEL_TEMPLATE,
        {
            "pp": pp,
            "workspace_id": workspace_id,
            "post": post,
            "video_id": video_id,
            "can_edit": can_edit_post(request, post),
            "captions": captions,
            "languages": _LANGUAGE_CHOICES,
            "playlist_rows": playlist_rows,
            "playlists_error": playlists_error,
            "playlists_fetched_at": fetched_at,
            "message": message,
            "error": error,
        },
    )


@login_required
@require_GET
def panel(request, workspace_id, post_id, account_id):
    post = _post(workspace_id, post_id)
    return _render(
        request, workspace_id, post, account_id, refresh_playlists=request.GET.get("refresh_playlists") == "1"
    )


@login_required
@require_permission("create_posts")
@require_POST
def caption_upload(request, workspace_id, post_id, account_id):
    post = _post(workspace_id, post_id)
    require_post_edit(request, post)
    pp = _row(post, account_id)
    if pp is None:
        raise Http404
    try:
        track, outcome = followups.attach_caption(
            pp,
            uploaded_file=request.FILES.get("caption_file"),
            language=request.POST.get("caption_language", ""),
            name=request.POST.get("caption_name", ""),
        )
    except followups.FollowupError as exc:
        return _render(request, workspace_id, post, account_id, error=str(exc))
    message = {
        "created": "Caption track added.",
        "replaced": "Caption file replaced.",
        "unchanged": "That file is already attached; nothing changed.",
    }[outcome]
    return _render(request, workspace_id, post, account_id, message=message)


@login_required
@require_permission("create_posts")
@require_POST
def caption_delete(request, workspace_id, post_id, account_id, track_id):
    post = _post(workspace_id, post_id)
    require_post_edit(request, post)
    track = get_object_or_404(
        YouTubeCaptionTrack, id=track_id, platform_post__post=post, platform_post__social_account_id=account_id
    )
    try:
        outcome = followups.remove_caption(track)
    except followups.FollowupError as exc:
        return _render(request, workspace_id, post, account_id, error=str(exc))
    message = "Caption track removed." if outcome == "deleted" else "Caption track will be removed from YouTube."
    return _render(request, workspace_id, post, account_id, message=message)


@login_required
@require_permission("create_posts")
@require_POST
def playlists_set(request, workspace_id, post_id, account_id):
    post = _post(workspace_id, post_id)
    require_post_edit(request, post)
    pp = _row(post, account_id)
    if pp is None:
        raise Http404
    try:
        followups.set_playlists(pp, request.POST.getlist("playlist_ids"))
    except followups.FollowupError as exc:
        return _render(request, workspace_id, post, account_id, error=str(exc))
    return _render(request, workspace_id, post, account_id, message="Playlists saved.")
