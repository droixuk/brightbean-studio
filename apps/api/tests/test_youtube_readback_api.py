"""REST + MCP: the video's live state in PostResponse, and the read-back / analytics endpoints (DROIX).

No HTTP leaves the test: the providers are mocked.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.api_keys import services
from apps.composer.models import PlatformPost, Post
from apps.members.models import PERMISSION_KEYS, OrgMembership, WorkspaceMembership
from apps.publisher import youtube_publish_at as ypa
from apps.publisher import youtube_video as yv
from apps.publisher.models import YouTubeVideoSnapshot
from apps.social_accounts.models import AnalyticsPlatformConfig


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


ITEM = {
    "id": "vid1",
    "snippet": {"title": "GPD Win 5"},
    "status": {"uploadStatus": "uploaded", "privacyStatus": "private"},
    "processingDetails": {
        "processingStatus": "processing",
        "processingProgress": {"partsTotal": "10", "partsProcessed": "3", "timeLeftMs": "60000"},
    },
    "fileDetails": {"fileName": "win5.mp4", "fileSize": "1000"},
    "player": {"embedHtml": '<iframe src="//www.youtube.com/embed/vid1"></iframe>'},
}
REPORT = {"video_id": "vid1", "start": "a", "end": "b", "errors": {}, "totals": {"views": 42.0}}


@pytest.fixture(autouse=True)
def _clean():
    cache.clear()
    AnalyticsPlatformConfig.objects.update_or_create(platform="youtube", defaults={"is_enabled": True})


@pytest.fixture
def provider():
    p = MagicMock()
    p.credentials = {"client_id": "cid"}
    p.get_videos_readback.side_effect = lambda token, ids: {v: ITEM for v in ids if v == "vid1"}
    p.list_captions.return_value = [{"id": "c1", "snippet": {"language": "en", "trackKind": "ASR"}}]
    p.get_video_analytics.return_value = REPORT
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(p, "tok")),
        patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(p, "tok")),
    ):
        yield p


@pytest.fixture
def setup(db):
    from apps.accounts.models import User
    from apps.organizations.models import Organization
    from apps.social_accounts.models import SocialAccount
    from apps.workspaces.models import Workspace

    user = User.objects.create_user(email="rb@example.com", password="pw", name="R", tos_accepted_at=timezone.now())
    org = Organization.objects.create(name="Org")
    ws = Workspace.objects.create(name="WS", organization=org)
    OrgMembership.objects.create(user=user, organization=org, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER)
    youtube = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="UC1", account_name="DROIX", connection_status="connected"
    )
    post = Post.objects.create(workspace=ws, author=user, title="Review", caption="c")
    pp = PlatformPost.objects.create(
        post=post,
        social_account=youtube,
        status=PlatformPost.Status.PUBLISHED,
        platform_post_id="vid1",
        published_at=timezone.now() - timedelta(days=1),
        platform_extra={"privacy_status": "public"},
    )

    def client(permissions=None):
        key = services.issue_api_key(
            workspace=ws,
            social_accounts=[youtube],
            issued_by=user,
            name="rb",
            permissions=list(PERMISSION_KEYS if permissions is None else permissions),
        )
        return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")

    return {"post": post, "pp": pp, "youtube": youtube, "user": user, "ws": ws, "client": client}


def _mcp(client, name, arguments):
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


@pytest.mark.django_db
class TestPostResponse:
    def test_published_post_carries_links_embed_and_state(self, setup):
        r = setup["client"]().get(f"/api/v1/posts/{setup['post'].id}")
        yt = r.json()["platform_posts"][0]["youtube"]
        assert yt["video_url"] == "https://www.youtube.com/watch?v=vid1"
        assert yt["short_url"] == "https://youtu.be/vid1"
        assert yt["studio_url"] == "https://studio.youtube.com/video/vid1/edit"
        assert 'src="https://www.youtube.com/embed/vid1"' in yt["embed_html"]
        assert yt["status"]["state"] == "public" and yt["status"]["live"] is False

    def test_upload_now_video_has_its_url_before_publishing(self, setup):
        publish_at = timezone.now() + timedelta(days=2)
        post = Post.objects.create(workspace=setup["ws"], author=setup["user"], title="Early", caption="e")
        pp = PlatformPost.objects.create(
            post=post,
            social_account=setup["youtube"],
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=publish_at,
            platform_extra={"schedule_mode": "upload_now"},
        )
        ypa.record_state(pp, video_id="early1", publish_at=publish_at, set_handle=True)
        yt = setup["client"]().get(f"/api/v1/posts/{post.id}").json()["platform_posts"][0]["youtube"]
        assert yt["video_url"] == "https://www.youtube.com/watch?v=early1"
        assert yt["status"]["state"] == "scheduled"
        assert yt["status"]["publish_at"].endswith("Z")
        assert yt["status"]["label"].startswith("Uploaded · private · public at")

    def test_live_state_after_a_read(self, setup, provider):
        from apps.publisher import youtube_readback

        youtube_readback.refresh(setup["pp"])
        yt = setup["client"]().get(f"/api/v1/posts/{setup['post'].id}").json()["platform_posts"][0]["youtube"]
        assert yt["status"]["state"] == "processing" and yt["status"]["processing_percent"] == 30
        assert yt["status"]["live"] is True and yt["status"]["synced_at"]

    def test_deleted_video_keeps_its_id_but_no_links(self, setup):
        yv.record_remote(setup["pp"], deleted_at=timezone.now().isoformat(), deleted_video_id="vid1")
        yt = setup["client"]().get(f"/api/v1/posts/{setup['post'].id}").json()["platform_posts"][0]["youtube"]
        assert yt["video_id"] == "vid1" and yt["video_url"] == "" and yt["embed_html"] == ""
        assert yt["status"]["state"] == "deleted"


@pytest.mark.django_db
class TestReadbackEndpoints:
    def test_get_video_before_and_after_refresh(self, setup, provider):
        c = setup["client"]()
        post_id = setup["post"].id
        body = c.get(f"/api/v1/posts/{post_id}/youtube/video").json()
        assert body["data"] == {} and body["fetched_at"] is None and body["video_url"].endswith("vid1")
        provider.get_videos_readback.assert_not_called()

        r = c.post(f"/api/v1/posts/{post_id}/youtube/refresh", data="{}", content_type="application/json")
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["quota_units_spent"] == 51
        assert body["data"]["processing"]["percent"] == 30
        assert body["data"]["file"]["file_name"] == "win5.mp4"
        assert body["captions"][0]["automatic"] is True
        assert body["status"]["state"] == "processing"
        assert body["fetched_at"] and body["next_sync_at"]

        r = c.post(
            f"/api/v1/posts/{post_id}/youtube/refresh",
            data=json.dumps({"captions": False}),
            content_type="application/json",
        )
        assert r.json()["quota_units_spent"] == 1
        assert c.get(f"/api/v1/posts/{post_id}/youtube/video").json()["data"]["snippet"]["title"] == "GPD Win 5"

    def test_refresh_without_a_video_is_409(self, setup, provider):
        post = Post.objects.create(workspace=setup["ws"], author=setup["user"], title="Draft", caption="d")
        PlatformPost.objects.create(post=post, social_account=setup["youtube"], status=PlatformPost.Status.DRAFT)
        r = setup["client"]().post(
            f"/api/v1/posts/{post.id}/youtube/refresh", data="{}", content_type="application/json"
        )
        assert r.status_code == 409

    def test_refresh_needs_create_posts_and_analytics_needs_view_analytics(self, setup, provider):
        c = setup["client"](["view_analytics"])
        r = c.post(f"/api/v1/posts/{setup['post'].id}/youtube/refresh", data="{}", content_type="application/json")
        assert r.status_code == 403
        c = setup["client"](["create_posts"])
        r = c.post(
            f"/api/v1/posts/{setup['post'].id}/youtube/refresh",
            data=json.dumps({"analytics": True}),
            content_type="application/json",
        )
        assert r.status_code == 403
        assert c.get(f"/api/v1/posts/{setup['post'].id}/youtube/analytics").status_code == 403

    def test_analytics_stored_and_refreshed(self, setup, provider):
        c = setup["client"]()
        url = f"/api/v1/posts/{setup['post'].id}/youtube/analytics"
        assert c.get(url).json()["data"] == {}
        provider.get_video_analytics.assert_not_called()
        body = c.get(url + "?refresh=true").json()
        assert body["data"]["totals"]["views"] == 42.0 and body["captured_at"] and body["start_date"]
        r = c.post(
            f"/api/v1/posts/{setup['post'].id}/youtube/refresh",
            data=json.dumps({"analytics": True, "captions": False}),
            content_type="application/json",
        )
        assert r.status_code == 200
        assert provider.get_video_analytics.call_count == 2


@pytest.mark.django_db
class TestMcpTools:
    def test_listed(self, setup):
        r = setup["client"]().post(
            "/api/v1/mcp/",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            content_type="application/json",
        )
        names = {t["name"] for t in r.json()["result"]["tools"]}
        assert {"get_youtube_video", "refresh_youtube_video", "get_youtube_video_analytics"} <= names

    def test_get_refresh_and_analytics(self, setup, provider):
        c = setup["client"]()
        post_id = str(setup["post"].id)
        result, error = _mcp(c, "get_youtube_video", {"post_id": post_id})
        assert error is None and result["video_url"] == "https://www.youtube.com/watch?v=vid1"

        result, error = _mcp(c, "refresh_youtube_video", {"post_id": post_id, "analytics": True})
        assert error is None, error
        assert result["status"]["state"] == "processing" and result["quota_units_spent"] == 51
        assert YouTubeVideoSnapshot.objects.get().captions[0]["language"] == "en"

        result, error = _mcp(c, "get_youtube_video_analytics", {"post_id": post_id})
        assert error is None and result["data"]["totals"]["views"] == 42.0

    def test_refresh_needs_create_posts(self, setup, provider):
        c = setup["client"](["view_analytics"])
        _, error = _mcp(c, "refresh_youtube_video", {"post_id": str(setup["post"].id)})
        assert error is not None
        provider.get_videos_readback.assert_not_called()
