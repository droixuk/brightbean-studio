"""MCP: the ``youtube`` argument on create_draft / schedule_post, and the YouTube tools (DROIX).

Same rules and the same stored shape as the REST API; the provider is mocked.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client
from django.utils import timezone

from apps.api_keys import services
from apps.composer.models import PlatformPost, Post
from apps.members.models import PERMISSION_KEYS, OrgMembership, WorkspaceMembership

MCP_URL = "/api/v1/mcp/"


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


@pytest.fixture
def user(db):
    from apps.accounts.models import User

    return User.objects.create_user(
        email="yt-mcp@example.com", password="testpass123", name="YT", tos_accepted_at=timezone.now()
    )


@pytest.fixture
def workspace(db, user):
    from apps.organizations.models import Organization
    from apps.workspaces.models import Workspace

    organization = Organization.objects.create(name="YT MCP Org")
    workspace = Workspace.objects.create(name="YT MCP WS", organization=organization)
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(
        user=user, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    return workspace


@pytest.fixture
def youtube(db, workspace):
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="UC-droix",
        account_name="DROIX",
        connection_status="connected",
    )


@pytest.fixture
def mcp(user, workspace, youtube):
    key = services.issue_api_key(
        workspace=workspace, social_accounts=[youtube], issued_by=user, name="yt", permissions=list(PERMISSION_KEYS)
    )
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")


def _call(client, name, arguments):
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
class TestYouTubeTools:
    def test_tools_are_listed_with_the_youtube_schema(self, mcp):
        response = mcp.post(
            MCP_URL,
            data=json.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1}),
            content_type="application/json",
        )
        tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        for name in ("create_draft", "schedule_post", "update_youtube_settings", "push_youtube_changes"):
            assert "youtube" in tools[name]["inputSchema"]["properties"]
        props = tools["create_draft"]["inputSchema"]["properties"]["youtube"]["properties"]
        assert "has_paid_product_placement" in props and "localizations" in props

    def test_create_draft_with_youtube_settings(self, mcp, youtube):
        body, error = _call(
            mcp,
            "create_draft",
            {
                "social_account_id": str(youtube.id),
                "caption": "Review",
                "title": "GPD Win 5",
                "youtube": {
                    "category_id": "28",
                    "has_paid_product_placement": False,
                    "default_language": "en-GB",
                    "localizations": {"de": {"title": "Titel", "description": "B"}},
                },
            },
        )
        assert error is None, error
        extra = PlatformPost.objects.get().platform_extra
        assert extra["category_id"] == "28"
        assert extra["has_paid_product_placement"] is False
        assert extra["localizations"] == {"de": {"title": "Titel", "description": "B"}}
        assert body["platform_posts"][0]["youtube"]["settings"]["default_language"] == "en-GB"

    def test_invalid_settings_are_invalid_params(self, mcp, youtube):
        _body, error = _call(
            mcp,
            "create_draft",
            {"social_account_id": str(youtube.id), "caption": "x", "youtube": {"default_language": "es-ES"}},
        )
        assert error is not None and "es-ES" in error["message"]
        assert not Post.objects.exists()
        _body, error = _call(
            mcp, "create_draft", {"social_account_id": str(youtube.id), "caption": "x", "youtube": {"bogus": 1}}
        )
        assert error is not None

    def test_schedule_post_with_youtube_settings(self, mcp, youtube):
        when = (timezone.now() + timedelta(days=2)).isoformat()
        with patch("apps.composer.services.publish_blocker", return_value=""):
            _body, error = _call(
                mcp,
                "schedule_post",
                {
                    "social_account_id": str(youtube.id),
                    "caption": "x",
                    "scheduled_at": when,
                    "youtube": {"notify_subscribers": False},
                },
            )
        assert error is None, error
        assert PlatformPost.objects.get().platform_extra == {"notify_subscribers": False}

    def test_update_youtube_settings(self, mcp, youtube):
        body, _ = _call(
            mcp,
            "create_draft",
            {"social_account_id": str(youtube.id), "caption": "x", "youtube": {"license": "youtube"}},
        )
        body, error = _call(
            mcp, "update_youtube_settings", {"post_id": body["id"], "youtube": {"license": None, "embeddable": False}}
        )
        assert error is None, error
        assert PlatformPost.objects.get().platform_extra == {"embeddable": False}

    def test_push_youtube_changes(self, mcp, youtube, user):
        post = Post.objects.create(workspace=youtube.workspace, author=user, title="T", caption="C")
        pp = PlatformPost.objects.create(
            post=post,
            social_account=youtube,
            status="published",
            platform_post_id="vid123",
            published_at=timezone.now(),
            platform_extra={"privacy_status": "public"},
        )
        provider = MagicMock()
        provider.update_video.return_value = {"changed": ["description"], "not_updatable": []}
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            body, error = _call(
                mcp, "push_youtube_changes", {"post_id": str(post.id), "description": "New description"}
            )
        assert error is None, error
        assert body["results"][0]["changed"] == ["description"]
        pp.refresh_from_db()
        assert pp.platform_specific_caption == "New description"
        assert provider.update_video.call_args.args[2]["snippet"]["description"] == "New description"

    def test_push_without_a_video(self, mcp, youtube):
        body, _ = _call(mcp, "create_draft", {"social_account_id": str(youtube.id), "caption": "x"})
        _body, error = _call(mcp, "push_youtube_changes", {"post_id": body["id"]})
        assert error is not None and "no video" in error["message"]
