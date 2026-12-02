"""YouTube follow-ups (DROIX): caption tracks and playlists after the video exists.

No HTTP leaves the process: the provider is a MagicMock wherever the code would
build a real one (``apps.publisher.engine._provider_and_access_token``).
"""

import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from background_task.models import Task
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.common.quota import credential_key, quota_blocked_until, trip_quota_block
from apps.composer.models import PlatformPost, Post
from apps.notifications.models import Notification
from apps.organizations.models import Organization
from apps.publisher import youtube_followups as yf
from apps.publisher import youtube_publish_at as ypa
from apps.publisher.engine import PublishEngine, _resolve_publish_credentials
from apps.publisher.models import YouTubeCaptionTrack, YouTubePlaylistItem
from apps.publisher.youtube_languages import InvalidYouTubeLanguageError, normalize_youtube_language
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, QuotaExceededError
from providers.types import PublishResult
from providers.youtube import youtube_publish_at

_REAL_ENQUEUE = yf.enqueue

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHallo\n"
SRT_V2 = b"1\n00:00:01,000 --> 00:00:02,000\nHallo Welt\n"


def _srt(content=SRT, name="de.srt"):
    return SimpleUploadedFile(name, content, content_type="application/x-subrip")


def _provider():
    provider = MagicMock()
    provider.upload_caption.return_value = {"id": "cap-1"}
    provider.update_caption.return_value = {"id": "cap-1"}
    provider.list_captions.return_value = []
    provider.find_playlist_item.return_value = None
    provider.add_to_playlist.return_value = "PLI-1"
    provider.list_playlists.return_value = [{"id": "PLreviews", "title": "Reviews", "privacy_status": "public"}]
    return provider


def _api_error(status, reason="", message="Nope"):
    body = {"error": {"code": status, "message": message, "errors": [{"reason": reason}] if reason else []}}
    return APIError(f"YouTube API error {status}", status_code=status, platform="YouTube", raw_response=body)


class FollowupTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self._media = tempfile.mkdtemp()
        media_override = override_settings(MEDIA_ROOT=self._media)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self._media, True)

        self.user = User.objects.create_user(
            email="author@example.com", password="pw", name="Author", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="youtube",
            account_platform_id="UC123",
            account_name="DROIX",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.post = Post.objects.create(workspace=self.workspace, author=self.user, title="Review", caption="Review")
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="vid123",
            published_at=timezone.now(),
        )
        self.provider = _provider()
        provider_patch = patch("apps.publisher.engine._provider_and_access_token", return_value=(self.provider, "tok"))
        self.provider_factory = provider_patch.start()
        self.addCleanup(provider_patch.stop)
        enqueue_patch = patch.object(yf, "enqueue")
        self.enqueue = enqueue_patch.start()
        self.addCleanup(enqueue_patch.stop)

    def _attach(self, content=SRT, language="de", name=""):
        track, outcome = yf.attach_caption(self.pp, uploaded_file=_srt(content), language=language, name=name)
        return track, outcome

    def _run(self):
        return yf.process_followups(str(self.pp.id))

    def _track(self, language="de"):
        return YouTubeCaptionTrack.objects.get(platform_post=self.pp, language=language)


# ---------------------------------------------------------------------------
# Languages
# ---------------------------------------------------------------------------


class LanguageTest(TestCase):
    def test_youtube_ids_are_accepted_and_canonicalised(self):
        self.assertEqual(normalize_youtube_language("es"), "es")
        self.assertEqual(normalize_youtube_language("EN_gb"), "en-GB")
        self.assertEqual(normalize_youtube_language(" zh-cn "), "zh-CN")
        self.assertEqual(normalize_youtube_language("es-419"), "es-419")

    def test_bcp47_tags_youtube_does_not_use_are_refused_with_the_id_to_use(self):
        for tag, suggestion in (("es-ES", "es"), ("pt-BR", "pt"), ("zh-Hans", "zh-CN"), ("he", "iw"), ("de-AT", "de")):
            with self.subTest(tag=tag), self.assertRaises(InvalidYouTubeLanguageError) as ctx:
                normalize_youtube_language(tag)
            self.assertIn(f"Use '{suggestion}'", str(ctx.exception))

    def test_unknown_and_empty(self):
        with self.assertRaises(InvalidYouTubeLanguageError):
            normalize_youtube_language("xx-YY")
        with self.assertRaises(InvalidYouTubeLanguageError):
            normalize_youtube_language("")


