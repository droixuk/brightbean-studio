"""Composer panel for YouTube captions and playlists (DROIX); mounted under ``workspace/<id>/youtube/``."""

from django.urls import path

from . import youtube_views

app_name = "youtube_followups"

urlpatterns = [
    path("posts/<uuid:post_id>/accounts/<uuid:account_id>/", youtube_views.panel, name="panel"),
    path(
        "posts/<uuid:post_id>/accounts/<uuid:account_id>/captions/",
        youtube_views.caption_upload,
        name="caption_upload",
    ),
    path(
        "posts/<uuid:post_id>/accounts/<uuid:account_id>/captions/<uuid:track_id>/delete/",
        youtube_views.caption_delete,
        name="caption_delete",
    ),
    path(
        "posts/<uuid:post_id>/accounts/<uuid:account_id>/playlists/",
        youtube_views.playlists_set,
        name="playlists_set",
    ),
]
