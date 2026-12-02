"""A YouTube post's video after the upload (DROIX): thumbnails, push/unlist/delete, checklist.

Every provider is a MagicMock; nothing talks to YouTube.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.notifications.models import Notification
from apps.organizations.models import Organization
from apps.publisher import youtube_publish_at as ypa
from apps.publisher import youtube_video as yv
from apps.publisher.engine import PublishEngine
from apps.publisher.models import PublishLog
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, QuotaExceededError
from providers.types import PublishResult
from providers.youtube import youtube_publish_at


def _provider(extra=None, video_id="vid123"):
    provider = MagicMock()
    provider.publish_is_async = False
    provider.needs_local_media = False
    provider.publish_post.return_value = PublishResult(
        platform_post_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}", extra=extra or {}
    )
    provider.update_video.return_value = {"changed": [], "not_updatable": []}
    return provider


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="yt-video@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="youtube",
            account_platform_id="UC123",
            account_name="DROIX",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.post = Post.objects.create(
            workspace=self.workspace, author=self.user, title="GPD Win 5 review", caption="Review", tags=["base"]
        )
        self.thumb = self._asset("thumb.jpg", "image", "image/jpeg")
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="vid123",
            permalink="https://www.youtube.com/watch?v=vid123",
            published_at=timezone.now(),
            platform_extra={
                "privacy_status": "public",
                "self_declared_made_for_kids": False,
                "tags": ["gpd", "win 5"],
                "thumbnail_asset_id": str(self.thumb.id),
                "category_id": "28",
                "default_language": "en-GB",
                "localizations": {"de": {"title": "Titel", "description": "B"}},
                "has_paid_product_placement": False,
                "recording_date": "2026-11-30",
            },
        )

    def _asset(self, filename, media_type, mime, **fields):
        return MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            uploaded_by=self.user,
            file=f"test/{filename}",
            filename=filename,
            media_type=media_type,
            mime_type=mime,
            **fields,
        )

    def _patched(self, provider):
        return patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok"))


# ---------------------------------------------------------------------------
# Thumbnail outcome at upload
# ---------------------------------------------------------------------------


class UploadThumbnailTests(_Base):
    def setUp(self):
        super().setUp()
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.platform_post_id = ""
        self.pp.save()

    def _publish(self, provider, *, video=None):
        if video is not None:
            PostMedia.objects.create(post=self.post, media_asset=video, position=0)
        with (
            self._patched(provider),
            patch("apps.publisher.engine.publish_blocker", return_value=""),
            patch("apps.publisher.engine.download_to_path"),
            patch("apps.publisher.tasks.set_youtube_thumbnail") as task,
        ):
            PublishEngine()._publish_platform_post(self.pp)
        self.pp.refresh_from_db()
        return task

    def test_a_failed_thumbnail_is_surfaced_not_swallowed(self):
        provider = _provider({"youtube_thumbnail": {"status": "failed", "error": "YouTube refused it."}})
        self._publish(provider)
        assert self.pp.status == PlatformPost.Status.PUBLISHED
        assert self.pp.publish_error.startswith(yv.THUMBNAIL_FAILED_PREFIX)
        assert "youtube_thumbnail" not in self.pp.platform_extra  # not merged as a setting
        thumb = yv.remote_state(self.pp)["thumbnail"]
        assert thumb["status"] == "failed"
        assert thumb["asset_id"] == str(self.thumb.id)
        note = Notification.objects.get(user=self.user)
        assert note.title == "YouTube thumbnail not set"

    def test_a_set_thumbnail_is_recorded(self):
        self._publish(_provider({"youtube_thumbnail": {"status": "set"}}))
        assert self.pp.publish_error == ""
        assert yv.remote_state(self.pp)["thumbnail"]["status"] == "set"
        assert not Notification.objects.exists()

    def test_a_short_defers_its_thumbnail_until_processing(self):
        video = self._asset("short.mp4", "video", "video/mp4", width=1080, height=1920, duration=45)
        provider = _provider({"youtube_thumbnail": {"status": "pending"}})
        task = self._publish(provider, video=video)
        content = provider.publish_post.call_args.args[1]
        assert content.extra["defer_thumbnail"] is True
        assert yv.remote_state(self.pp)["thumbnail"]["status"] == "pending"
        task.assert_called_once_with(str(self.pp.id), str(self.thumb.id), 0, schedule=yv.DEFERRED_THUMBNAIL_BACKOFF[0])

    def test_a_landscape_video_sets_its_thumbnail_at_once(self):
        video = self._asset("long.mp4", "video", "video/mp4", width=3840, height=2160, duration=900)
        provider = _provider({"youtube_thumbnail": {"status": "set"}})
        self._publish(provider, video=video)
        assert "defer_thumbnail" not in provider.publish_post.call_args.args[1].extra

    def test_early_upload_records_the_thumbnail_too(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_extra = {**self.pp.platform_extra, "schedule_mode": "upload_now"}
        self.pp.save()
        provider = _provider({"youtube_thumbnail": {"status": "failed", "error": "No."}})
        with (
            self._patched(provider),
            patch("apps.publisher.engine.publish_blocker", return_value=""),
            patch("apps.publisher.engine.download_to_path"),
        ):
            assert PublishEngine().upload_for_publish_at(self.pp, timezone.now() + timedelta(days=1))
        self.pp.refresh_from_db()
        assert yv.remote_state(self.pp)["thumbnail"]["status"] == "failed"
        assert self.pp.publish_error.startswith(yv.THUMBNAIL_FAILED_PREFIX)


class DeferredThumbnailTests(_Base):
    def setUp(self):
        super().setUp()
        yv.record_remote(self.pp, thumbnail={"asset_id": str(self.thumb.id), "status": "pending"})

    def _run(self, provider, attempt=0):
        with (
            self._patched(provider),
            patch("apps.media_library.storage.download_to_path"),
            patch("apps.publisher.tasks.set_youtube_thumbnail") as task,
        ):
            outcome = yv.run_deferred_thumbnail(str(self.pp.id), str(self.thumb.id), attempt)
        self.pp.refresh_from_db()
        return outcome, task

    def test_waits_while_processing(self):
        provider = _provider()
        provider.video_processed.return_value = "processing"
        outcome, task = self._run(provider)
        assert outcome == "waiting"
        task.assert_called_once_with(str(self.pp.id), str(self.thumb.id), 1, schedule=yv.DEFERRED_THUMBNAIL_BACKOFF[1])
        provider.set_thumbnail.assert_not_called()

    def test_sets_once_processed(self):
        self.pp.publish_error = f"{yv.THUMBNAIL_FAILED_PREFIX} earlier"
        self.pp.save()
        provider = _provider()
        provider.video_processed.return_value = "succeeded"
        outcome, _ = self._run(provider)
        assert outcome == "set"
        provider.set_thumbnail.assert_called_once()
        assert provider.set_thumbnail.call_args.args[1] == "vid123"
        assert yv.remote_state(self.pp)["thumbnail"]["status"] == "set"
        assert self.pp.publish_error == ""

    def test_gives_up_after_the_last_wait(self):
        provider = _provider()
        provider.video_processed.return_value = "processing"
        outcome, task = self._run(provider, attempt=len(yv.DEFERRED_THUMBNAIL_BACKOFF) - 1)
        assert outcome == "gave_up"
        task.assert_not_called()
        assert self.pp.publish_error.startswith(yv.THUMBNAIL_FAILED_PREFIX)

    def test_quota_waits_for_the_reset(self):
        provider = _provider()
        provider.video_processed.side_effect = QuotaExceededError(
            "quota", resets_at=timezone.now() + timedelta(hours=3), platform="YouTube"
        )
        outcome, task = self._run(provider)
        assert outcome == "waiting"
        assert task.call_args.kwargs["schedule"] > 3 * 3600 - 5

    def test_refused_thumbnail_is_surfaced(self):
        provider = _provider()
        provider.video_processed.return_value = "succeeded"
        provider.set_thumbnail.side_effect = APIError("no", status_code=403, platform="YouTube")
        outcome, _ = self._run(provider)
        assert outcome == "failed"
        assert yv.remote_state(self.pp)["thumbnail"]["status"] == "failed"
        assert Notification.objects.filter(title="YouTube thumbnail not set").exists()

    def test_a_newer_thumbnail_supersedes_the_wait(self):
        newer = self._asset("newer.jpg", "image", "image/jpeg")
        yv.record_remote(self.pp, thumbnail={"asset_id": str(newer.id), "status": "set"})
        outcome, _ = self._run(_provider())
        assert outcome == "superseded"


# ---------------------------------------------------------------------------
# Push / unlist / delete
# ---------------------------------------------------------------------------


class PushChangesTests(_Base):
    def test_sends_what_brightbean_holds_and_records_it(self):
        provider = _provider()
        provider.update_video.return_value = {"changed": ["title", "category_id"], "not_updatable": []}
        with self._patched(provider), patch("apps.media_library.storage.download_to_path"):
            result = yv.push_changes(self.pp, user=self.user)
        token, video, desired = provider.update_video.call_args.args
        assert (token, video) == ("tok", "vid123")
        assert provider.update_video.call_args.kwargs == {"dry_run": False}
        assert desired == {
            "snippet": {
                "title": "GPD Win 5 review",
                "description": "Review",
                "tags": ["gpd", "win 5"],
                "categoryId": "28",
                "defaultLanguage": "en-GB",
            },
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
            "localizations": {"de": {"title": "Titel", "description": "B"}},
            "recordingDate": "2026-11-30T00:00:00Z",
            "hasPaidProductPlacement": False,
        }
        # First push of this thumbnail: it is sent.
        provider.set_thumbnail.assert_called_once()
        assert result.changed == ["title", "category_id", "thumbnail"]
        self.pp.refresh_from_db()
        state = yv.remote_state(self.pp)
        assert state["last_action"]["action"] == "push"
        assert state["last_action"]["changed"] == ["title", "category_id", "thumbnail"]
        assert state["last_action"]["by"] == self.user.email
        assert state["thumbnail"] == {**state["thumbnail"], "asset_id": str(self.thumb.id), "status": "set"}
        assert PublishLog.objects.filter(platform_post=self.pp, response_body__contains="YouTube push").exists()

        # A second push does not re-send an unchanged thumbnail.
        provider.reset_mock()
        provider.update_video.return_value = {"changed": [], "not_updatable": []}
        with self._patched(provider):
            result = yv.push_changes(self.pp)
        provider.set_thumbnail.assert_not_called()
        assert result.changed == []

    def test_title_and_description_follow_youtube_overrides(self):
        self.pp.platform_specific_title = "YouTube <title>"
        self.pp.platform_specific_caption = "YouTube description"
        desired = yv.desired_state(self.pp, include_privacy=True)
        assert desired["snippet"]["title"] == "YouTube title"
        assert desired["snippet"]["description"] == "YouTube description"

    def test_tags_fall_back_to_the_post_tags_like_the_upload(self):
        self.pp.platform_extra.pop("tags")
        assert yv.desired_state(self.pp, include_privacy=True)["snippet"]["tags"] == ["base"]

    def test_unset_settings_are_left_alone_on_youtube(self):
        self.pp.platform_extra = {"privacy_status": "public"}
        desired = yv.desired_state(self.pp, include_privacy=True)
        assert "categoryId" not in desired["snippet"]
        assert "defaultLanguage" not in desired["snippet"]
        assert desired["status"] == {"privacyStatus": "public"}
        assert desired["localizations"] == {}
        assert "recordingDate" not in desired and "hasPaidProductPlacement" not in desired

    def test_upload_now_video_keeps_youtube_privacy_until_published(self):
        when = timezone.now() + timedelta(days=1)
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_extra = {
            **self.pp.platform_extra,
            "schedule_mode": "upload_now",
            ypa.VIDEO_ID_KEY: "vid999",
            ypa.OWNER_KEY: str(self.pp.id),
            ypa.UPLOADED_FOR_KEY: youtube_publish_at(when),
        }
        self.pp.save()
        provider = _provider()
        with self._patched(provider), patch("apps.media_library.storage.download_to_path"):
            yv.push_changes(self.pp)
        _token, video, desired = provider.update_video.call_args.args
        assert video == "vid999"
        assert "privacyStatus" not in desired["status"]

    def test_dry_run_writes_nothing(self):
        provider = _provider()
        provider.update_video.return_value = {"changed": ["title"], "not_updatable": ["default_audio_language"]}
        with self._patched(provider):
            result = yv.push_changes(self.pp, dry_run=True)
        assert provider.update_video.call_args.kwargs == {"dry_run": True}
        provider.set_thumbnail.assert_not_called()
        assert result.changed == ["title", "thumbnail"]
        assert result.not_updatable == ["default_audio_language"]
        self.pp.refresh_from_db()
        assert yv.remote_state(self.pp) == {}
        assert not PublishLog.objects.exists()

    def test_youtube_failure_is_recorded_and_raised_as_a_sentence(self):
        provider = _provider()
        provider.update_video.side_effect = QuotaExceededError("quota", platform="YouTube")
        with self._patched(provider), self.assertRaises(yv.YouTubeVideoError) as ctx:
            yv.push_changes(self.pp, user=self.user)
        assert not ctx.exception.precondition
        self.pp.refresh_from_db()
        assert yv.remote_state(self.pp)["last_action"]["error"]
        assert PublishLog.objects.filter(platform_post=self.pp).exclude(error_message="").exists()

    def test_thumbnail_failure_after_the_update_says_what_was_sent(self):
        provider = _provider()
        provider.update_video.return_value = {"changed": ["title"], "not_updatable": []}
        provider.set_thumbnail.side_effect = APIError("no", status_code=400, platform="YouTube")
        with (
            self._patched(provider),
            patch("apps.media_library.storage.download_to_path"),
            self.assertRaises(yv.YouTubeVideoError) as ctx,
        ):
            yv.push_changes(self.pp)
        assert "title" in str(ctx.exception) and "JPEG or PNG" in str(ctx.exception)
        self.pp.refresh_from_db()
        assert yv.remote_state(self.pp)["thumbnail"]["status"] == "failed"

    def test_preconditions(self):
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.platform_post_id = ""
        with self.assertRaises(yv.YouTubeVideoError) as ctx:
            yv.push_changes(self.pp)
        assert ctx.exception.precondition
        self.pp.status = PlatformPost.Status.PUBLISHED
        self.pp.platform_post_id = "vid123"
        assert ypa._acquire(self.pp)
        try:
            with self.assertRaises(yv.YouTubeVideoError) as ctx:
                yv.push_changes(self.pp)
            assert "already talking to YouTube" in str(ctx.exception)
        finally:
            ypa._release(self.pp)


class UnlistAndDeleteTests(_Base):
    def test_unlist_changes_privacy_on_youtube_and_in_brightbean(self):
        provider = _provider()
        provider.update_video.return_value = {"changed": ["privacy_status"], "not_updatable": []}
        with self._patched(provider):
            yv.unlist_video(self.pp, user=self.user)
        assert provider.update_video.call_args.args[2] == {"status": {"privacyStatus": "unlisted"}}
        self.pp.refresh_from_db()
        assert self.pp.platform_extra["privacy_status"] == "unlisted"
        assert yv.remote_state(self.pp)["last_action"]["action"] == "unlist"

    def test_unlist_needs_a_published_video(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_extra = {
            **self.pp.platform_extra,
            ypa.VIDEO_ID_KEY: "vid123",
            ypa.OWNER_KEY: str(self.pp.id),
        }
        with self.assertRaises(yv.YouTubeVideoError):
            yv.unlist_video(self.pp)

    def test_delete_keeps_the_post_as_the_record(self):
        provider = _provider()
        with self._patched(provider):
            yv.delete_video(self.pp, user=self.user)
        provider.delete_video.assert_called_once_with("tok", "vid123")
        self.pp.refresh_from_db()
        assert yv.is_deleted(self.pp)
        assert self.pp.platform_post_id == "vid123"
        assert self.pp.permalink == ""
        assert self.pp.status == PlatformPost.Status.PUBLISHED
        with self.assertRaises(yv.YouTubeVideoError):
            yv.push_changes(self.pp)
        assert yv.studio_checklist(self.pp) == []

    def test_delete_refuses_a_scheduled_video(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_extra = {**self.pp.platform_extra, ypa.VIDEO_ID_KEY: "v", ypa.OWNER_KEY: str(self.pp.id)}
        with self.assertRaises(yv.YouTubeVideoError) as ctx:
            yv.delete_video(self.pp)
        assert ctx.exception.precondition

    def test_deleting_a_cancelled_early_upload_lets_the_post_upload_again(self):
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.platform_post_id = "vid777"
        self.pp.platform_extra = {
            "schedule_mode": "upload_now",
            ypa.VIDEO_ID_KEY: "vid777",
            ypa.OWNER_KEY: str(self.pp.id),
        }
        self.pp.save()
        provider = _provider()
        with self._patched(provider):
            yv.delete_video(self.pp)
        self.pp.refresh_from_db()
        assert ypa.early_upload(self.pp) is None
        assert self.pp.platform_post_id == ""
        assert not yv.is_deleted(self.pp)
        assert self.pp.platform_extra["schedule_mode"] == "upload_now"

    def test_a_copied_record_is_not_this_rows(self):
        self.pp.platform_extra["youtube_remote"] = {"platform_post": "someone-else", "deleted_at": "x"}
        assert yv.remote_state(self.pp) == {}
        assert not yv.is_deleted(self.pp)


# ---------------------------------------------------------------------------
# Checklist
# ---------------------------------------------------------------------------


class ChecklistTests(_Base):
    def _keys(self):
        return [item["key"] for item in yv.studio_checklist(self.pp)]

    def test_a_long_public_video(self):
        video = self._asset("long.mp4", "video", "video/mp4", width=3840, height=2160, duration=900)
        PostMedia.objects.create(post=self.post, media_asset=video, position=0)
        self.pp.first_comment_id = "Ugx-comment"
        assert self._keys() == [
            "dubs",
            "test_compare",
            "end_screen",
            "cards",
            "pin_comment",
            "age_restriction",
            "ad_breaks",
        ]
        items = {item["key"]: item for item in yv.studio_checklist(self.pp)}
        assert items["dubs"]["url"] == "https://studio.youtube.com/video/vid123/edit"
        assert items["pin_comment"]["url"] == "https://www.youtube.com/watch?v=vid123&lc=Ugx-comment"
        assert "Set the audio language first" in items["dubs"]["help"]

    def test_made_for_kids_hides_comments_cards_and_end_screens(self):
        self.pp.platform_extra["self_declared_made_for_kids"] = True
        assert self._keys() == ["dubs"]

    def test_a_short(self):
        video = self._asset("short.mp4", "video", "video/mp4", width=1080, height=1920, duration=40)
        PostMedia.objects.create(post=self.post, media_asset=video, position=0)
        assert self._keys() == ["dubs", "pin_comment", "age_restriction"]

    def test_premiere_only_before_publishing(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_extra = {
            **self.pp.platform_extra,
            ypa.VIDEO_ID_KEY: "vid123",
            ypa.OWNER_KEY: str(self.pp.id),
            ypa.UPLOADED_FOR_KEY: youtube_publish_at(timezone.now() + timedelta(days=1)),
        }
        keys = self._keys()
        assert "premiere" in keys
        test_compare = next(i for i in yv.studio_checklist(self.pp) if i["key"] == "test_compare")
        assert "once the video is public" in test_compare["help"]

    def test_no_video_no_checklist(self):
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.platform_post_id = ""
        assert yv.studio_checklist(self.pp) == []

    def test_likely_short(self):
        assert yv.likely_short(1080, 1920, 59)
        assert yv.likely_short(1080, 1080, 180)
        assert not yv.likely_short(1080, 1920, 181)
        assert not yv.likely_short(1920, 1080, 30)
        assert not yv.likely_short(None, None, None)


# ---------------------------------------------------------------------------
# Composer: the "YouTube video" panel
# ---------------------------------------------------------------------------


class VideoPanelViewTests(_Base):
    def _url(self, action):
        return reverse(
            "composer:youtube_video_action",
            kwargs={
                "workspace_id": self.workspace.id,
                "post_id": self.post.id,
                "platform_post_id": self.pp.id,
                "action": action,
            },
        )

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def _form(self, **extra):
        acc = self.account.id
        data = {
            "title": "GPD Win 5 review",
            "caption": "Review",
            f"yt_privacy_status_{acc}": "public",
            f"yt_tags_{acc}": "gpd, win 5",
            f"yt_thumbnail_asset_id_{acc}": str(self.thumb.id),
        }
        data.update(extra)
        return data

    def test_compose_page_shows_the_panel_and_checklist(self):
        url = reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        body = self.client.get(url).content.decode()
        assert f"yt-video-panel-{self.pp.id}" in body
        assert "Push changes to YouTube" in body
        assert "Finish in YouTube Studio" in body
        assert "https://studio.youtube.com/video/vid123/edit" in body

    def test_push_saves_the_form_as_youtube_overrides_and_pushes(self):
        provider = _provider()
        provider.update_video.return_value = {"changed": ["title"], "not_updatable": []}
        data = self._form(title="A better title", **{f"yt_tags_{self.account.id}": "new"})
        with self._patched(provider), patch("apps.media_library.storage.download_to_path"):
            response = self.client.post(self._url("push"), data=data)
        assert response.status_code == 200
        assert "Sent to YouTube: title, thumbnail." in response.content.decode()
        self.pp.refresh_from_db()
        self.post.refresh_from_db()
        assert self.pp.platform_specific_title == "A better title"
        assert self.post.title == "GPD Win 5 review"  # the shared field is untouched
        assert self.pp.platform_extra["tags"] == ["new"]
        assert provider.update_video.call_args.args[2]["snippet"]["title"] == "A better title"

    def test_compare_changes_nothing(self):
        provider = _provider()
        provider.update_video.return_value = {"changed": ["title"], "not_updatable": []}
        with self._patched(provider):
            response = self.client.post(self._url("compare"), data=self._form(title="Draft idea"))
        assert "Different on YouTube: title, thumbnail." in response.content.decode()
        assert provider.update_video.call_args.kwargs == {"dry_run": True}
        self.pp.refresh_from_db()
        assert self.pp.platform_specific_title is None

    def test_push_refuses_invalid_settings(self):
        acc = self.account.id
        data = self._form(**{f"yt_languages_present_{acc}": "1", f"yt_default_language_{acc}": "es-ES"})
        provider = _provider()
        with self._patched(provider):
            response = self.client.post(self._url("push"), data=data)
        assert "es-ES" in response.content.decode()
        provider.update_video.assert_not_called()

    def test_delete_needs_confirmation(self):
        provider = _provider()
        with self._patched(provider):
            response = self.client.post(self._url("delete"))
            assert "needs confirmation" in response.content.decode()
            provider.delete_video.assert_not_called()
            response = self.client.post(self._url("delete"), data={"confirm": "delete"})
        assert "deleted from YouTube" in response.content.decode()
        provider.delete_video.assert_called_once()

    def test_changing_the_video_needs_publish_directly(self):
        editor = User.objects.create_user(email="editor@example.com", password="x", tos_accepted_at=timezone.now())
        WorkspaceMembership.objects.create(
            user=editor, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.EDITOR
        )
        self.client.force_login(editor)
        provider = _provider()
        with self._patched(provider):
            assert self.client.post(self._url("push"), data=self._form()).status_code == 403
            assert self.client.post(self._url("compare"), data=self._form()).status_code == 200
        provider.update_video.assert_called_once()

    def test_unknown_action_is_404(self):
        assert self.client.post(self._url("explode")).status_code == 404
