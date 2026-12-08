"""REST API + MCP: ``post_type`` and ``cover_frame_ms`` on a post's accounts (DROIX).

``post_type`` is stored as ``platform_extra["post_type"]``, the hint the
publisher already honours (a Facebook video published as a Reel);
``cover_frame_ms`` as ``platform_extra["thumb_offset"]``, the Instagram REELS
container's cover frame. No HTTP leaves the test.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from apps.api_keys import services
from apps.composer.models import PlatformPost, Post
from apps.members.models import PERMISSION_KEYS, OrgMembership, WorkspaceMembership
from apps.publisher.engine import PublishEngine
from providers.types import PostType

MCP_URL = "/api/v1/mcp/"


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


@pytest.fixture
def user(db):
    from apps.accounts.models import User

    return User.objects.create_user(
        email="post-settings@example.com", password="testpass123", name="PS", tos_accepted_at=timezone.now()
    )


@pytest.fixture
def organization(db):
    from apps.organizations.models import Organization

    return Organization.objects.create(name="Post Settings Org")


@pytest.fixture
def workspace(db, organization, user):
    from apps.workspaces.models import Workspace

    workspace = Workspace.objects.create(name="Post Settings WS", organization=organization)
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(
        user=user, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    return workspace


def _account(workspace, platform):
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.create(
        workspace=workspace,
        platform=platform,
        account_platform_id=f"{platform}-1",
        account_name=f"DROIX {platform}",
        connection_status="connected",
    )


@pytest.fixture
def accounts(db, workspace):
    return {
        platform: _account(workspace, platform)
        for platform in ("facebook", "instagram", "instagram_login", "linkedin_personal", "youtube")
    }


@pytest.fixture
def api_key(user, workspace, accounts):
    return services.issue_api_key(
        workspace=workspace,
        social_accounts=list(accounts.values()),
        issued_by=user,
        name="post-settings",
        permissions=list(PERMISSION_KEYS),
    )


@pytest.fixture
def api(api_key):
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {api_key.plaintext_token}")


@pytest.fixture
def video(db, organization, workspace, user):
    from apps.media_library.models import MediaAsset

    return MediaAsset.objects.create(
        organization=organization,
        workspace=workspace,
        uploaded_by=user,
        file="test/short.mp4",
        filename="short.mp4",
        media_type="video",
        mime_type="video/mp4",
        duration=30,
    )


def _create(api, account, **body):
    payload = {"social_account_id": str(account.id), "caption": "Short", **body}
    return api.post("/api/v1/posts/", data=json.dumps(payload), content_type="application/json")


def _patch(api, post_id, body):
    return api.patch(f"/api/v1/posts/{post_id}", data=json.dumps(body), content_type="application/json")


@pytest.mark.django_db
class TestCreate:
    def test_facebook_reel_is_stored_echoed_and_resolves_to_a_reel(self, api, accounts, video):
        r = _create(api, accounts["facebook"], post_type="reel", media_asset_ids=[str(video.id)])

        assert r.status_code == 201, r.content
        pp = PlatformPost.objects.get()
        assert pp.platform_extra == {"post_type": "reel"}
        child = r.json()["platform_posts"][0]
        assert child["post_type"] == "reel"
        assert child["cover_frame_ms"] is None
        # The key the publisher reads: one video + the hint is a Reel, not a Page video.
        assert PublishEngine._resolve_post_type("facebook", pp.platform_extra, 1, "video") is PostType.REEL

    def test_scheduling_keeps_the_settings(self, api, accounts, video):
        when = (timezone.now() + timedelta(days=1)).isoformat()
        r = _create(
            api,
            accounts["instagram"],
            post_type="reel",
            cover_frame_ms=600,
            media_asset_ids=[str(video.id)],
            action="schedule",
            scheduled_at=when,
        )
        assert r.status_code == 201, r.content
        pp = PlatformPost.objects.get()
        assert pp.status == "scheduled"
        assert pp.platform_extra == {"post_type": "reel", "thumb_offset": 600}

    @pytest.mark.parametrize("platform", ["instagram", "instagram_login"])
    def test_instagram_cover_frame_is_stored_as_thumb_offset(self, api, accounts, platform):
        r = _create(api, accounts[platform], cover_frame_ms=500)

        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra == {"thumb_offset": 500}
        child = r.json()["platform_posts"][0]
        assert child["cover_frame_ms"] == 500
        assert child["post_type"] is None

    def test_zero_is_a_cover_frame_not_unset(self, api, accounts):
        r = _create(api, accounts["instagram"], cover_frame_ms=0)
        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra == {"thumb_offset": 0}
        assert r.json()["platform_posts"][0]["cover_frame_ms"] == 0

    def test_nulls_mean_not_set(self, api, accounts):
        r = _create(api, accounts["facebook"], post_type=None, cover_frame_ms=None)
        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra == {}

    def test_merges_with_the_youtube_settings(self, api, accounts):
        r = _create(api, accounts["youtube"], title="GPD", post_type="short", youtube={"category_id": "28"})
        assert r.status_code == 201, r.content
        extra = PlatformPost.objects.get().platform_extra
        assert extra == {"category_id": "28", "post_type": "short"}
        child = r.json()["platform_posts"][0]
        assert child["post_type"] == "short"
        assert child["youtube"]["settings"]["category_id"] == "28"

    @pytest.mark.parametrize(
        ("platform", "post_type", "fragment"),
        [
            ("facebook", "reels", "post_type must be one of"),
            ("facebook", "REEL", "post_type must be one of"),
            ("facebook", "story", "isn't available for Facebook"),
            ("facebook", "carousel", "isn't available for Facebook"),
            ("instagram", "text", "isn't available for Instagram"),
            ("linkedin_personal", "reel", "isn't available for"),
            ("youtube", "reel", "isn't available for YouTube"),
        ],
    )
    def test_refuses_a_post_type_the_account_cannot_publish(self, api, accounts, platform, post_type, fragment):
        r = _create(api, accounts[platform], title="T", post_type=post_type)
        assert r.status_code == 422, r.content
        assert fragment in r.content.decode()
        assert not Post.objects.exists()

    @pytest.mark.parametrize("platform", ["facebook", "linkedin_personal", "youtube"])
    def test_refuses_a_cover_frame_outside_instagram(self, api, accounts, platform):
        r = _create(api, accounts[platform], title="T", cover_frame_ms=500)
        assert r.status_code == 422, r.content
        assert "only applies to Instagram" in r.content.decode()
        assert not Post.objects.exists()

    @pytest.mark.parametrize("value", [-1, True, "500", 1.5])
    def test_refuses_a_cover_frame_that_is_not_whole_milliseconds(self, api, accounts, value):
        r = _create(api, accounts["instagram"], cover_frame_ms=value)
        assert r.status_code == 422, r.content
        assert not Post.objects.exists()

    def test_accounts_without_settings_echo_nulls(self, api, accounts):
        child = _create(api, accounts["linkedin_personal"]).json()["platform_posts"][0]
        assert child["post_type"] is None and child["cover_frame_ms"] is None


@pytest.mark.django_db
class TestUpdate:
    def _post_with_extra(self, api, account, extra):
        post_id = _create(api, account).json()["id"]
        PlatformPost.objects.filter(post_id=post_id).update(platform_extra=extra)
        return post_id

    def test_sets_both_and_keeps_every_other_key(self, api, accounts):
        post_id = self._post_with_extra(api, accounts["instagram"], {"keep": "me", "post_type": "image"})

        r = _patch(api, post_id, {"post_type": "reel", "cover_frame_ms": 750})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == {"keep": "me", "post_type": "reel", "thumb_offset": 750}
        child = r.json()["platform_posts"][0]
        assert child["post_type"] == "reel" and child["cover_frame_ms"] == 750

    def test_omitted_fields_stay(self, api, accounts):
        post_id = self._post_with_extra(api, accounts["instagram"], {"post_type": "reel", "thumb_offset": 750})

        r = _patch(api, post_id, {"caption": "New caption"})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == {"post_type": "reel", "thumb_offset": 750}

    def test_null_unsets(self, api, accounts):
        post_id = self._post_with_extra(
            api, accounts["instagram"], {"keep": "me", "post_type": "reel", "thumb_offset": 750}
        )

        r = _patch(api, post_id, {"post_type": None, "cover_frame_ms": None})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == {"keep": "me"}
        child = r.json()["platform_posts"][0]
        assert child["post_type"] is None and child["cover_frame_ms"] is None

    def test_facebook_reel_can_be_switched_on_and_off(self, api, accounts):
        post_id = _create(api, accounts["facebook"]).json()["id"]
        assert _patch(api, post_id, {"post_type": "reel"}).status_code == 200
        assert PlatformPost.objects.get().platform_extra == {"post_type": "reel"}
        assert _patch(api, post_id, {"post_type": None}).status_code == 200
        assert PlatformPost.objects.get().platform_extra == {}

    def test_cover_frame_on_a_post_without_instagram_is_refused_before_writing(self, api, accounts):
        post_id = _create(api, accounts["facebook"]).json()["id"]

        r = _patch(api, post_id, {"caption": "changed", "post_type": "reel", "cover_frame_ms": 500})

        assert r.status_code == 422, r.content
        assert "no Instagram account" in r.content.decode()
        assert Post.objects.get().caption == "Short"
        assert PlatformPost.objects.get().platform_extra == {}

    def test_cover_frame_null_on_a_post_without_instagram_is_refused(self, api, accounts):
        post_id = _create(api, accounts["facebook"]).json()["id"]
        assert _patch(api, post_id, {"cover_frame_ms": None}).status_code == 422

    def test_an_unsupported_post_type_is_refused_before_writing(self, api, accounts):
        post_id = _create(api, accounts["facebook"]).json()["id"]

        r = _patch(api, post_id, {"caption": "changed", "post_type": "story"})

        assert r.status_code == 422, r.content
        assert Post.objects.get().caption == "Short"
        assert PlatformPost.objects.get().platform_extra == {}

    def test_with_youtube_settings_in_the_same_request(self, api, accounts):
        post_id = _create(api, accounts["youtube"], title="GPD", youtube={"category_id": "28"}).json()["id"]

        r = _patch(api, post_id, {"youtube": {"license": "youtube"}, "post_type": "short"})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == {
            "category_id": "28",
            "license": "youtube",
            "post_type": "short",
        }

    def test_a_post_with_several_accounts(self, api, accounts, user):
        """post_type reaches every child; cover_frame_ms only the Instagram one."""
        post = Post.objects.create(workspace=accounts["facebook"].workspace, author=user, caption="Both")
        facebook = PlatformPost.objects.create(post=post, social_account=accounts["facebook"], platform_extra={"x": 1})
        instagram = PlatformPost.objects.create(post=post, social_account=accounts["instagram"])

        r = _patch(api, post.id, {"post_type": "reel", "cover_frame_ms": 400})

        assert r.status_code == 200, r.content
        facebook.refresh_from_db()
        instagram.refresh_from_db()
        assert facebook.platform_extra == {"x": 1, "post_type": "reel"}
        assert instagram.platform_extra == {"post_type": "reel", "thumb_offset": 400}

    def test_a_post_type_one_of_several_accounts_cannot_take_is_refused(self, api, accounts, user):
        post = Post.objects.create(workspace=accounts["facebook"].workspace, author=user, caption="Both")
        PlatformPost.objects.create(post=post, social_account=accounts["facebook"])
        PlatformPost.objects.create(post=post, social_account=accounts["instagram"])

        r = _patch(api, post.id, {"post_type": "story"})

        assert r.status_code == 422, r.content
        assert "Facebook" in r.content.decode()
        assert all(pp.platform_extra == {} for pp in PlatformPost.objects.all())


def _mcp_call(client, name, arguments):
    response = client.post(
        MCP_URL,
        data=json.dumps(
            {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": name, "arguments": arguments}, "id": 1}
        ),
        content_type="application/json",
    )
    assert response.status_code == 200
    envelope = response.json()
    if "error" in envelope:
        return None, envelope["error"]
    return json.loads(envelope["result"]["content"][0]["text"]), None


@pytest.mark.django_db
class TestMcp:
    def test_create_tools_list_the_fields(self, api):
        response = api.post(
            MCP_URL,
            data=json.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1}),
            content_type="application/json",
        )
        tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        for name in ("create_draft", "schedule_post"):
            props = tools[name]["inputSchema"]["properties"]
            assert "reel" in props["post_type"]["enum"]
            assert props["cover_frame_ms"]["minimum"] == 0

    def test_create_draft_stores_and_echoes_them(self, api, accounts):
        body, error = _mcp_call(
            api,
            "create_draft",
            {
                "social_account_id": str(accounts["instagram_login"].id),
                "caption": "Short",
                "post_type": "reel",
                "cover_frame_ms": 500,
            },
        )
        assert error is None, error
        assert PlatformPost.objects.get().platform_extra == {"post_type": "reel", "thumb_offset": 500}
        assert body["platform_posts"][0]["cover_frame_ms"] == 500

    def test_schedule_post_with_a_facebook_reel(self, api, accounts, video):
        body, error = _mcp_call(
            api,
            "schedule_post",
            {
                "social_account_id": str(accounts["facebook"].id),
                "caption": "Short",
                "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                "media_asset_ids": [str(video.id)],
                "post_type": "reel",
            },
        )
        assert error is None, error
        assert PlatformPost.objects.get().platform_extra == {"post_type": "reel"}
        assert body["platform_posts"][0]["post_type"] == "reel"

    @pytest.mark.parametrize(
        ("platform", "arguments", "fragment"),
        [
            ("facebook", {"cover_frame_ms": 500}, "only applies to Instagram"),
            ("facebook", {"post_type": "story"}, "isn't available for Facebook"),
        ],
    )
    def test_refuses_what_rest_refuses(self, api, accounts, platform, arguments, fragment):
        _body, error = _mcp_call(
            api, "create_draft", {"social_account_id": str(accounts[platform].id), "caption": "Short", **arguments}
        )
        assert error is not None
        assert fragment in error["message"]
        assert not Post.objects.exists()
