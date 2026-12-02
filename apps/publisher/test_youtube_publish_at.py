"""YouTube "upload now, go public at the scheduled time" (schedule_mode=upload_now).

Every HTTP call is mocked: the provider is a MagicMock wherever the engine
would build a real one.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.composer.services import transition_platform_post
from apps.organizations.models import Organization
from apps.publisher import youtube_publish_at as ypa
from apps.publisher.engine import PublishEngine
from apps.publisher.models import PublishLog
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError
from providers.types import PublishResult
from providers.youtube import youtube_publish_at


def _provider(video_id="vid123"):
    provider = MagicMock()
    provider.publish_is_async = False
    provider.publish_post.return_value = PublishResult(
        platform_post_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}", extra={}
    )
    return provider


class YouTubePublishAtTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.org = Organization.objects.create(name="Org")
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
            platform_extra={"schedule_mode": "upload_now", "privacy_status": "public"},
        )

    def _uploaded(self, publish_at, *, status=PlatformPost.Status.SCHEDULED, scheduled_at=None):
        """Put the row in the state a successful early upload leaves behind."""
        self.pp.status = status
        self.pp.scheduled_at = scheduled_at if scheduled_at is not None else self.when
        self.pp.platform_post_id = "vid123"
        self.pp.platform_extra = {
            **self.pp.platform_extra,
            ypa.VIDEO_ID_KEY: "vid123",
            ypa.OWNER_KEY: str(self.pp.id),
            **({ypa.UPLOADED_FOR_KEY: youtube_publish_at(publish_at)} if publish_at else {}),
        }
        self.pp.save()

    def _sync(self, provider):
        with (
            patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")),
            patch("apps.publisher.engine.publish_blocker", return_value=""),
        ):
            return ypa.sync_publish_at(str(self.pp.id))


class EarlyUploadTest(YouTubePublishAtTestBase):
    def test_scheduling_enqueues_the_upload_task(self):
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.scheduled_at = None
        self.pp.save()

        with (
            patch("apps.composer.services.require_publishable"),
            patch("apps.publisher.tasks.sync_youtube_publish_at") as task,
            self.captureOnCommitCallbacks(execute=True),
        ):
            transition_platform_post(self.pp, "scheduled", scheduled_at=self.when)

        task.assert_called_once_with(str(self.pp.id))

    def test_upload_sends_publish_at_through_the_normal_publish_path(self):
        provider = _provider()

        self.assertEqual(self._sync(provider), "uploaded")

        content = provider.publish_post.call_args.args[1]
        self.assertEqual(content.extra["publish_at"], self.when)
        # Same payload as a normal publish otherwise: the post's settings ride along.
        self.assertEqual(content.extra["privacy_status"], "public")
        self.assertEqual(content.idempotency_key, f"brightbean-{self.pp.id}")

        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertEqual(self.pp.platform_post_id, "vid123")
        self.assertEqual(self.pp.permalink, "https://www.youtube.com/watch?v=vid123")
        self.assertEqual(self.pp.platform_extra[ypa.UPLOADED_FOR_KEY], youtube_publish_at(self.when))
        self.assertEqual(self.pp.platform_extra[ypa.VIDEO_ID_KEY], "vid123")
        self.assertEqual(self.pp.platform_extra["schedule_mode"], "upload_now")
        self.assertIsNone(self.pp.published_at)
        self.assertTrue(PublishLog.objects.filter(platform_post=self.pp).exists())

    def test_a_second_sync_never_uploads_again(self):
        provider = _provider()
        self._sync(provider)
        self.assertEqual(self._sync(provider), "noop")
        provider.publish_post.assert_called_once()

    def test_less_than_ten_minutes_ahead_takes_the_normal_flow(self):
        soon = timezone.now() + timedelta(minutes=5)
        self.pp.scheduled_at = soon
        self.pp.save()
        provider = _provider()

        self.assertEqual(self._sync(provider), "noop")
        provider.publish_post.assert_not_called()

        # ...and at the due time it is published (uploaded) the ordinary way.
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        with patch.object(PublishEngine, "_dispatch_to_provider", return_value={"success": True}) as dispatch:
            PublishEngine()._publish_platform_post(self.pp)
        dispatch.assert_called_once()

    def test_failed_upload_is_surfaced_and_left_scheduled(self):
        provider = _provider()
        provider.publish_post.side_effect = APIError("boom", status_code=500, platform="YouTube")

        with patch("apps.publisher.engine.PublishEngine._notify_publish_failed") as notify:
            self.assertEqual(self._sync(provider), "upload_failed")

        notify.assert_called_once()
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertTrue(self.pp.publish_error.startswith(ypa.EARLY_UPLOAD_FAILED_PREFIX))
        self.assertEqual(self.pp.platform_post_id, "")
        self.assertNotIn(ypa.VIDEO_ID_KEY, self.pp.platform_extra)
        self.assertEqual(self.pp.retry_count, 0)

    def test_sweep_enqueues_once_per_change(self):
        with patch("apps.publisher.tasks.sync_youtube_publish_at") as task:
            self.assertEqual(ypa.enqueue_pending_syncs(), 1)
            self.assertEqual(ypa.enqueue_pending_syncs(), 0)
        task.assert_called_once_with(str(self.pp.id))

    def test_a_clone_does_not_inherit_the_upload(self):
        self._uploaded(self.when)
        clone = PlatformPost.objects.create(
            post=Post.objects.create(workspace=self.workspace, caption="copy", scheduled_at=self.when),
            social_account=self.account,
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=self.when,
            platform_extra=dict(self.pp.platform_extra),
        )
        self.assertIsNone(ypa.early_upload(clone))
        self.assertEqual(ypa.pending_action(clone), "upload")


class DueTimeTest(YouTubePublishAtTestBase):
    def test_due_post_is_marked_published_without_uploading_and_gets_its_first_comment(self):
        past = (timezone.now() - timedelta(seconds=20)).replace(microsecond=0)
        self.post.scheduled_at = past
        self.post.save()
        self._uploaded(past, status=PlatformPost.Status.PUBLISHING, scheduled_at=past)
        engine = PublishEngine()

        with (
            patch.object(PublishEngine, "_dispatch_to_provider") as dispatch,
            patch("apps.publisher.engine._provider_and_access_token") as provider_for,
            patch("apps.publisher.engine._post_first_comment_task") as comment_task,
        ):
            result = engine._publish_platform_post(self.pp)
            self.pp.refresh_from_db()
            engine._maybe_schedule_first_comment(self.pp)
        self.pp.refresh_from_db()

        self.assertTrue(result["success"])
        dispatch.assert_not_called()
        provider_for.assert_not_called()  # YouTube flips it public itself
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(self.pp.published_at, past)
        self.assertEqual(self.pp.platform_post_id, "vid123")
        self.assertEqual(self.pp.permalink, "https://www.youtube.com/watch?v=vid123")
        comment_task.assert_called_once()
        self.assertEqual(self.pp.first_comment_status, PlatformPost.FirstCommentStatus.PENDING)

    def test_due_post_whose_youtube_time_was_cleared_is_made_public_now(self):
        # Cancelled (private, no publishAt), then re-scheduled too close to move it.
        self._uploaded(None, status=PlatformPost.Status.PUBLISHING, scheduled_at=timezone.now())
        provider = _provider()

        with patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            PublishEngine()._publish_platform_post(self.pp)

        provider.publish_post.assert_not_called()
        provider.update_video_status.assert_called_once_with("tok", "vid123", privacy_status="public", publish_at=None)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)

    def test_due_post_waits_for_an_upload_still_running(self):
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        cache.add(ypa._lock_key(self.pp.id), 1, 60)

        with patch.object(PublishEngine, "_dispatch_to_provider") as dispatch:
            PublishEngine()._publish_platform_post(self.pp)

        dispatch.assert_not_called()
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)
        self.assertEqual(self.pp.retry_count, 1)
        self.assertIsNotNone(self.pp.next_retry_at)

    def test_a_waiting_row_keeps_the_state_the_upload_wrote(self):
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        stale = PlatformPost.objects.select_related("social_account", "post").get(pk=self.pp.pk)
        cache.add(ypa._lock_key(self.pp.id), 1, 60)
        # The early upload finishes while the publisher holds its older copy.
        ypa.record_state(self.pp, video_id="vid123", publish_at=self.when, set_handle=True)

        PublishEngine()._publish_platform_post(stale)

        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra[ypa.VIDEO_ID_KEY], "vid123")
        self.assertEqual(self.pp.status, PlatformPost.Status.SCHEDULED)


class CancelAndRescheduleTest(YouTubePublishAtTestBase):
    def test_cancel_makes_the_video_private_and_keeps_its_id(self):
        self._uploaded(self.when)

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
        self.assertEqual(self.pp.status, PlatformPost.Status.DRAFT)
        self.assertNotIn(ypa.UPLOADED_FOR_KEY, self.pp.platform_extra)
        self.assertEqual(self.pp.platform_extra[ypa.VIDEO_ID_KEY], "vid123")

    def test_reschedule_moves_publish_at_without_uploading(self):
        self._uploaded(self.when)
        later = self.when + timedelta(hours=3)
        # Re-scheduling clears platform_post_id (transition_to); the video id survives.
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.save()
        self.pp.transition_to("scheduled")
        self.pp.scheduled_at = later
        self.pp.save()
        self.assertEqual(self.pp.platform_post_id, "")
        provider = _provider()

        self.assertEqual(self._sync(provider), "rescheduled")

        provider.publish_post.assert_not_called()
        provider.update_video_status.assert_called_once_with(
            "tok", "vid123", privacy_status="private", publish_at=later
        )
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra[ypa.UPLOADED_FOR_KEY], youtube_publish_at(later))
        self.assertEqual(self.pp.platform_post_id, "vid123")

    def test_a_video_already_live_is_never_made_private(self):
        past = timezone.now() - timedelta(hours=1)
        self._uploaded(past, status=PlatformPost.Status.FAILED)
        self.assertIsNone(ypa.pending_action(self.pp))


class WithoutScheduleModeTest(YouTubePublishAtTestBase):
    def setUp(self):
        super().setUp()
        self.pp.platform_extra = {"privacy_status": "public"}
        self.pp.save()

    def test_nothing_is_enqueued_or_uploaded_early(self):
        with patch("apps.publisher.tasks.sync_youtube_publish_at") as task:
            with self.captureOnCommitCallbacks(execute=True):
                ypa.request_sync([self.pp])
            self.assertEqual(ypa.enqueue_pending_syncs(), 0)
        task.assert_not_called()
        self.assertEqual(ypa.sync_publish_at(str(self.pp.id)), "noop")

    def test_due_time_publishes_exactly_as_before(self):
        # A publish_at typed into platform_extra by hand is not honoured either.
        self.pp.platform_extra = {"privacy_status": "public", "publish_at": self.when.isoformat()}
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        provider = _provider()

        with (
            patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")),
            patch("apps.publisher.engine.publish_blocker", return_value=""),
        ):
            PublishEngine()._publish_platform_post(self.pp)

        content = provider.publish_post.call_args.args[1]
        self.assertNotIn("publish_at", content.extra)
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(self.pp.platform_post_id, "vid123")