# ---------------------------------------------------------------------------
# Captions: insert, update, idempotency
# ---------------------------------------------------------------------------


class CaptionUploadTest(FollowupTestBase):
    def test_attach_validates_language_and_file(self):
        with self.assertRaisesMessage(yf.FollowupError, "Use 'es'"):
            yf.attach_caption(self.pp, uploaded_file=_srt(), language="es-ES")
        with self.assertRaisesMessage(yf.FollowupError, ".srt or .vtt"):
            yf.attach_caption(self.pp, uploaded_file=_srt(name="de.txt"), language="de")
        with self.assertRaisesMessage(yf.FollowupError, "required"):
            yf.attach_caption(self.pp, uploaded_file=None, language="de")
        self.assertFalse(YouTubeCaptionTrack.objects.exists())

    def test_insert_uploads_the_file_and_records_the_caption_id(self):
        track, outcome = self._attach()
        self.assertEqual(outcome, "created")
        self.assertTrue(track.file.name.startswith(f"youtube_captions/{self.pp.id}/de-"))
        self.assertTrue(track.file.name.endswith(".srt"))
        self.assertEqual(track.original_filename, "de.srt")

        self._run()

        self.provider.upload_caption.assert_called_once_with(
            "tok", "vid123", language="de", name="", content=SRT, filename=track.file.name
        )
        track.refresh_from_db()
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.UPLOADED)
        self.assertEqual(track.youtube_caption_id, "cap-1")
        self.assertEqual(track.youtube_video_id, "vid123")
        self.assertIsNotNone(track.uploaded_at)
        self.assertEqual(track.error, "")

    def test_a_second_run_never_uploads_again(self):
        self._attach()
        self._run()
        self.assertEqual(self._run(), "nothing_due")
        self.provider.upload_caption.assert_called_once()

    def test_replacing_an_uploaded_track_is_an_update_not_a_second_insert(self):
        self._attach()
        self._run()

        track, outcome = self._attach(SRT_V2)
        self.assertEqual(outcome, "replaced")
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.PENDING)
        self._run()

        self.provider.upload_caption.assert_called_once()
        self.provider.update_caption.assert_called_once()
        args, kwargs = self.provider.update_caption.call_args
        self.assertEqual(args, ("tok", "cap-1"))
        self.assertEqual(kwargs["content"], SRT_V2)
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.UPLOADED)
        self.assertEqual(YouTubeCaptionTrack.objects.count(), 1)

    def test_identical_reupload_changes_nothing(self):
        self._attach()
        self._run()
        _track, outcome = self._attach()
        self.assertEqual(outcome, "unchanged")
        self._run()
        self.provider.update_caption.assert_not_called()
        self.provider.upload_caption.assert_called_once()

    def test_update_of_a_track_deleted_on_youtube_inserts_it_again(self):
        self._attach()
        self._run()
        self._attach(SRT_V2)
        self.provider.update_caption.side_effect = _api_error(404, "captionNotFound")
        self.provider.upload_caption.return_value = {"id": "cap-2"}

        self._run()

        self.assertEqual(self.provider.upload_caption.call_count, 2)
        self.assertEqual(self._track().youtube_caption_id, "cap-2")
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.UPLOADED)

    def test_tracks_wait_for_the_video(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_post_id = ""
        self.pp.save()
        self._attach()

        self.assertEqual(self._run(), "no_video")

        self.provider_factory.assert_not_called()
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.PENDING)
        self.assertTrue(yf.serialize_caption(self._track(), video_exists=False)["waiting_for_video"])

    def test_upload_now_video_counts_as_existing(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_post_id = "vid-early"
        self.pp.platform_extra = {ypa.VIDEO_ID_KEY: "vid-early", ypa.OWNER_KEY: str(self.pp.id)}
        self.pp.save()
        self._attach()

        self._run()

        self.assertEqual(self.provider.upload_caption.call_args.args[1], "vid-early")


class CaptionRetryTest(FollowupTestBase):
    def test_unknown_outcome_looks_the_track_up_before_inserting_again(self):
        self._attach()
        self.provider.upload_caption.side_effect = _api_error(503, "backendError")
        self._run()

        track = self._track()
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.PENDING)
        self.assertTrue(track.needs_reconcile)
        self.assertEqual(track.attempts, 1)
        self.assertIn("Retrying at", track.error)
        self.assertGreater(track.next_attempt_at, timezone.now())

        # The lost insert did land.
        self.provider.list_captions.return_value = [
            {"id": "cap-asr", "snippet": {"language": "de", "name": "", "trackKind": "asr"}},
            {"id": "cap-landed", "snippet": {"language": "de", "name": "", "trackKind": "standard"}},
        ]
        YouTubeCaptionTrack.objects.filter(pk=track.pk).update(next_attempt_at=None)
        self._run()

        self.provider.list_captions.assert_called_once_with("tok", "vid123")
        self.assertEqual(self.provider.upload_caption.call_count, 1)
        self.provider.update_caption.assert_not_called()
        track.refresh_from_db()
        self.assertEqual(track.youtube_caption_id, "cap-landed")
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.UPLOADED)
        self.assertFalse(track.needs_reconcile)

    def test_unknown_outcome_not_found_on_youtube_is_inserted(self):
        self._attach()
        self.provider.upload_caption.side_effect = [TimeoutError("read timed out"), {"id": "cap-2"}]
        self._run()
        YouTubeCaptionTrack.objects.update(next_attempt_at=None)
        self._run()

        self.provider.list_captions.assert_called_once()
        self.assertEqual(self.provider.upload_caption.call_count, 2)
        self.assertEqual(self._track().youtube_caption_id, "cap-2")

    def test_file_replaced_after_a_lost_insert_is_sent_as_an_update(self):
        self._attach()
        self.provider.upload_caption.side_effect = _api_error(500)
        self._run()
        self._attach(SRT_V2)  # replaced while the outcome was unknown
        self.provider.list_captions.return_value = [{"id": "cap-old", "snippet": {"language": "de", "name": ""}}]

        self._run()

        self.provider.update_caption.assert_called_once()
        self.assertEqual(self.provider.update_caption.call_args.args[1], "cap-old")
        self.assertEqual(self.provider.update_caption.call_args.kwargs["content"], SRT_V2)
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.UPLOADED)

    def test_clean_rejection_fails_once_and_tells_the_author(self):
        self._attach()
        self.provider.upload_caption.side_effect = _api_error(400, "invalidValue", "The caption track is invalid.")

        self._run()

        track = self._track()
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.FAILED)
        self.assertFalse(track.needs_reconcile)
        self.assertIn("The caption track is invalid.", track.error)
        self.assertNotIn('{"', track.error)
        note = Notification.objects.get(user=self.user)
        self.assertIn("German caption track", note.title)
        self.assertIn("The caption track is invalid.", note.body)
        # Failed rows are not retried on their own.
        self._run()
        self.provider.upload_caption.assert_called_once()

    def test_retries_stop_after_max_attempts(self):
        self._attach()
        self.provider.upload_caption.side_effect = _api_error(500)
        for _ in range(yf.MAX_ATTEMPTS):
            YouTubeCaptionTrack.objects.update(next_attempt_at=None)
            # Each retry first looks for the lost insert.
            self._run()

        track = self._track()
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.FAILED)
        self.assertEqual(track.attempts, yf.MAX_ATTEMPTS)
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 1)

    def test_backoff_reschedules_the_task(self):
        self._attach()
        self.provider.upload_caption.side_effect = _api_error(502)
        self.enqueue.reset_mock()

        self._run()

        run_at = self.enqueue.call_args.args[1]
        self.assertAlmostEqual((run_at - timezone.now()).total_seconds(), yf.RETRY_BACKOFF[0], delta=5)

    def test_stale_uploading_row_is_recovered_and_reconciled(self):
        track, _ = self._attach()
        YouTubeCaptionTrack.objects.filter(pk=track.pk).update(
            status=YouTubeCaptionTrack.Status.UPLOADING, updated_at=timezone.now() - timedelta(hours=1)
        )

        self._run()

        self.provider.list_captions.assert_called_once()
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.UPLOADED)

    def test_a_track_mid_upload_cannot_be_replaced_or_removed(self):
        track, _ = self._attach()
        YouTubeCaptionTrack.objects.filter(pk=track.pk).update(status=YouTubeCaptionTrack.Status.UPLOADING)
        with self.assertRaises(yf.FollowupBusyError):
            self._attach(SRT_V2)
        with self.assertRaises(yf.FollowupBusyError):
            yf.remove_caption(track)


