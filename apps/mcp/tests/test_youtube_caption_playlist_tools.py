"""MCP tools for YouTube captions and playlists (DROIX). Provider and task enqueue are mocked."""

from __future__ import annotations

import base64
import json
import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone

from apps.api_keys import services
from apps.composer.models import PlatformPost, Post
from apps.mcp.protocol import INVALID_PARAMS
from apps.members.models import PERMISSION_KEYS, OrgMembership, WorkspaceMembership
from apps.publisher.models import YouTubeCaptionTrack, YouTubePlaylistItem

SRT = "1\n00:00:01,000 --> 00:00:02,000\nBonjour\n"
TOOLS = {
    "list_youtube_captions",
    "upload_youtube_caption",
    "delete_youtube_caption",
    "list_youtube_playlists",
    "get_youtube_playlists",
    "set_youtube_playlists",
}


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


def _call(client, name, arguments):
    r = client.post(
        "/api/v1/mcp/",
        data=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        ),
        content_type="application/json",
    )
    assert r.status_code == 200
    body = r.json()
    if "error" in body:
        return None, body["error"]
    return json.loads(body["result"]["content"][0]["text"]), None


@pytest.fixture(autouse=True)
def _media_and_mocks():
    cache.clear()
    media = tempfile.mkdtemp()
    provider = MagicMock()
    provider.list_playlists.return_value = [{"id": "PLreviews", "title": "Reviews", "privacy_status": "public"}]
    with (
        override_settings(MEDIA_ROOT=media),
        patch("apps.publisher.youtube_followups.enqueue"),
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")),
    ):
        yield provider
    shutil.rmtree(media, ignore_errors=True)


@pytest.fixture
def setup(db):
    from apps.accounts.models import User
    from apps.organizations.models import Organization
    from apps.social_accounts.models import SocialAccount
    from apps.workspaces.models import Workspace

    user = User.objects.create_user(email="mcp@example.com", password="pw", name="M", tos_accepted_at=timezone.now())
    org = Organization.objects.create(name="Org")
    ws = Workspace.objects.create(name="WS", organization=org)
    OrgMembership.objects.create(user=user, organization=org, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)
    youtube = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="UC1", account_name="DROIX", connection_status="connected"
    )
    post = Post.objects.create(workspace=ws, author=user, title="Review", caption="c")
    PlatformPost.objects.create(
        post=post, social_account=youtube, status=PlatformPost.Status.PUBLISHED, platform_post_id="vid123"
    )

    def client(permissions=None):
        key = services.issue_api_key(
            workspace=ws,
            social_accounts=[youtube],
            issued_by=user,
            name="mcp",
            permissions=list(permissions or PERMISSION_KEYS),
        )
        return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")

    return {"post": post, "youtube": youtube, "client": client}


@pytest.mark.django_db
class TestYouTubeTools:
    def test_tools_are_listed(self, setup):
        r = setup["client"]().post(
            "/api/v1/mcp/",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            content_type="application/json",
        )
        assert {t["name"] for t in r.json()["result"]["tools"]} >= TOOLS

    def test_upload_list_delete_captions(self, setup):
        c = setup["client"]()
        post_id = str(setup["post"].id)

        result, error = _call(
            c, "upload_youtube_caption", {"post_id": post_id, "language": "fr", "filename": "fr.srt", "content": SRT}
        )
        assert error is None, error
        assert result["outcome"] == "created"
        assert result["language"] == "fr"

        encoded = base64.b64encode(b"WEBVTT\n\n00:01.000 --> 00:02.000\nHi\n").decode()
        result, error = _call(
            c,
            "upload_youtube_caption",
            {"post_id": post_id, "language": "en-GB", "name": "UK", "filename": "en.vtt", "content_base64": encoded},
        )
        assert error is None, error

        listed, _ = _call(c, "list_youtube_captions", {"post_id": post_id})
        assert [(t["language"], t["name"]) for t in listed["captions"]] == [("en-GB", "UK"), ("fr", "")]
        assert listed["video_id"] == "vid123"

        deleted, error = _call(c, "delete_youtube_caption", {"post_id": post_id, "caption_id": result["id"]})
        assert error is None
        assert deleted["status"] == "deleted"
        assert YouTubeCaptionTrack.objects.count() == 1

    def test_upload_errors_are_invalid_params(self, setup):
        c = setup["client"]()
        post_id = str(setup["post"].id)

        _, error = _call(
            c, "upload_youtube_caption", {"post_id": post_id, "language": "pt-BR", "filename": "pt.srt", "content": SRT}
        )
        assert error["code"] == INVALID_PARAMS
        assert "Use 'pt'" in error["message"]

        _, error = _call(c, "upload_youtube_caption", {"post_id": post_id, "language": "pt", "filename": "pt.srt"})
        assert error["code"] == INVALID_PARAMS
        assert "exactly one of content" in error["message"]

        _, error = _call(
            c, "upload_youtube_caption", {"post_id": post_id, "language": "pt", "filename": "pt.txt", "content": SRT}
        )
        assert error["code"] == INVALID_PARAMS

        reader = setup["client"](permissions=[p for p in PERMISSION_KEYS if p != "create_posts"])
        _, error = _call(
            reader,
            "upload_youtube_caption",
            {"post_id": post_id, "language": "pt", "filename": "pt.srt", "content": SRT},
        )
        assert "Permission denied" in error["message"]

    def test_playlists(self, setup, _media_and_mocks):
        c = setup["client"]()
        post_id = str(setup["post"].id)

        channel, error = _call(c, "list_youtube_playlists", {"account_id": str(setup["youtube"].id)})
        assert error is None, error
        assert channel["playlists"][0]["id"] == "PLreviews"

        result, error = _call(c, "set_youtube_playlists", {"post_id": post_id, "playlist_ids": ["PLreviews"]})
        assert error is None, error
        assert result["playlists"][0]["title"] == "Reviews"
        assert result["playlists"][0]["status"] == "pending"

        got, _ = _call(c, "get_youtube_playlists", {"post_id": post_id})
        assert [p["playlist_id"] for p in got["playlists"]] == ["PLreviews"]

        _, error = _call(c, "set_youtube_playlists", {"post_id": post_id, "playlist_ids": ["bad id"]})
        assert error["code"] == INVALID_PARAMS
        assert YouTubePlaylistItem.objects.count() == 1

    def test_unknown_post_is_not_found(self, setup):
        _, error = _call(
            setup["client"](), "list_youtube_captions", {"post_id": "00000000-0000-0000-0000-000000000000"}
        )
        assert error["code"] == INVALID_PARAMS
        assert "Post not found" in error["message"]
