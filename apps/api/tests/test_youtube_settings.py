"""REST API: the ``youtube`` settings object, the video state in PostResponse, and the
``/posts/{id}/youtube/*`` actions (DROIX). No HTTP leaves the test: the provider is mocked.
"""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client
from django.utils import timezone

from apps.api_keys import services
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.members.models import PERMISSION_KEYS, OrgMembership, WorkspaceMembership
from apps.publisher import youtube_publish_at as ypa
from providers.youtube import youtube_publish_at


class _SecureClient(Client):
    def generic(self, method, path, *args, **kwargs):
        kwargs["secure"] = True
        return super().generic(method, path, *args, **kwargs)


@pytest.fixture
def user(db):
    from apps.accounts.models import User

    return User.objects.create_user(
        email="yt-api@example.com", password="testpass123", name="YT", tos_accepted_at=timezone.now()
    )


@pytest.fixture
def organization(db):
    from apps.organizations.models import Organization

    return Organization.objects.create(name="YT API Org")


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="YT API WS", organization=organization)


@pytest.fixture
def memberships(db, user, organization, workspace):
    OrgMembership.objects.create(user=user, organization=organization, org_role=OrgMembership.OrgRole.OWNER)
    return WorkspaceMembership.objects.create(
        user=user, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )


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
def linkedin(db, workspace):
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.create(
        workspace=workspace,
        platform="linkedin_personal",
        account_platform_id="li",
        account_name="LI",
        connection_status="connected",
    )


def _client(user, workspace, accounts, permissions=None):
    key = services.issue_api_key(
        workspace=workspace,
        social_accounts=accounts,
        issued_by=user,
        name="yt",
        permissions=list(permissions or PERMISSION_KEYS),
    )
    return _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")


@pytest.fixture
def api(user, memberships, workspace, youtube, linkedin):
    return _client(user, workspace, [youtube, linkedin])


@pytest.fixture
def video(db, organization, workspace, user):
    from apps.media_library.models import MediaAsset

    return MediaAsset.objects.create(
        organization=organization,
        workspace=workspace,
        uploaded_by=user,
        file="test/v.mp4",
        filename="v.mp4",
        media_type="video",
        mime_type="video/mp4",
    )


@pytest.fixture
def thumb(db, organization, workspace, user):
    from apps.media_library.models import MediaAsset

    return MediaAsset.objects.create(
        organization=organization,
        workspace=workspace,
        uploaded_by=user,
        file="test/t.jpg",
        filename="t.jpg",
        media_type="image",
        mime_type="image/jpeg",
    )


FULL = {
    "privacy_status": "unlisted",
    "made_for_kids": False,
    "tags": ["gpd", "win 5"],
    "category_id": "28",
    "schedule_mode": "upload_now",
    "contains_synthetic_media": True,
    "has_paid_product_placement": False,
    "notify_subscribers": False,
    "license": "youtube",
    "embeddable": True,
    "public_stats_viewable": True,
    "recording_date": "2026-11-30",
    "default_language": "en-GB",
    "default_audio_language": "en-GB",
    "localizations": {"de": {"title": "Titel", "description": "Beschreibung"}},
}


def _create(api, account, youtube=None, **body):
    payload = {"social_account_id": str(account.id), "caption": "Review", "title": "GPD Win 5", **body}
    if youtube is not None:
        payload["youtube"] = youtube
    return api.post("/api/v1/posts/", data=json.dumps(payload), content_type="application/json")


def _post(api, path, body=None):
    return api.post(path, data=json.dumps(body or {}), content_type="application/json")