class QuotaTest(FollowupTestBase):
    def _quota_error(self, resets_at):
        return QuotaExceededError("YouTube daily quota exhausted (data quota)", resets_at=resets_at, quota_scope="data")

    def test_quota_exhaustion_waits_for_the_reset_and_costs_no_attempt(self):
        resets_at = (timezone.now() + timedelta(hours=9)).replace(microsecond=0)
        self._attach(language="de")
        self._attach(SRT_V2, language="fr")
        self.provider.upload_caption.side_effect = self._quota_error(resets_at)
        self.enqueue.reset_mock()

        self.assertIn("quota_exhausted", self._run())

        # Stopped after the first refusal: the second track was never tried.
        self.provider.upload_caption.assert_called_once()
        for track in YouTubeCaptionTrack.objects.all():
            self.assertEqual(track.status, YouTubeCaptionTrack.Status.PENDING)
            self.assertEqual(track.attempts, 0)
            self.assertEqual(track.next_attempt_at, resets_at)
            self.assertIn("daily API quota", track.error)
        self.assertFalse(Notification.objects.exists())
        # The shared breaker now knows, so the inbox and analytics stand down too.
        key = credential_key(_resolve_publish_credentials(self.account))
        self.assertEqual(quota_blocked_until("youtube", key, "data"), resets_at)
        self.assertEqual(self.enqueue.call_args.args[1], resets_at)

    def test_a_tripped_breaker_spends_nothing(self):
        until = timezone.now() + timedelta(hours=3)
        trip_quota_block("youtube", credential_key(_resolve_publish_credentials(self.account)), "data", until=until)
        self._attach()
        yf.set_playlists(self.pp, ["PLreviews"])

        self.assertEqual(self._run(), "quota_blocked")

        self.provider_factory.assert_not_called()
        self.assertEqual(self._track().next_attempt_at, until)
        self.assertEqual(YouTubePlaylistItem.objects.get().next_attempt_at, until)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


