"""REST API + MCP: a Google Business Profile post's type and button (DROIX).

``google_business`` carries what the composer's "Post settings" panel does and
is stored under the same ``platform_extra`` keys, so the publisher builds the
same ``localPosts.create`` body. No HTTP leaves the test.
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
from providers.google_business import build_local_post_body

MCP_URL = "/api/v1/mcp/"
LINK = "https://example.com/article"
LEARN_MORE = {"button": "learn_more", "button_url": LINK}
EMPTY = {
    "type": "update",
    "button": None,
    "button_url": None,
    "title": None,
    "start_date": None,
    "start_time": None,
    "end_date": None,
    "end_time": None,
    "coupon_code": None,
    "redeem_url": None,
    "terms": None,
}


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


@pytest.fixture
def user(db):
    from apps.accounts.models import User

    return User.objects.create_user(
        email="gbp-settings@example.com", password="testpass123", name="GS", tos_accepted_at=timezone.now()
    )


@pytest.fixture
def organization(db):
    from apps.organizations.models import Organization

    return Organization.objects.create(name="GBP Settings Org")


@pytest.fixture
def workspace(db, organization, user):
    from apps.workspaces.models import Workspace

    workspace = Workspace.objects.create(name="GBP Settings WS", organization=organization)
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
        account_platform_id="locations/1" if platform == "google_business" else f"{platform}-1",
        account_name=f"Acme {platform}",
        connection_status="connected",
    )


@pytest.fixture
def accounts(db, workspace):
    return {platform: _account(workspace, platform) for platform in ("google_business", "facebook")}


@pytest.fixture
def api(user, workspace, accounts):
    key = services.issue_api_key(
        workspace=workspace,
        social_accounts=list(accounts.values()),
        issued_by=user,
        name="gbp-settings",
        permissions=list(PERMISSION_KEYS),
    )
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")


def _create(api, account, **body):
    payload = {"social_account_id": str(account.id), "caption": "News", **body}
    return api.post("/api/v1/posts/", data=json.dumps(payload), content_type="application/json")


def _patch(api, post_id, body):
    return api.patch(f"/api/v1/posts/{post_id}", data=json.dumps(body), content_type="application/json")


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
class TestCreate:
    def test_learn_more_button_is_stored_echoed_and_reaches_google(self, api, accounts):
        r = _create(api, accounts["google_business"], google_business=LEARN_MORE)

        assert r.status_code == 201, r.content
        extra = PlatformPost.objects.get().platform_extra
        assert extra == {"topic_type": "STANDARD", "cta_type": "LEARN_MORE", "cta_url": LINK}
        assert r.json()["platform_posts"][0]["google_business"] == {**EMPTY, **LEARN_MORE}
        # What the publisher sends Google for this row.
        assert build_local_post_body("News", extra)["callToAction"] == {"actionType": "LEARN_MORE", "url": LINK}

    def test_scheduling_keeps_the_button(self, api, accounts):
        r = _create(
            api,
            accounts["google_business"],
            action="schedule",
            scheduled_at=(timezone.now() + timedelta(days=1)).isoformat(),
            google_business=LEARN_MORE,
        )

        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra["cta_type"] == "LEARN_MORE"

    def test_call_button_needs_no_link(self, api, accounts):
        r = _create(api, accounts["google_business"], google_business={"button": "call"})

        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra == {"topic_type": "STANDARD", "cta_type": "CALL"}

    def test_an_event_with_a_button(self, api, accounts):
        event = {
            "type": "event",
            "title": "Open day",
            "start_date": "2030-05-01",
            "end_date": "2030-05-02",
            "start_time": "09:00",
            "button": "sign_up",
            "button_url": LINK,
        }

        r = _create(api, accounts["google_business"], google_business=event)

        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra == {
            "topic_type": "EVENT",
            "cta_type": "SIGN_UP",
            "cta_url": LINK,
            "event_title": "Open day",
            "event_start_date": "2030-05-01",
            "event_end_date": "2030-05-02",
            "event_start_time": "09:00",
        }
        assert r.json()["platform_posts"][0]["google_business"] == {**EMPTY, **event}

    def test_an_offer(self, api, accounts):
        offer = {
            "type": "offer",
            "title": "10% off",
            "start_date": "2030-05-01",
            "end_date": "2030-05-31",
            "coupon_code": "SPRING",
            "redeem_url": LINK,
            "terms": "One per customer.",
        }

        r = _create(api, accounts["google_business"], google_business=offer)

        assert r.status_code == 201, r.content
        extra = PlatformPost.objects.get().platform_extra
        assert extra["topic_type"] == "OFFER" and extra["offer_coupon_code"] == "SPRING"
        assert r.json()["platform_posts"][0]["google_business"] == {**EMPTY, **offer}

    def test_without_settings_a_google_business_post_echoes_a_plain_update(self, api, accounts):
        r = _create(api, accounts["google_business"])

        assert r.status_code == 201, r.content
        assert PlatformPost.objects.get().platform_extra == {}
        assert r.json()["platform_posts"][0]["google_business"] == EMPTY

    def test_other_platforms_echo_null(self, api, accounts):
        r = _create(api, accounts["facebook"])

        assert r.json()["platform_posts"][0]["google_business"] is None

    @pytest.mark.parametrize(
        ("settings", "fragment"),
        [
            ({"button": "learn_more"}, "button_url is required"),
            ({"button_url": LINK}, "without a button"),
            ({"button": "call", "button_url": LINK}, "takes no button_url"),
            ({"button": "learn_more", "button_url": "example.com/x"}, "full http(s) URL"),
            (
                {"type": "offer", "title": "x", "start_date": "2030-05-01", "end_date": "2030-05-02", **LEARN_MORE},
                "offer",
            ),
            ({"title": "Open day"}, "cannot be set on a Google Business update post"),
            ({"type": "event", "title": "Open day"}, "start and end dates"),
            ({"type": "event", "title": "Open day", "start_date": "2030-05-02", "end_date": "2030-05-01"}, "end after"),
        ],
    )
    def test_refuses_settings_google_would_not_take(self, api, accounts, settings, fragment):
        r = _create(api, accounts["google_business"], google_business=settings)

        assert r.status_code == 422, r.content
        assert fragment in r.content.decode()
        assert not Post.objects.exists()

    @pytest.mark.parametrize("settings", [{"button": "get_offer", "button_url": LINK}, {"cta": "learn_more"}])
    def test_refuses_unknown_buttons_and_fields(self, api, accounts, settings):
        r = _create(api, accounts["google_business"], google_business=settings)

        assert r.status_code == 422, r.content
        assert not Post.objects.exists()

    def test_refuses_the_settings_on_another_platform(self, api, accounts):
        r = _create(api, accounts["facebook"], google_business=LEARN_MORE)

        assert r.status_code == 422, r.content
        assert "only apply to Google Business Profile accounts" in r.content.decode()
        assert not Post.objects.exists()


@pytest.mark.django_db
class TestUpdate:
    def _post_with_extra(self, api, account, extra):
        post_id = _create(api, account).json()["id"]
        PlatformPost.objects.filter(post_id=post_id).update(platform_extra=extra)
        return post_id

    def test_adds_a_button_and_keeps_keys_it_does_not_own(self, api, accounts):
        post_id = self._post_with_extra(api, accounts["google_business"], {"language_code": "en-GB"})

        r = _patch(api, post_id, {"google_business": LEARN_MORE})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == {
            "language_code": "en-GB",
            "topic_type": "STANDARD",
            "cta_type": "LEARN_MORE",
            "cta_url": LINK,
        }
        assert r.json()["platform_posts"][0]["google_business"]["button"] == "learn_more"

    def test_the_object_replaces_the_settings_as_a_whole(self, api, accounts):
        post_id = self._post_with_extra(
            api, accounts["google_business"], {"topic_type": "STANDARD", "cta_type": "LEARN_MORE", "cta_url": LINK}
        )

        r = _patch(api, post_id, {"google_business": {"type": "update"}})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == {"topic_type": "STANDARD"}

    def test_omitting_it_leaves_the_button_alone(self, api, accounts):
        stored = {"topic_type": "STANDARD", "cta_type": "LEARN_MORE", "cta_url": LINK}
        post_id = self._post_with_extra(api, accounts["google_business"], stored)

        r = _patch(api, post_id, {"caption": "Edited"})

        assert r.status_code == 200, r.content
        assert PlatformPost.objects.get().platform_extra == stored

    def test_a_post_without_a_google_business_account_is_refused(self, api, accounts):
        post_id = _create(api, accounts["facebook"]).json()["id"]

        r = _patch(api, post_id, {"google_business": LEARN_MORE})

        assert r.status_code == 422, r.content
        assert "no Google Business Profile account" in r.content.decode()

    def test_bad_settings_are_refused_before_anything_is_written(self, api, accounts):
        post_id = self._post_with_extra(api, accounts["google_business"], {"language_code": "en-GB"})

        r = _patch(api, post_id, {"caption": "Edited", "google_business": {"button": "learn_more"}})

        assert r.status_code == 422, r.content
        assert PlatformPost.objects.get().platform_extra == {"language_code": "en-GB"}
        assert Post.objects.get().caption == "News"


@pytest.mark.django_db
class TestMcp:
    def test_create_tools_list_the_field(self, api):
        response = api.post(
            MCP_URL,
            data=json.dumps({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1}),
            content_type="application/json",
        )
        tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        for name in ("create_draft", "schedule_post"):
            props = tools[name]["inputSchema"]["properties"]["google_business"]["properties"]
            assert "learn_more" in props["button"]["enum"]
            assert "button_url" in props

    def test_schedule_post_with_a_learn_more_button(self, api, accounts):
        body, error = _mcp_call(
            api,
            "schedule_post",
            {
                "social_account_id": str(accounts["google_business"].id),
                "caption": "News",
                "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                "google_business": LEARN_MORE,
            },
        )

        assert error is None, error
        assert PlatformPost.objects.get().platform_extra == {
            "topic_type": "STANDARD",
            "cta_type": "LEARN_MORE",
            "cta_url": LINK,
        }
        assert body["platform_posts"][0]["google_business"]["button_url"] == LINK

    def test_create_draft_with_a_button(self, api, accounts):
        _body, error = _mcp_call(
            api,
            "create_draft",
            {
                "social_account_id": str(accounts["google_business"].id),
                "caption": "News",
                "google_business": LEARN_MORE,
            },
        )

        assert error is None, error
        assert PlatformPost.objects.get().platform_extra["cta_url"] == LINK

    @pytest.mark.parametrize(
        ("platform", "settings", "fragment"),
        [
            ("facebook", LEARN_MORE, "only apply to Google Business Profile accounts"),
            ("google_business", {"button": "learn_more"}, "button_url is required"),
            ("google_business", {"button": "get_offer", "button_url": LINK}, "is not one of"),
            ("google_business", {"cta": "learn_more"}, "Additional properties"),
            ("google_business", {"button": 5}, "is not of type"),
            ("google_business", "learn_more", "is not of type"),
        ],
    )
    def test_refuses_what_rest_refuses(self, api, accounts, platform, settings, fragment):
        _body, error = _mcp_call(
            api,
            "create_draft",
            {"social_account_id": str(accounts[platform].id), "caption": "News", "google_business": settings},
        )

        assert error is not None
        assert fragment in error["message"]
        assert not Post.objects.exists()


class TestRulesWithoutASchemaInFront:
    """The same refusals when a caller reaches the rules directly."""

    @pytest.mark.parametrize(
        ("settings", "fragment"),
        [
            ("learn_more", "must be an object"),
            ({"cta": "learn_more"}, "Unknown google_business field"),
            ({"button": 5}, "must be a string"),
            ({"button": "get_offer", "button_url": LINK}, "button must be one of"),
            ({"type": "alert"}, "type must be one of"),
        ],
    )
    def test_refusals(self, settings, fragment):
        from apps.composer.google_business import GoogleBusinessSettingsError, extra_from_api

        with pytest.raises(GoogleBusinessSettingsError, match=fragment):
            extra_from_api(settings)

    def test_names_are_not_case_sensitive_and_blanks_count_as_unset(self):
        from apps.composer.google_business import extra_from_api

        assert extra_from_api({"type": "Update", "button": "LEARN_MORE", "button_url": f" {LINK} ", "title": " "}) == {
            "topic_type": "STANDARD",
            "cta_type": "LEARN_MORE",
            "cta_url": LINK,
        }