@pytest.mark.django_db
class TestCreateAndUpdate:
    def test_create_stores_every_setting_and_echoes_it(self, api, youtube, thumb):
        r = _create(api, youtube, {**FULL, "thumbnail_asset_id": str(thumb.id)})
        assert r.status_code == 201, r.content
        pp = PlatformPost.objects.get()
        assert pp.platform_extra == {
            "privacy_status": "unlisted",
            "self_declared_made_for_kids": False,
            "tags": ["gpd", "win 5"],
            "thumbnail_asset_id": str(thumb.id),
            "category_id": "28",
            "schedule_mode": "upload_now",
            "contains_synthetic_media": True,
            "has_paid_product_placement": False,
            "notify_subscribers": False,
            "license": "youtube",
            "embeddable": True,
            "public_stats_viewable": True,
            "recording_date": "2026-11-30",
            "default_language": "en-GB",
            "default_audio_language": "en-GB",
            "localizations": {"de": {"title": "Titel", "description": "Beschreibung"}},
        }
        yt = r.json()["platform_posts"][0]["youtube"]
        assert yt["settings"] == {**FULL, "thumbnail_asset_id": str(thumb.id)}
        assert yt["video_id"] == "" and yt["deleted"] is False

    def test_create_and_schedule_with_upload_now_starts_the_upload(
        self, api, youtube, video, django_capture_on_commit_callbacks
    ):
        when = (timezone.now() + timedelta(days=1)).isoformat()
        with (
            patch("apps.publisher.tasks.sync_youtube_publish_at") as task,
            django_capture_on_commit_callbacks(execute=True),
        ):
            r = _create(
                api,
                youtube,
                {"schedule_mode": "upload_now"},
                action="schedule",
                scheduled_at=when,
                media_asset_ids=[str(video.id)],
            )
        assert r.status_code == 201, r.content
        task.assert_called_once_with(str(PlatformPost.objects.get().id))

    @pytest.mark.parametrize(
        ("youtube_body", "fragment"),
        [
            ({"default_language": "es-ES"}, "es-ES"),
            ({"localizations": {"de": {"title": "T"}}}, "video language"),
            ({"category_id": "999"}, "category"),
            ({"tags": [f"tag number {i:03d} long" for i in range(25)]}, "500"),
            ({"localizations": {"ja": {"title": "T", "description": "日" * 1700}}, "default_language": "en"}, "bytes"),
        ],
    )
    def test_create_refuses_invalid_settings(self, api, youtube, youtube_body, fragment):
        r = _create(api, youtube, youtube_body)
        assert r.status_code == 422, r.content
        assert fragment in r.content.decode()
        assert not Post.objects.exists()

    def test_unknown_field_is_refused(self, api, youtube):
        r = _create(api, youtube, {"made_for_kid": True})
        assert r.status_code == 422

    def test_youtube_settings_on_another_platform_are_refused(self, api, linkedin):
        r = _create(api, linkedin, {"category_id": "28"})
        assert r.status_code == 422
        assert "YouTube account" in r.content.decode()

    def test_patch_omitted_stays_null_unsets(self, api, youtube):
        r = _create(api, youtube, {"category_id": "28", "license": "youtube", "tags": ["a"]})
        post_id = r.json()["id"]
        r = api.patch(
            f"/api/v1/posts/{post_id}",
            data=json.dumps({"youtube": {"license": None, "has_paid_product_placement": True}}),
            content_type="application/json",
        )
        assert r.status_code == 200, r.content
        extra = PlatformPost.objects.get().platform_extra
        assert extra == {"category_id": "28", "tags": ["a"], "has_paid_product_placement": True}
        settings = r.json()["platform_posts"][0]["youtube"]["settings"]
        assert settings["license"] is None and settings["has_paid_product_placement"] is True

    def test_patch_validates_before_writing(self, api, youtube):
        post_id = _create(api, youtube, {"category_id": "28"}).json()["id"]
        r = api.patch(
            f"/api/v1/posts/{post_id}",
            data=json.dumps({"caption": "changed", "youtube": {"default_audio_language": "xx-YY"}}),
            content_type="application/json",
        )
        assert r.status_code == 422
        assert Post.objects.get().caption == "Review"

    def test_patch_youtube_on_a_post_without_youtube(self, api, linkedin):
        post_id = _create(api, linkedin).json()["id"]
        r = api.patch(
            f"/api/v1/posts/{post_id}", data=json.dumps({"youtube": {"tags": []}}), content_type="application/json"
        )
        assert r.status_code == 422

    def test_other_platforms_have_no_youtube_block(self, api, linkedin):
        body = _create(api, linkedin).json()
        assert body["platform_posts"][0]["youtube"] is None
        assert body["platform_posts"][0]["permalink"] == ""


def _published(youtube, user, *, extra=None):
    post = Post.objects.create(workspace=youtube.workspace, author=user, title="T", caption="C")
    return PlatformPost.objects.create(
        post=post,
        social_account=youtube,
        status="published",
        published_at=timezone.now(),
        platform_post_id="vid123",
        permalink="https://www.youtube.com/watch?v=vid123",
        platform_extra={"privacy_status": "public", **(extra or {})},
    )


def _provider():
    provider = MagicMock()
    provider.update_video.return_value = {"changed": ["title"], "not_updatable": []}
    return provider


@pytest.mark.django_db
class TestVideoState:
    def test_published_video_id_and_urls(self, api, youtube, user):
        pp = _published(youtube, user)
        body = api.get(f"/api/v1/posts/{pp.post_id}").json()
        child = body["platform_posts"][0]
        assert child["permalink"] == "https://www.youtube.com/watch?v=vid123"
        assert child["youtube"]["video_id"] == "vid123"
        assert child["youtube"]["video_url"] == "https://www.youtube.com/watch?v=vid123"
        assert child["youtube"]["studio_url"] == "https://studio.youtube.com/video/vid123/edit"

    def test_upload_now_video_before_its_publish_time(self, api, youtube, user):
        when = timezone.now() + timedelta(days=1)
        post = Post.objects.create(workspace=youtube.workspace, author=user, title="T", caption="C", scheduled_at=when)
        pp = PlatformPost.objects.create(post=post, social_account=youtube, status="scheduled", scheduled_at=when)
        pp.platform_extra = {
            "schedule_mode": "upload_now",
            ypa.VIDEO_ID_KEY: "early1",
            ypa.OWNER_KEY: str(pp.id),
            ypa.UPLOADED_FOR_KEY: youtube_publish_at(when),
        }
        pp.save()
        child = api.get(f"/api/v1/posts/{post.id}").json()["platform_posts"][0]
        assert child["youtube"]["video_id"] == "early1"
        assert child["youtube"]["uploaded_for_publish_at"] == youtube_publish_at(when)
        assert child["youtube"]["settings"]["schedule_mode"] == "upload_now"