class CaptionDeleteTest(FollowupTestBase):
    def test_a_track_never_sent_is_removed_at_once(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_post_id = ""
        self.pp.save()
        track, _ = self._attach()
        path = track.file.path

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(yf.remove_caption(track), "deleted")

        self.assertFalse(YouTubeCaptionTrack.objects.exists())
        self.assertFalse(os.path.exists(path))
        self.provider.delete_caption.assert_not_called()

    def test_an_uploaded_track_is_deleted_on_youtube_first(self):
        track, _ = self._attach()
        self._run()
        path = self._track().file.path

        self.assertEqual(yf.remove_caption(self._track()), "deleting")
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.DELETING)
        self._run()

        self.provider.delete_caption.assert_called_once_with("tok", "cap-1")
        self.assertFalse(YouTubeCaptionTrack.objects.exists())
        self.assertFalse(os.path.exists(path))

    def test_already_gone_on_youtube_counts_as_deleted(self):
        self._attach()
        self._run()
        yf.remove_caption(self._track())
        self.provider.delete_caption.side_effect = _api_error(404, "captionNotFound")

        self._run()

        self.assertFalse(YouTubeCaptionTrack.objects.exists())

    def test_failed_delete_retries_then_fails_visibly(self):
        self._attach()
        self._run()
        yf.remove_caption(self._track())
        self.provider.delete_caption.side_effect = _api_error(500)

        self._run()
        track = self._track()
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.DELETING)
        self.assertEqual(track.attempts, 1)

        self.provider.delete_caption.side_effect = _api_error(403, "forbidden", "Not allowed.")
        YouTubeCaptionTrack.objects.update(next_attempt_at=None)
        self._run()
        track.refresh_from_db()
        self.assertEqual(track.status, YouTubeCaptionTrack.Status.FAILED)
        self.assertIn("removal of the German caption track", track.error)
        self.assertTrue(Notification.objects.filter(title__contains="removal").exists())
        # Removing it again queues another delete.
        self.assertEqual(yf.remove_caption(track), "deleting")

    def test_reattached_before_the_delete_ran_is_updated_in_place(self):
        self._attach()
        self._run()
        yf.remove_caption(self._track())
        _track, outcome = self._attach(SRT_V2)
        self.assertEqual(outcome, "replaced")
        self.provider.upload_caption.return_value = {"id": "cap-new"}

        self._run()

        self.provider.update_caption.assert_called_once()  # pending with a known id: replaced in place
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.UPLOADED)


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


