"""REST: ``/api/v1/posts/{id}/youtube/{captions,playlists}`` and ``/api/v1/accounts/{id}/youtube/playlists`` (DROIX).

No HTTP leaves the process: the provider is mocked and the follow-up task's
enqueue is patched.
"""

from __future__ import annotations

import shutil
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.utils import timezone

from apps.api_keys import services
from apps.composer.models import PlatformPost, Post
from apps.members.models import PERMISSION_KEYS, OrgMembership, WorkspaceMembership
from apps.publisher.models import YouTubeCaptionTrack, YouTubePlaylistItem

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHola\n"


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


@pytest.fixture(autouse=True)
def _media_and_cache():
    cache.clear()
    media = tempfile.mkdtemp()
    with override_settings(MEDIA_ROOT=media):
        yield
    shutil.rmtree(media, ignore_errors=True)


@pytest.fixture
def enqueue():
    with patch("apps.publisher.youtube_followups.enqueue") as mocked:
        yield mocked


@pytest.fixture
def provider():
    mocked = MagicMock()
    mocked.list_playlists.return_value = [
        {"id": "PLreviews", "title": "Reviews", "privacy_status": "public", "item_count": 3}
    ]
    with patch("apps.publisher.engine._provider_and_access_token", return_value=(mocked, "tok")):
        yield mocked


@pytest.fixture
def setup(db):
    from apps.accounts.models import User
    from apps.organizations.models import Organization
    from apps.social_accounts.models import SocialAccount
    from apps.workspaces.models import Workspace

    user = User.objects.create_user(email="yt@example.com", password="pw", name="YT", tos_accepted_at=timezone.now())
    org = Organization.objects.create(name="Org")
    ws = Workspace.objects.create(name="WS", organization=org)
    OrgMembership.objects.create(user=user, organization=org, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)
    youtube = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="UC1", account_name="DROIX", connection_status="connected"
    )
    linkedin = SocialAccount.objects.create(
        workspace=ws,
        platform="linkedin_personal",
        account_platform_id="li",
        account_name="LI",
        connection_status="connected",
    )
    post = Post.objects.create(workspace=ws, author=user, title="Review", caption="c")
    pp = PlatformPost.objects.create(
        post=post, social_account=youtube, status=PlatformPost.Status.PUBLISHED, platform_post_id="vid123"
    )
    li_post = Post.objects.create(workspace=ws, author=user, caption="li")
    PlatformPost.objects.create(post=li_post, social_account=linkedin, status=PlatformPost.Status.DRAFT)

    def client(permissions=None, accounts=None):
        key = services.issue_api_key(
            workspace=ws,
            social_accounts=accounts or [youtube, linkedin],
            issued_by=user,
            name="yt",
            permissions=list(permissions or PERMISSION_KEYS),
        )
        return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")

    return {"post": post, "pp": pp, "youtube": youtube, "linkedin": linkedin, "li_post": li_post, "client": client}


def _upload(client, post_id, *, language="es", name="", content=SRT, filename="es.srt"):
    return client.post(
        f"/api/v1/posts/{post_id}/youtube/captions",
        data={"file": SimpleUploadedFile(filename, content), "language": language, "name": name},
    )


@pytest.mark.django_db
class TestCaptionsEndpoints:
    def test_upload_creates_then_replaces_then_is_unchanged(self, setup, enqueue, django_capture_on_commit_callbacks):
        c = setup["client"]()
        post = setup["post"]

        with django_capture_on_commit_callbacks(execute=True):
            r = _upload(c, post.id)
        assert r.status_code == 201, r.content
        body = r.json()
        assert body["outcome"] == "created"
        assert body["language"] == "es"
        assert body["language_name"] == "Spanish"
        assert body["status"] == "pending"
        assert body["waiting_for_video"] is False
        assert body["filename"] == "es.srt"
        # The video exists, so the upload task is queued straight away.
        enqueue.assert_called_once_with(str(setup["pp"].id))

        r = _upload(c, post.id, content=SRT + b"\n2\n00:00:03,000 --> 00:00:04,000\nAdios\n")
        assert r.status_code == 200
        assert r.json()["outcome"] == "replaced"
        assert r.json()["id"] == body["id"]

        r = _upload(c, post.id, content=SRT + b"\n2\n00:00:03,000 --> 00:00:04,000\nAdios\n")
        assert r.status_code == 200
        assert r.json()["outcome"] == "unchanged"
        assert YouTubeCaptionTrack.objects.count() == 1

    def test_named_tracks_in_one_language_are_separate(self, setup, enqueue):
        c = setup["client"]()
        assert _upload(c, setup["post"].id, language="en", name="").status_code == 201
        assert (
            _upload(
                c,
                setup["post"].id,
                language="EN",
                name="SDH",
                filename="sdh.vtt",
                content=b"WEBVTT\n\n00:01.000 --> 00:02.000\nx\n",
            ).status_code
            == 201
        )

        r = c.get(f"/api/v1/posts/{setup['post'].id}/youtube/captions")
        assert r.status_code == 200
        body = r.json()
        assert body["video_id"] == "vid123"
        assert body["social_account_id"] == str(setup["youtube"].id)
        assert [(t["language"], t["name"]) for t in body["captions"]] == [("en", ""), ("en", "SDH")]

    def test_invalid_language_names_the_youtube_id(self, setup, enqueue):
        r = _upload(setup["client"](), setup["post"].id, language="es-ES")
        assert r.status_code == 422
        assert "Use 'es'" in r.json()["detail"]

    def test_invalid_files_are_refused(self, setup, enqueue):
        c = setup["client"]()
        r = _upload(c, setup["post"].id, filename="es.txt")
        assert r.status_code == 422
        r = _upload(c, setup["post"].id, content=b"<html><script>alert(1)</script>00:00:01,000 --> 00:00:02,000")
        assert r.status_code == 422
        assert "HTML" in r.json()["detail"]
        assert not YouTubeCaptionTrack.objects.exists()

    def test_non_youtube_post_is_422_and_foreign_post_is_404(self, setup, enqueue):
        c = setup["client"]()
        assert _upload(c, setup["li_post"].id).status_code == 422
        import uuid

        assert _upload(c, uuid.uuid4()).status_code == 404
        # A key whose allowlist lacks the YouTube channel can't see the post at all.
        narrow = setup["client"](accounts=[setup["linkedin"]])
        assert _upload(narrow, setup["post"].id).status_code == 404

    def test_writes_need_create_posts(self, setup, enqueue):
        reader = setup["client"](permissions=[p for p in PERMISSION_KEYS if p != "create_posts"])
        assert _upload(reader, setup["post"].id).status_code == 403
        assert reader.get(f"/api/v1/posts/{setup['post'].id}/youtube/captions").status_code == 200

    def test_delete_is_204_before_youtube_and_202_after(self, setup, enqueue):
        c = setup["client"]()
        track_id = _upload(c, setup["post"].id).json()["id"]

        r = c.delete(f"/api/v1/posts/{setup['post'].id}/youtube/captions/{track_id}")
        assert r.status_code == 204
        assert not YouTubeCaptionTrack.objects.exists()

        track_id = _upload(c, setup["post"].id).json()["id"]
        YouTubeCaptionTrack.objects.filter(id=track_id).update(status="uploaded", youtube_caption_id="cap-1")
        r = c.delete(f"/api/v1/posts/{setup['post'].id}/youtube/captions/{track_id}")
        assert r.status_code == 202
        assert r.json()["status"] == "deleting"

        import uuid

        assert c.delete(f"/api/v1/posts/{setup['post'].id}/youtube/captions/{uuid.uuid4()}").status_code == 404

    def test_busy_track_is_409(self, setup, enqueue):
        c = setup["client"]()
        track_id = _upload(c, setup["post"].id).json()["id"]
        YouTubeCaptionTrack.objects.filter(id=track_id).update(status="uploading")
        assert _upload(c, setup["post"].id, content=SRT + b"\n").status_code == 409
        assert c.delete(f"/api/v1/posts/{setup['post'].id}/youtube/captions/{track_id}").status_code == 409