@pytest.mark.django_db
class TestYouTubeActions:
    def test_sync_applies_edits_and_pushes(self, api, youtube, user):
        pp = _published(youtube, user)
        provider = _provider()
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            r = _post(
                api,
                f"/api/v1/posts/{pp.post_id}/youtube/sync",
                {"title": "New title", "youtube": {"category_id": "28", "tags": ["x"]}},
            )
        assert r.status_code == 200, r.content
        body = r.json()
        assert body["results"] == [
            {
                "platform_post_id": str(pp.id),
                "video_id": "vid123",
                "changed": ["title"],
                "not_updatable": [],
                "dry_run": False,
            }
        ]
        pp.refresh_from_db()
        assert pp.platform_specific_title == "New title"
        assert pp.post.title == "T"
        assert pp.platform_extra["category_id"] == "28"
        desired = provider.update_video.call_args.args[2]
        assert desired["snippet"]["title"] == "New title" and desired["snippet"]["categoryId"] == "28"
        assert body["post"]["platform_posts"][0]["youtube"]["last_action"]["action"] == "push"

    def test_sync_dry_run_saves_nothing_and_needs_no_publish_permission(self, user, memberships, workspace, youtube):
        api = _client(user, workspace, [youtube], permissions=["create_posts"])
        pp = _published(youtube, user)
        provider = _provider()
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            r = _post(api, f"/api/v1/posts/{pp.post_id}/youtube/sync", {"title": "Maybe", "dry_run": True})
            assert r.status_code == 200, r.content
            assert r.json()["results"][0]["dry_run"] is True
            assert _post(api, f"/api/v1/posts/{pp.post_id}/youtube/sync", {}).status_code == 403
        pp.refresh_from_db()
        assert pp.platform_specific_title is None

    def test_sync_refuses_invalid_settings(self, api, youtube, user):
        pp = _published(youtube, user)
        r = _post(api, f"/api/v1/posts/{pp.post_id}/youtube/sync", {"youtube": {"default_language": "es-ES"}})
        assert r.status_code == 422

    def test_sync_refuses_a_title_or_description_youtube_would(self, api, youtube, user):
        pp = _published(youtube, user)
        url = f"/api/v1/posts/{pp.post_id}/youtube/sync"
        assert _post(api, url, {"title": "I <3 it"}).status_code == 422
        r = _post(api, url, {"description": "日" * 1700})
        assert r.status_code == 422 and "bytes" in r.content.decode()

    def test_sync_without_a_video_is_409(self, api, youtube):
        post_id = _create(api, youtube).json()["id"]
        assert _post(api, f"/api/v1/posts/{post_id}/youtube/sync").status_code == 409

    def test_youtube_failure_is_502(self, api, youtube, user):
        from providers.exceptions import APIError

        pp = _published(youtube, user)
        provider = _provider()
        provider.update_video.side_effect = APIError("boom", status_code=500, platform="YouTube")
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            r = _post(api, f"/api/v1/posts/{pp.post_id}/youtube/sync")
        assert r.status_code == 502

    def test_unlist(self, api, youtube, user):
        pp = _published(youtube, user)
        provider = _provider()
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            r = _post(api, f"/api/v1/posts/{pp.post_id}/youtube/unlist")
        assert r.status_code == 200, r.content
        assert r.json()["platform_posts"][0]["youtube"]["settings"]["privacy_status"] == "unlisted"

    def test_delete_needs_confirm(self, api, youtube, user):
        pp = _published(youtube, user)
        provider = _provider()
        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            assert _post(api, f"/api/v1/posts/{pp.post_id}/youtube/delete").status_code == 422
            assert _post(api, f"/api/v1/posts/{pp.post_id}/youtube/delete", {"confirm": False}).status_code == 422
            provider.delete_video.assert_not_called()
            r = _post(api, f"/api/v1/posts/{pp.post_id}/youtube/delete", {"confirm": True})
        assert r.status_code == 200, r.content
        provider.delete_video.assert_called_once_with("tok", "vid123")
        child = r.json()["platform_posts"][0]
        assert child["youtube"]["deleted"] is True
        assert child["permalink"] == ""
        # A deleted video can't be pushed to again.
        assert _post(api, f"/api/v1/posts/{pp.post_id}/youtube/sync").status_code == 409

    def test_actions_need_publish_directly(self, user, memberships, workspace, youtube):
        api = _client(user, workspace, [youtube], permissions=["create_posts"])
        pp = _published(youtube, user)
        assert _post(api, f"/api/v1/posts/{pp.post_id}/youtube/unlist").status_code == 403
        assert _post(api, f"/api/v1/posts/{pp.post_id}/youtube/delete", {"confirm": True}).status_code == 403

    def test_media_attachment_not_required_for_drafts(self, api, youtube, video):
        r = _create(api, youtube, {"category_id": "28"}, media_asset_ids=[str(video.id)])
        assert r.status_code == 201
        assert PostMedia.objects.count() == 1