class PlaylistTest(FollowupTestBase):
    def test_adds_the_video_after_checking_it_is_not_there(self):
        yf.set_playlists(self.pp, ["PLreviews", "PLhandhelds"])

        self._run()

        self.assertEqual(self.provider.find_playlist_item.call_count, 2)
        self.provider.add_to_playlist.assert_any_call("tok", "PLreviews", "vid123")
        self.provider.add_to_playlist.assert_any_call("tok", "PLhandhelds", "vid123")
        for item in YouTubePlaylistItem.objects.all():
            self.assertEqual(item.status, YouTubePlaylistItem.Status.ADDED)
            self.assertEqual(item.youtube_playlist_item_id, "PLI-1")
        self.assertEqual(self.pp.platform_extra["playlist_ids"], ["PLreviews", "PLhandhelds"])

    def test_already_in_the_playlist_is_not_added_twice(self):
        yf.set_playlists(self.pp, ["PLreviews"])
        self.provider.find_playlist_item.return_value = "PLI-existing"

        self._run()

        self.provider.add_to_playlist.assert_not_called()
        self.assertEqual(YouTubePlaylistItem.objects.get().youtube_playlist_item_id, "PLI-existing")

    def test_retry_after_an_unknown_outcome_never_adds_twice(self):
        yf.set_playlists(self.pp, ["PLreviews"])
        self.provider.add_to_playlist.side_effect = _api_error(500)
        self._run()
        item = YouTubePlaylistItem.objects.get()
        self.assertEqual(item.status, YouTubePlaylistItem.Status.PENDING)
        self.assertEqual(item.attempts, 1)

        # It had landed after all.
        self.provider.find_playlist_item.return_value = "PLI-landed"
        YouTubePlaylistItem.objects.update(next_attempt_at=None)
        self._run()

        self.provider.add_to_playlist.assert_called_once()
        item.refresh_from_db()
        self.assertEqual(item.status, YouTubePlaylistItem.Status.ADDED)
        self.assertEqual(item.youtube_playlist_item_id, "PLI-landed")
        self.assertEqual(self._run(), "nothing_due")

    def test_a_deleted_playlist_fails_with_a_readable_message(self):
        yf.set_playlists(self.pp, ["PLgone"])
        self.provider.find_playlist_item.side_effect = _api_error(
            404, "playlistNotFound", "The playlist identified with the request's playlistId parameter cannot be found."
        )

        self._run()

        item = YouTubePlaylistItem.objects.get()
        self.assertEqual(item.status, YouTubePlaylistItem.Status.FAILED)
        self.assertIn("playlist 'PLgone'", item.error)
        self.assertIn("cannot be found", item.error)
        self.assertTrue(Notification.objects.filter(user=self.user, title__contains="playlist").exists())

    def test_setting_again_retries_failed_and_drops_unwanted(self):
        yf.set_playlists(self.pp, ["PLa", "PLb"])
        YouTubePlaylistItem.objects.filter(playlist_id="PLa").update(
            status=YouTubePlaylistItem.Status.FAILED, error="x", attempts=5
        )

        yf.set_playlists(self.pp, ["PLa"])

        item = YouTubePlaylistItem.objects.get()
        self.assertEqual(item.playlist_id, "PLa")
        self.assertEqual(item.status, YouTubePlaylistItem.Status.PENDING)
        self.assertEqual(item.attempts, 0)
        yf.set_playlists(self.pp, [])
        self.assertFalse(YouTubePlaylistItem.objects.exists())
        self.pp.refresh_from_db()
        self.assertNotIn("playlist_ids", self.pp.platform_extra)

    def test_invalid_ids_are_refused(self):
        for bad in (["has space"], ["x" * 65], "not-a-list-but-string,ok", [""]):
            with self.subTest(bad=bad):
                if isinstance(bad, str):
                    self.assertEqual(yf.clean_playlist_ids(bad), ["not-a-list-but-string", "ok"])
                    continue
                with self.assertRaises(yf.FollowupError):
                    yf.set_playlists(self.pp, bad)
        with self.assertRaises(yf.FollowupError):
            yf.set_playlists(self.pp, [f"PL{i}" for i in range(yf.MAX_PLAYLISTS_PER_POST + 1)])

    def test_platform_extra_playlist_ids_is_an_input_too(self):
        self.pp.platform_extra = {"playlist_ids": ["PLfromapi"]}
        self.pp.save()

        self._run()

        item = YouTubePlaylistItem.objects.get()
        self.assertEqual(item.playlist_id, "PLfromapi")
        self.assertEqual(item.status, YouTubePlaylistItem.Status.ADDED)

    def test_titles_come_from_the_cached_channel_list(self):
        yf.channel_playlists(self.account)
        yf.set_playlists(self.pp, ["PLreviews"])
        self.assertEqual(YouTubePlaylistItem.objects.get().playlist_title, "Reviews")