@pytest.mark.django_db
class TestPlaylistEndpoints:
    def test_put_then_get(self, setup, enqueue, django_capture_on_commit_callbacks):
        c = setup["client"]()
        url = f"/api/v1/posts/{setup['post'].id}/youtube/playlists"

        with django_capture_on_commit_callbacks(execute=True):
            r = c.put(
                url, data={"playlist_ids": ["PLreviews", "PLhandhelds", "PLreviews"]}, content_type="application/json"
            )
        assert r.status_code == 200, r.content
        body = r.json()
        assert [p["playlist_id"] for p in body["playlists"]] == ["PLreviews", "PLhandhelds"]
        assert {p["status"] for p in body["playlists"]} == {"pending"}
        enqueue.assert_called_once()

        assert [p["playlist_id"] for p in c.get(url).json()["playlists"]] == ["PLreviews", "PLhandhelds"]

        r = c.put(url, data={"playlist_ids": []}, content_type="application/json")
        assert r.json()["playlists"] == []
        assert not YouTubePlaylistItem.objects.exists()

    def test_bad_ids_are_422(self, setup, enqueue):
        r = setup["client"]().put(
            f"/api/v1/posts/{setup['post'].id}/youtube/playlists",
            data={"playlist_ids": ["not a playlist"]},
            content_type="application/json",
        )
        assert r.status_code == 422

    def test_channel_playlists_are_listed_and_cached(self, setup, provider):
        c = setup["client"]()
        url = f"/api/v1/accounts/{setup['youtube'].id}/youtube/playlists"

        first = c.get(url)
        assert first.status_code == 200, first.content
        assert first.json()["playlists"] == [
            {"id": "PLreviews", "title": "Reviews", "privacy_status": "public", "item_count": 3}
        ]
        assert first.json()["cached"] is False
        assert c.get(url).json()["cached"] is True
        provider.list_playlists.assert_called_once()

        assert c.get(f"{url}?refresh=true").json()["cached"] is False
        assert provider.list_playlists.call_count == 2

    def test_channel_playlists_errors(self, setup, provider):
        c = setup["client"]()
        assert c.get(f"/api/v1/accounts/{setup['linkedin'].id}/youtube/playlists").status_code == 422
        narrow = setup["client"](accounts=[setup["linkedin"]])
        assert narrow.get(f"/api/v1/accounts/{setup['youtube'].id}/youtube/playlists").status_code == 403

        from providers.exceptions import APIError

        provider.list_playlists.side_effect = APIError("boom", status_code=500)
        r = c.get(f"/api/v1/accounts/{setup['youtube'].id}/youtube/playlists")
        assert r.status_code == 503
        assert "unavailable" in r.json()["detail"]

    def test_paths_are_in_the_openapi_schema(self, setup):
        r = setup["client"]().get("/api/v1/openapi.json")
        paths = r.json()["paths"]
        assert "/api/v1/posts/{post_id}/youtube/captions" in paths
        assert {"get", "post"} <= set(paths["/api/v1/posts/{post_id}/youtube/captions"])
        assert "delete" in paths["/api/v1/posts/{post_id}/youtube/captions/{caption_id}"]
        assert {"get", "put"} <= set(paths["/api/v1/posts/{post_id}/youtube/playlists"])
        assert "get" in paths["/api/v1/accounts/{account_id}/youtube/playlists"]
