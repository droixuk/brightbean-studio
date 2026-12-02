"""YouTube "unlisted until launch" (schedule_mode=upload_unlisted, DROIX).

Uploaded unlisted as soon as it is scheduled (link and embed work at once);
BrightBean itself makes it public at the scheduled time. Every HTTP call is
mocked: the provider is a MagicMock wherever the engine would build a real one.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.composer.services import transition_platform_post
from apps.notifications.models import Notification
from apps.organizations.models import Organization
from apps.publisher import youtube_publish_at as ypa
from apps.publisher import youtube_readback as rb
from apps.publisher.engine import MAX_RETRIES, PublishEngine
from apps.publisher.models import PublishLog
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, QuotaExceededError
from providers.types import PublishResult
from providers.youtube import YouTubeProvider, build_video_resource


def _provider(video_id="vid123", *, live_privacy="public"):
    provider = MagicMock()
    provider.publish_is_async = False
    provider.publish_post.return_value = PublishResult(
        platform_post_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}", extra={}
    )
    provider.get_video_status.return_value = {"privacyStatus": live_privacy}
    return provider


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email="unl@example.com", password="x", tos_accepted_at=timezone.now())
        self.org = Organization.objects.create(name="Org", default_timezone="Europe/London")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="youtube",
            account_platform_id="UC123",
            account_name="DROIX",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.when = (timezone.now() + timedelta(days=1)).replace(microsecond=0)
        self.post = Post.objects.create(
            workspace=self.workspace,
            author=self.user,
            title="GPD WIN Mini review",
            caption="Review",
            first_comment="Buy it here",
            scheduled_at=self.when,
        )
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.account,
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=self.when,
            platform_extra={"schedule_mode": "upload_unlisted", "privacy_status": "public"},
        )

    def _uploaded(self, *, status=PlatformPost.Status.SCHEDULED, scheduled_at=None, privacy="unlisted"):
        """The row as a successful unlisted early upload leaves it."""
        self.pp.status = status
        self.pp.scheduled_at = scheduled_at if scheduled_at is not None else self.when
        self.pp.save()
        ypa.record_state(
            self.pp, video_id="vid123", publish_at=None, set_handle=True, mode=ypa.UPLOAD_UNLISTED, privacy=privacy
        )
        self.pp.refresh_from_db()

    def _patched(self, provider):
        return patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok"))

    def _sync(self, provider):
        with self._patched(provider), patch("apps.publisher.engine.publish_blocker", return_value=""):
            return ypa.sync_publish_at(str(self.pp.id))


class UploadTests(_Base):
    def test_uploads_unlisted_without_a_publish_time(self):
        provider = _provider()
        self.assertEqual(self._sync(provider), "uploaded")

        content = provider.publish_post.call_args.args[1]
        self.assertEqual(content.extra["privacy_status"], "unlisted")
        self.assertNotIn("publish_at", content.extra)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertEqual(self.pp.platform_post_id, "vid123")
        self.assertEqual(self.pp.permalink, "https://www.youtube.com/watch?v=vid123")
        extra = self.pp.platform_extra
        self.assertEqual(extra[ypa.MODE_KEY], ypa.UPLOAD_UNLISTED)
        self.assertEqual(extra[ypa.PRIVACY_KEY], "unlisted")
        self.assertNotIn(ypa.UPLOADED_FOR_KEY, extra)
        self.assertEqual(extra["privacy_status"], "public")  # the post's own choice, for launch
        self.assertIn("unlisted", PublishLog.objects.get(platform_post=self.pp).response_body)
        # A second sync never uploads again.
        self.assertEqual(self._sync(provider), "noop")
        provider.publish_post.assert_called_once()

    def test_the_video_resource_is_unlisted(self):
        metadata, parts, _ = build_video_resource({"privacy_status": "unlisted"}, title="T", description="D")
        self.assertEqual(metadata["status"]["privacyStatus"], "unlisted")
        self.assertNotIn("publishAt", metadata["status"])

    def test_the_badge_says_brightbean_will_publish(self):
        self._uploaded()
        state = rb.video_state(self.pp)
        self.assertEqual(state["state"], "unlisted_until_launch")
        self.assertTrue(state["label"].startswith("Unlisted · public at "))
        self.assertTrue(state["label"].endswith("(BrightBean will publish)"))
        self.assertIn("hasn't been verified", state["detail"])
        self.assertEqual(state["published_by"], "brightbean")
        self.assertTrue(state["link_works"])
        self.assertEqual(state["chip_label"], "Unlisted")
        self.assertTrue(rb.phase({}, self.pp) == "scheduled")


class SweepNeverTouchesItTests(_Base):
    def test_scheduled_unlisted_video_is_left_alone(self):
        self._uploaded()
        self.assertIsNone(ypa.pending_action(self.pp))
        # Re-timed by a calendar drag: still nothing on YouTube.
        self.pp.scheduled_at = self.when + timedelta(hours=5)
        self.pp.save()
        self.assertIsNone(ypa.pending_action(self.pp))
        with patch("apps.publisher.youtube_publish_at._enqueue") as enqueue:
            self.assertEqual(ypa.enqueue_pending_syncs(), 0)
        enqueue.assert_not_called()
        provider = _provider()
        self.assertEqual(self._sync(provider), "noop")
        provider.update_video_status.assert_not_called()
        provider.publish_post.assert_not_called()

    def test_past_its_time_and_still_unlisted_is_left_to_the_publisher(self):
        self._uploaded(scheduled_at=timezone.now() - timedelta(minutes=2))
        self.assertIsNone(ypa.pending_action(self.pp))

    def test_the_mode_it_was_uploaded_under_wins(self):
        self._uploaded()
        self.pp.platform_extra = {**self.pp.platform_extra, "schedule_mode": "upload_now"}
        self.pp.save()
        self.assertIsNone(ypa.pending_action(self.pp))  # never given a publishAt


class CancelAndRescheduleTests(_Base):
    def test_cancel_makes_it_private_and_keeps_the_id_then_rescheduling_unlists_it(self):
        self._uploaded()
        with (
            patch("apps.publisher.tasks.sync_youtube_publish_at") as task,
            self.captureOnCommitCallbacks(execute=True),
        ):
            transition_platform_post(self.pp, "draft")
        task.assert_called_once_with(str(self.pp.id))

        provider = _provider()
        self.assertEqual(self._sync(provider), "made_private")
        provider.update_video_status.assert_called_once_with("tok", "vid123", privacy_status="private", publish_at=None)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra[ypa.PRIVACY_KEY], "private")
        self.assertEqual(self.pp.platform_extra[ypa.VIDEO_ID_KEY], "vid123")
        self.assertEqual(rb.video_state(self.pp)["state"], "private")
        self.assertEqual(self._sync(provider), "noop")

        # Scheduled again: unlisted again (the link works again), no new upload.
        self.pp.transition_to("scheduled")
        self.pp.scheduled_at = self.when + timedelta(days=1)
        self.pp.save()
        provider = _provider()
        self.assertEqual(self._sync(provider), "made_unlisted")
        provider.update_video_status.assert_called_once_with(
            "tok", "vid123", privacy_status="unlisted", publish_at=None
        )
        provider.publish_post.assert_not_called()
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra[ypa.PRIVACY_KEY], "unlisted")
        self.assertEqual(self.pp.platform_post_id, "vid123")

    def test_reschedule_only_moves_brightbeans_time(self):
        self._uploaded()
        # Re-scheduling clears platform_post_id (transition_to); the video id survives.
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.save()
        self.pp.transition_to("scheduled")
        self.pp.scheduled_at = self.when + timedelta(hours=3)
        self.pp.save()
        provider = _provider()
        self.assertEqual(self._sync(provider), "restored")
        provider.update_video_status.assert_not_called()
        provider.publish_post.assert_not_called()
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_post_id, "vid123")
        self.assertEqual(self.pp.platform_extra[ypa.MODE_KEY], ypa.UPLOAD_UNLISTED)
        self.assertNotIn(ypa.UPLOADED_FOR_KEY, self.pp.platform_extra)

    def test_a_failed_cancel_is_surfaced(self):
        self._uploaded()
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.save()
        provider = _provider()
        provider.update_video_status.side_effect = APIError("boom", status_code=500, platform="YouTube")
        self.assertEqual(self._sync(provider), "make_private_failed")
        self.pp.refresh_from_db()
        self.assertIn("still unlisted", self.pp.publish_error)
        self.assertTrue(Notification.objects.filter(user=self.user).exists())


class LaunchTests(_Base):
    def setUp(self):
        super().setUp()
        past = (timezone.now() - timedelta(seconds=20)).replace(microsecond=0)
        self.post.scheduled_at = past
        self.post.save()
        self._uploaded(status=PlatformPost.Status.PUBLISHING, scheduled_at=past)

    def test_due_time_makes_it_public_confirms_and_publishes(self):
        provider = _provider()
        engine = PublishEngine()
        with self._patched(provider), patch("apps.publisher.engine._post_first_comment_task") as comment_task:
            result = engine._publish_platform_post(self.pp)
            self.pp.refresh_from_db()
            engine._maybe_schedule_first_comment(self.pp)
        self.pp.refresh_from_db()

        self.assertTrue(result["success"])
        provider.publish_post.assert_not_called()
        provider.update_video_status.assert_called_once_with("tok", "vid123", privacy_status="public", publish_at=None)
        provider.get_video_status.assert_called_once_with("tok", "vid123")
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertIsNotNone(self.pp.published_at)
        self.assertEqual(self.pp.platform_post_id, "vid123")
        self.assertEqual(self.pp.platform_extra[ypa.PRIVACY_KEY], "public")
        comment_task.assert_called_once()
        self.assertEqual(self.pp.first_comment_status, PlatformPost.FirstCommentStatus.PENDING)

    def test_a_failed_flip_is_loud_and_retried_with_backoff(self):
        provider = _provider()
        provider.update_video_status.side_effect = APIError("boom", status_code=500, platform="YouTube")
        with self._patched(provider):
            PublishEngine()._publish_platform_post(self.pp)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertEqual(self.pp.retry_count, 1)
        self.assertGreater(self.pp.next_retry_at, timezone.now())
        self.assertTrue(self.pp.publish_error.startswith("The YouTube video is still unlisted"))
        note = Notification.objects.get(user=self.user)
        self.assertIn("still unlisted", note.title)
        self.assertEqual(note.data["video_url"], "https://www.youtube.com/watch?v=vid123")
        # The sweep leaves the waiting row alone: no revert to private, no publishAt.
        self.assertIsNone(ypa.pending_action(self.pp))
        self.assertEqual(rb.video_state(self.pp)["label"].split(" · ")[0], "Still unlisted")

        # The retry works: published, and no second "still unlisted" notification.
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        provider = _provider()
        with self._patched(provider):
            result = PublishEngine()._publish_platform_post(self.pp)
        self.assertTrue(result["success"])
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(self.pp.publish_error, "")
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 1)

    def test_youtube_not_confirming_counts_as_a_failure(self):
        provider = _provider(live_privacy="unlisted")
        with self._patched(provider):
            result = PublishEngine()._publish_platform_post(self.pp)
        self.assertFalse(result["success"])
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertIn("still unlisted", self.pp.publish_error)

    def test_retries_run_out_into_a_failure(self):
        provider = _provider()
        provider.update_video_status.side_effect = APIError("boom", status_code=500, platform="YouTube")
        self.pp.retry_count = MAX_RETRIES
        self.pp.save()
        with self._patched(provider):
            PublishEngine()._publish_platform_post(self.pp)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.FAILED)
        self.assertIn("still unlisted", self.pp.publish_error)
        self.assertTrue(Notification.objects.filter(user=self.user).exists())

    def test_a_spent_quota_retries_at_the_reset(self):
        resets_at = timezone.now() + timedelta(hours=4)
        provider = _provider()
        provider.update_video_status.side_effect = QuotaExceededError(
            "spent", resets_at=resets_at, quota_scope="data", platform="YouTube"
        )
        with self._patched(provider):
            PublishEngine()._publish_platform_post(self.pp)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertGreaterEqual(self.pp.next_retry_at, resets_at)
        self.assertIn("still unlisted", self.pp.publish_error)


class ProviderStatusTests(TestCase):
    @patch.object(YouTubeProvider, "_request")
    def test_going_public_keeps_every_other_writable_status_field(self, mock_request):
        current = {
            "privacyStatus": "unlisted",
            "uploadStatus": "processed",
            "license": "creativeCommon",
            "embeddable": False,
            "publicStatsViewable": False,
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": True,
        }
        get = MagicMock()
        get.json.return_value = {"items": [{"id": "vid123", "status": current}]}
        put = MagicMock()
        put.json.return_value = {"status": {**current, "privacyStatus": "public"}}
        mock_request.side_effect = [get, put]

        YouTubeProvider().update_video_status("tok", "vid123", privacy_status="public", publish_at=None)

        method, _url = mock_request.call_args.args
        body = mock_request.call_args.kwargs["json"]
        self.assertEqual(method, "PUT")
        self.assertEqual(mock_request.call_args.kwargs["params"], {"part": "status"})
        self.assertEqual(
            body["status"],
            {
                "privacyStatus": "public",
                "license": "creativeCommon",
                "embeddable": False,
                "publicStatsViewable": False,
                "selfDeclaredMadeForKids": False,
                "containsSyntheticMedia": True,
            },
        )


class SettingsTests(_Base):
    def test_api_and_composer_accept_the_mode(self):
        from apps.composer.youtube_settings import api_settings, updated_settings

        extra = updated_settings(self.account, {}, {"schedule_mode": "upload_unlisted"}, workspace=self.workspace)
        self.assertEqual(extra["schedule_mode"], "upload_unlisted")
        self.assertEqual(api_settings(extra)["schedule_mode"], "upload_unlisted")

    def test_compose_page_offers_both_options(self):
        from django.urls import reverse

        from apps.members.models import OrgMembership, WorkspaceMembership

        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.client.force_login(self.user)
        body = self.client.get(
            reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        ).content.decode()
        self.assertIn("Unlisted until launch", body)
        self.assertIn("Private, YouTube publishes", body)
        self.assertIn("isn't verified", body)