class ChannelPlaylistsTest(FollowupTestBase):
    def test_cached_for_an_hour_and_refreshable(self):
        first = yf.channel_playlists(self.account)
        second = yf.channel_playlists(self.account)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["playlists"], first["playlists"])
        self.provider.list_playlists.assert_called_once()

        yf.channel_playlists(self.account, refresh=True)
        self.assertEqual(self.provider.list_playlists.call_count, 2)

    def test_quota_blocked_serves_the_cache_or_says_why(self):
        trip_quota_block(
            "youtube",
            credential_key(_resolve_publish_credentials(self.account)),
            "data",
            until=timezone.now() + timedelta(hours=2),
        )
        with self.assertRaisesMessage(yf.FollowupUnavailableError, "daily API quota"):
            yf.channel_playlists(self.account)
        self.provider.list_playlists.assert_not_called()

    def test_provider_failure_without_cache(self):
        self.provider.list_playlists.side_effect = _api_error(401)
        with self.assertRaisesMessage(yf.FollowupUnavailableError, "Reconnect"):
            yf.channel_playlists(self.account)


# ---------------------------------------------------------------------------
# Triggers: both upload paths, late attachments
# ---------------------------------------------------------------------------


class TriggerTest(FollowupTestBase):
    def setUp(self):
        super().setUp()
        self.pp.status = PlatformPost.Status.SCHEDULED
        self.pp.platform_post_id = ""
        self.pp.published_at = None
        self.pp.save()

    def test_attaching_before_the_video_exists_enqueues_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            self._attach()
            yf.set_playlists(self.pp, ["PLreviews"])
        self.enqueue.assert_not_called()

    def test_normal_publish_enqueues_the_followups(self):
        self._attach()
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        result = {"success": True, "platform_post_id": "vid-new", "url": "https://www.youtube.com/watch?v=vid-new"}

        with (
            patch.object(PublishEngine, "_dispatch_to_provider", return_value=result),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PublishEngine()._publish_platform_post(self.pp)

        self.enqueue.assert_called_once_with(str(self.pp.id))
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(yf.youtube_video_id(self.pp), "vid-new")

    def test_publish_with_nothing_to_follow_up_enqueues_nothing(self):
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        with (
            patch.object(
                PublishEngine, "_dispatch_to_provider", return_value={"success": True, "platform_post_id": "v"}
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            PublishEngine()._publish_platform_post(self.pp)
        self.enqueue.assert_not_called()

    def test_a_failing_followup_request_never_breaks_the_publish(self):
        self._attach()
        self.pp.status = PlatformPost.Status.PUBLISHING
        self.pp.save()
        with (
            patch.object(
                PublishEngine, "_dispatch_to_provider", return_value={"success": True, "platform_post_id": "v"}
            ),
            patch.object(yf, "has_pending_work", side_effect=RuntimeError("boom")),
        ):
            result = PublishEngine()._publish_platform_post(self.pp)
        self.assertTrue(result["success"])
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.status, PlatformPost.Status.PUBLISHED)
        self.assertEqual(self.pp.retry_count, 0)

    def test_early_upload_enqueues_the_followups(self):
        when = timezone.now() + timedelta(days=1)
        self.pp.scheduled_at = when
        self.pp.platform_extra = {"schedule_mode": "upload_now", "playlist_ids": ["PLreviews"]}
        self.pp.save()
        early = MagicMock()
        early.publish_post.return_value = PublishResult(platform_post_id="vid-early", url="u", extra={})
        early.publish_is_async = False

        with (
            patch("apps.publisher.engine._provider_and_access_token", return_value=(early, "tok")),
            patch("apps.publisher.engine.publish_blocker", return_value=""),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(ypa.sync_publish_at(str(self.pp.id)), "uploaded")

        self.enqueue.assert_called_once_with(str(self.pp.id))
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra[ypa.UPLOADED_FOR_KEY], youtube_publish_at(when))
        # ...and the task then sends them to the still-private video.
        yf.process_followups(str(self.pp.id))
        self.provider.add_to_playlist.assert_called_once_with("tok", "PLreviews", "vid-early")

    def test_late_attachment_enqueues_straight_away(self):
        self.pp.status = PlatformPost.Status.PUBLISHED
        self.pp.platform_post_id = "vid123"
        self.pp.save()

        with self.captureOnCommitCallbacks(execute=True):
            self._attach()
        self.enqueue.assert_called_once_with(str(self.pp.id))

        self.enqueue.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            yf.set_playlists(self.pp, ["PLreviews"])
        self.enqueue.assert_called_once_with(str(self.pp.id))


class TaskQueueTest(FollowupTestBase):
    def test_enqueue_keeps_one_queued_task_per_row(self):
        _REAL_ENQUEUE(self.pp.id)
        _REAL_ENQUEUE(self.pp.id, timezone.now() + timedelta(minutes=5))

        tasks = Task.objects.filter(task_name="apps.publisher.youtube_followups.youtube_followups_task")
        self.assertEqual(tasks.count(), 1)
        self.assertGreater(tasks.get().run_at, timezone.now() + timedelta(minutes=4))

    def test_task_is_registered_and_runs_the_followups(self):
        from background_task.tasks import tasks

        self.assertIn("apps.publisher.youtube_followups.youtube_followups_task", tasks._tasks)
        self._attach()
        yf.youtube_followups_task.now(str(self.pp.id))
        self.assertEqual(self._track().status, YouTubeCaptionTrack.Status.UPLOADED)


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_migration_is_additive_and_applies_both_ways():
    from django.db.migrations.executor import MigrationExecutor

    tables = {"publisher_youtube_caption_track", "publisher_youtube_playlist_item"}
    assert tables <= set(connection.introspection.table_names())

    executor = MigrationExecutor(connection)
    executor.migrate([("publisher", "0002_initial")])
    assert not tables & set(connection.introspection.table_names())

    executor = MigrationExecutor(connection)
    executor.loader.build_graph()
    executor.migrate(executor.loader.graph.leaf_nodes())
    assert tables <= set(connection.introspection.table_names())


@pytest.mark.django_db
def test_no_missing_migrations():
    call_command("makemigrations", "--check", "--dry-run", verbosity=0)
