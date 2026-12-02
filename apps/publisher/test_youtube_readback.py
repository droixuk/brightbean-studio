"""Reading a YouTube post's video back from YouTube (DROIX): state, snapshot, cadence, screens.

Every provider is a MagicMock; nothing talks to YouTube.
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.models import ProviderQuotaBlock
from apps.common import quota
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.notifications.models import Notification
from apps.organizations.models import Organization
from apps.publisher import youtube_publish_at as ypa
from apps.publisher import youtube_readback as rb
from apps.publisher import youtube_video as yv
from apps.publisher.models import YouTubeVideoSnapshot
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, QuotaExceededError
from providers.youtube import youtube_publish_at


def _item(video_id, *, privacy="public", upload="processed", processing="succeeded", publish_at="", **extra):
    item = {
        "id": video_id,
        "snippet": {"title": f"Video {video_id}", "publishedAt": "2026-11-01T10:00:00Z"},
        "status": {"uploadStatus": upload, "privacyStatus": privacy},
        "contentDetails": {"duration": "PT10M", "definition": "hd", "licensedContent": False},
        "statistics": {"viewCount": "10", "likeCount": "2", "commentCount": "1"},
        "processingDetails": {"processingStatus": processing},
        "player": {"embedHtml": f'<iframe src="//www.youtube.com/embed/{video_id}"></iframe>'},
    }
    if publish_at:
        item["status"]["publishAt"] = publish_at
    item.update(extra)
    return item


def _provider(items=None, captions=None):
    provider = MagicMock()
    provider.credentials = {"client_id": "cid"}
    provider.get_videos_readback.side_effect = lambda token, ids: {
        v: (items or {})[v] for v in ids if v in (items or {})
    }
    provider.list_captions.return_value = captions or []
    return provider


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="yt-readback@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Org", default_timezone="Europe/London")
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
        self.post = Post.objects.create(workspace=self.workspace, author=self.user, title="GPD Win 5", caption="R")
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="vid1",
            permalink="https://www.youtube.com/watch?v=vid1",
            published_at=timezone.now() - timedelta(days=10),
            platform_extra={"privacy_status": "public"},
        )

    def _early(self, *, publish_at=None, video_id="early1", post=None):
        """A scheduled "upload now" row whose video is already up, private until ``publish_at``."""
        publish_at = publish_at or (timezone.now() + timedelta(days=2))
        post = post or Post.objects.create(workspace=self.workspace, author=self.user, title="Early", caption="E")
        pp = PlatformPost.objects.create(
            post=post,
            social_account=self.account,
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=publish_at,
            platform_extra={"schedule_mode": "upload_now", "privacy_status": "public"},
        )
        ypa.record_state(pp, video_id=video_id, publish_at=publish_at, set_handle=True)
        pp.refresh_from_db()
        return pp

    def _patched(self, provider):
        return patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok"))

    def _snapshot(self, pp, item, **fields):
        snap = rb.ensure_snapshot(pp)
        snap.data = rb.youtube_video_readback(item)
        snap.fetched_at = fields.pop("fetched_at", timezone.now())
        for key, value in fields.items():
            setattr(snap, key, value)
        snap.save()
        return snap


# ---------------------------------------------------------------------------
# The state badge
# ---------------------------------------------------------------------------


class VideoStateTests(_Base):
    def test_not_youtube_or_no_video_is_none(self):
        fb = SocialAccount.objects.create(
            workspace=self.workspace, platform="facebook", account_platform_id="fb", account_name="FB"
        )
        other = PlatformPost.objects.create(post=self.post, social_account=fb, status=PlatformPost.Status.PUBLISHED)
        assert rb.video_state(other) is None
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.platform_post_id = ""
        assert rb.video_state(self.pp) is None

    def test_published_without_a_read_uses_brightbeans_record(self):
        state = rb.video_state(self.pp)
        assert state["state"] == "public" and state["label"] == "Public" and state["live"] is False
        assert state["watch_url"] == "https://www.youtube.com/watch?v=vid1"
        assert state["short_url"] == "https://youtu.be/vid1"
        assert state["studio_url"] == "https://studio.youtube.com/video/vid1/edit"
        assert 'src="https://www.youtube.com/embed/vid1"' in state["embed_html"]

        self.pp.platform_extra = {"privacy_status": "unlisted"}
        assert rb.video_state(self.pp)["label"] == "Unlisted"

    def test_upload_now_shows_the_url_and_the_local_publish_time(self):
        when = datetime(2027, 1, 5, 18, 0, tzinfo=ZoneInfo("UTC"))
        with patch("django.utils.timezone.now", return_value=when - timedelta(days=3)):
            pp = self._early(publish_at=when)
            state = rb.video_state(pp)
        assert state["state"] == "scheduled"
        assert state["label"] == "Uploaded · private · public at 5 Jan, 18:00 GMT"
        assert state["chip_label"] == "Uploaded"
        assert state["watch_url"] == "https://www.youtube.com/watch?v=early1"
        assert rb.video_state(pp, tz="Europe/Berlin", use_snapshot=False)["publish_at_label"] == "5 Jan, 19:00 CET"

    def test_processing_shows_progress_and_time_left(self):
        pp = self._early()
        item = _item(
            "early1",
            privacy="private",
            upload="uploaded",
            processing="processing",
            publish_at=youtube_publish_at(timezone.now() + timedelta(days=2)),
            processingDetails={
                "processingStatus": "processing",
                "processingProgress": {"partsTotal": "100", "partsProcessed": "42", "timeLeftMs": "150000"},
            },
        )
        self._snapshot(pp, item)
        state = rb.video_state(pp)
        assert state["state"] == "processing" and state["label"] == "Processing 42%"
        assert state["live"] is True
        assert "About 2 min left." in state["detail"] and "public at" in state["detail"]

    def test_failed_rejected_and_deleted(self):
        self._snapshot(self.pp, _item("vid1", upload="failed", failureReason="codec"))
        snap = self.pp.youtube_snapshot
        snap.data["status"]["failure_reason"] = "codec"
        snap.save()
        state = rb.video_state(self.pp)
        assert state["state"] == "failed" and "codec YouTube doesn't support" in state["detail"]

        snap.data["status"].update(upload_status="rejected", rejection_reason="duplicate")
        snap.save()
        state = rb.video_state(self.pp)
        assert state["state"] == "rejected" and "duplicates another upload" in state["detail"]

        snap.data, snap.missing_since = {}, timezone.now()
        snap.save()
        state = rb.video_state(self.pp)
        assert state["state"] == "deleted" and state["detail"] == "YouTube no longer has this video."

    def test_deleted_through_brightbean_has_no_links(self):
        yv.record_remote(self.pp, deleted_at=timezone.now().isoformat(), deleted_video_id="vid1")
        state = rb.video_state(self.pp)
        assert state["state"] == "deleted" and state["video_id"] == "vid1"
        assert state["watch_url"] == "" and state["embed_html"] == ""

    def test_live_state_beats_the_record(self):
        self._snapshot(self.pp, _item("vid1", privacy="unlisted"))
        assert rb.video_state(self.pp)["state"] == "unlisted"
        # A snapshot of an older video never speaks for the current one.
        self.pp.platform_post_id = "other"
        assert rb.video_state(self.pp)["state"] == "public"


# ---------------------------------------------------------------------------
# Cadence
# ---------------------------------------------------------------------------


class CadenceTests(_Base):
    def test_intervals_by_phase(self):
        now = timezone.now()
        snap = self._snapshot(self.pp, _item("vid1", upload="uploaded", processing="processing"))
        assert rb.next_sync_after(snap, self.pp, now) == now + rb.PROCESSING_INTERVAL

        early = self._early()
        snap = self._snapshot(
            early, _item("early1", privacy="private", publish_at=youtube_publish_at(now + timedelta(days=1)))
        )
        assert rb.next_sync_after(snap, early, now) == now + rb.SCHEDULED_INTERVAL

        self.pp.published_at = now - timedelta(hours=5)
        snap = self._snapshot(self.pp, _item("vid1"))
        assert rb.next_sync_after(snap, self.pp, now) == now + rb.FRESH_INTERVAL

        self.pp.published_at = now - timedelta(days=5)
        assert rb.next_sync_after(snap, self.pp, now) == now + rb.SETTLED_INTERVAL

        # Gone from YouTube: daily for a week, then not at all.
        snap.missing_since = now - timedelta(days=1)
        assert rb.next_sync_after(snap, self.pp, now) == now + rb.MISSING_RECHECK
        snap.missing_since = now - timedelta(days=8)
        assert rb.next_sync_after(snap, self.pp, now) is None

    def test_a_publish_time_just_passed_counts_as_fresh(self):
        now = timezone.now()
        early = self._early()
        snap = self._snapshot(
            early, _item("early1", privacy="private", publish_at=youtube_publish_at(now - timedelta(minutes=5)))
        )
        assert rb.phase(snap.data, early, now) == "fresh"

    def test_captions_are_read_after_processing_and_once_a_day_after_publishing(self):
        now = timezone.now()
        self.pp.published_at = now - timedelta(hours=30)
        snap = self._snapshot(self.pp, _item("vid1", upload="uploaded", processing="processing"))
        assert rb.wants_captions(snap, self.pp, now) is False
        snap = self._snapshot(self.pp, _item("vid1"))
        assert rb.wants_captions(snap, self.pp, now) is True  # first read
        snap.captions_fetched_at = now - timedelta(hours=29)  # read before the 24 h mark
        assert rb.wants_captions(snap, self.pp, now) is True
        snap.captions_fetched_at = now - timedelta(hours=1)
        assert rb.wants_captions(snap, self.pp, now) is False
        assert rb.wants_captions(snap, self.pp, now, manual=True) is True  # a click re-reads after 2 min
        snap.captions_fetched_at = now - timedelta(seconds=30)
        assert rb.wants_captions(snap, self.pp, now, manual=True) is False
        snap.captions_fetched_at = now - timedelta(minutes=5)
        assert rb.wants_captions(snap, self.pp, now, manual=True) is True

    def test_failure_backoff_doubles_and_caps(self):
        assert rb.failure_backoff(1) == rb.FAILURE_BACKOFF_BASE
        assert rb.failure_backoff(2) == rb.FAILURE_BACKOFF_BASE * 2
        assert rb.failure_backoff(50) == rb.FAILURE_BACKOFF_MAX


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


class SweepTests(_Base):
    def test_seeds_every_video_and_reads_them_in_one_call_per_channel(self):
        early = self._early()
        processing = Post.objects.create(workspace=self.workspace, author=self.user, title="P", caption="P")
        pp3 = PlatformPost.objects.create(
            post=processing,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="vid3",
            published_at=timezone.now(),
        )
        provider = _provider(
            {
                "vid1": _item("vid1"),
                "early1": _item(
                    "early1", privacy="private", publish_at=youtube_publish_at(timezone.now() + timedelta(days=2))
                ),
                "vid3": _item("vid3", upload="uploaded", processing="processing"),
            },
            captions=[{"id": "c1", "snippet": {"language": "en", "trackKind": "ASR"}}],
        )
        with self._patched(provider):
            assert rb.sweep() == 3

        provider.get_videos_readback.assert_called_once()
        assert sorted(provider.get_videos_readback.call_args.args[1]) == ["early1", "vid1", "vid3"]
        snaps = {s.video_id: s for s in YouTubeVideoSnapshot.objects.all()}
        assert snaps["vid1"].data["status"]["privacy_status"] == "public"
        assert snaps["vid1"].fetched_at is not None
        # Captions: for the processed videos, not for the one still processing.
        assert sorted(c.args[1] for c in provider.list_captions.call_args_list) == ["early1", "vid1"]
        assert snaps["vid1"].captions[0]["automatic"] is True
        assert snaps["vid3"].captions_fetched_at is None
        now = timezone.now()
        assert snaps["vid3"].next_sync_at <= now + rb.PROCESSING_INTERVAL
        assert snaps["early1"].next_sync_at <= now + rb.SCHEDULED_INTERVAL
        assert snaps["vid1"].next_sync_at > now + timedelta(hours=23)
        assert early.youtube_snapshot.video_id == "early1" and pp3.youtube_snapshot.video_id == "vid3"

        # Nothing is due now: no call at all.
        provider.get_videos_readback.reset_mock()
        with self._patched(provider):
            assert rb.sweep() == 0
        provider.get_videos_readback.assert_not_called()

    def test_a_video_youtube_no_longer_returns_loses_its_copy(self):
        snap = self._snapshot(self.pp, _item("vid1"), next_sync_at=timezone.now() - timedelta(seconds=1))
        snap.captions = [{"id": "c"}]
        snap.save()
        with self._patched(_provider({})):
            rb.sweep()
        snap.refresh_from_db()
        assert snap.data == {} and snap.captions == [] and snap.missing_since is not None
        assert rb.video_state(self.pp)["state"] == "deleted"

    def test_a_spent_quota_moves_the_reads_without_calling(self):
        rb.ensure_snapshot(self.pp)
        until = timezone.now() + timedelta(hours=5)
        quota.trip_quota_block("youtube", quota.credential_key({"client_id": "cid"}), "data", until=until)
        provider = _provider({"vid1": _item("vid1")})
        with self._patched(provider):
            assert rb.sweep() == 0
        provider.get_videos_readback.assert_not_called()
        assert YouTubeVideoSnapshot.objects.get().next_sync_at > until

    def test_a_quota_refusal_trips_the_shared_breaker(self):
        rb.ensure_snapshot(self.pp)
        provider = _provider()
        provider.get_videos_readback.side_effect = QuotaExceededError(
            "spent", resets_at=timezone.now() + timedelta(hours=3), quota_scope="data", platform="YouTube"
        )
        with self._patched(provider):
            rb.sweep()
        assert ProviderQuotaBlock.objects.filter(platform="youtube", quota_scope="data").exists()
        assert YouTubeVideoSnapshot.objects.get().next_sync_at > timezone.now() + timedelta(hours=2)

    def test_an_error_backs_off_and_is_kept(self):
        rb.ensure_snapshot(self.pp)
        provider = _provider()
        provider.get_videos_readback.side_effect = APIError("boom", status_code=500, platform="YouTube")
        with self._patched(provider):
            rb.sweep()
        snap = YouTubeVideoSnapshot.objects.get()
        assert snap.failure_count == 1 and snap.error
        assert snap.next_sync_at > timezone.now()

    def test_no_provider_backs_off_instead_of_retrying_every_minute(self):
        rb.ensure_snapshot(self.pp)
        with patch("apps.publisher.engine._provider_and_access_token", side_effect=RuntimeError("no credentials")):
            rb.sweep()
        snap = YouTubeVideoSnapshot.objects.get()
        assert snap.failure_count == 1 and snap.next_sync_at > timezone.now()

    def test_a_reconnect_during_the_read_discards_it(self):
        rb.ensure_snapshot(self.pp)

        def read(token, ids):
            SocialAccount.objects.filter(pk=self.account.pk).update(youtube_data_generation=5)
            return {"vid1": _item("vid1")}

        provider = _provider()
        provider.get_videos_readback.side_effect = read
        with self._patched(provider):
            rb.sweep()
        assert YouTubeVideoSnapshot.objects.get().data == {}

    def test_disconnected_channels_and_deleted_videos_are_left_alone(self):
        rb.ensure_snapshot(self.pp)
        yv.record_remote(self.pp, deleted_at=timezone.now().isoformat())
        early = self._early()
        SocialAccount.objects.filter(pk=self.account.pk).update(
            connection_status=SocialAccount.ConnectionStatus.DISCONNECTED
        )
        provider = _provider({"early1": _item("early1")})
        with self._patched(provider):
            rb.sweep()
        provider.get_videos_readback.assert_not_called()
        assert not YouTubeVideoSnapshot.objects.filter(platform_post=early).exists()

        SocialAccount.objects.filter(pk=self.account.pk).update(
            connection_status=SocialAccount.ConnectionStatus.CONNECTED
        )
        with self._patched(provider):
            rb.sweep()
        assert provider.get_videos_readback.call_args.args[1] == ["early1"]
        assert YouTubeVideoSnapshot.objects.get(platform_post=self.pp).next_sync_at is None

    def test_a_new_upload_resets_the_snapshot(self):
        self._snapshot(self.pp, _item("vid1"))
        PlatformPost.objects.filter(pk=self.pp.pk).update(platform_post_id="vid2")
        self.pp.refresh_from_db()
        snap = rb.ensure_snapshot(self.pp)
        assert snap.video_id == "vid2" and snap.data == {} and snap.next_sync_at <= timezone.now()

    def test_request_soon_makes_it_due(self):
        snap = self._snapshot(self.pp, _item("vid1"), next_sync_at=timezone.now() + timedelta(days=1))
        rb.request_soon(self.pp)
        snap.refresh_from_db()
        assert snap.next_sync_at <= timezone.now()

    def test_an_early_upload_asks_for_a_read(self):
        from apps.publisher.engine import PublishEngine

        post = Post.objects.create(workspace=self.workspace, author=self.user, title="Up", caption="Up")
        pp = PlatformPost.objects.create(
            post=post,
            social_account=self.account,
            status=PlatformPost.Status.SCHEDULED,
            scheduled_at=timezone.now() + timedelta(days=1),
            platform_extra={"schedule_mode": "upload_now"},
        )
        with (
            patch.object(
                PublishEngine, "_dispatch_to_provider", return_value={"success": True, "platform_post_id": "new1"}
            ),
            patch("apps.publisher.engine.publish_blocker", return_value=""),
            patch("apps.publisher.youtube_followups.request_followups"),
        ):
            assert PublishEngine().upload_for_publish_at(pp, pp.scheduled_at) is True
        snap = YouTubeVideoSnapshot.objects.get(platform_post=pp)
        assert snap.video_id == "new1" and snap.next_sync_at <= timezone.now()


# ---------------------------------------------------------------------------
# Refresh on demand
# ---------------------------------------------------------------------------


class RefreshTests(_Base):
    def test_refresh_reads_now_with_captions_once(self):
        provider = _provider({"vid1": _item("vid1")}, captions=[{"id": "c", "snippet": {"language": "de"}}])
        with self._patched(provider):
            snap = rb.refresh(self.pp)
            assert snap.data["statistics"]["views"] == 10
            assert snap.captions[0]["language"] == "de"
            rb.refresh(self.pp)  # a second click: videos.list only
        assert provider.get_videos_readback.call_count == 2
        assert provider.list_captions.call_count == 1

    def test_refresh_without_captions(self):
        provider = _provider({"vid1": _item("vid1")})
        with self._patched(provider):
            rb.refresh(self.pp, captions=False)
        provider.list_captions.assert_not_called()

    def test_refresh_refusals(self):
        self.pp.status = PlatformPost.Status.DRAFT
        self.pp.platform_post_id = ""
        self.pp.save()
        with self.assertRaisesMessage(rb.ReadbackError, "no video on YouTube yet"):
            rb.refresh(self.pp)
        pp = self._early()
        quota.trip_quota_block(
            "youtube", quota.credential_key({"client_id": "cid"}), "data", until=timezone.now() + timedelta(hours=1)
        )
        with self._patched(_provider()), self.assertRaisesMessage(rb.ReadbackError, "quota is spent"):
            rb.refresh(pp)

    def test_refresh_surfaces_youtube_errors(self):
        provider = _provider()
        provider.get_videos_readback.side_effect = APIError("boom", status_code=500, platform="YouTube")
        with self._patched(provider), self.assertRaises(rb.ReadbackError):
            rb.refresh(self.pp)


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


class ScreenTests(_Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def _panel_url(self, pp, action="refresh"):
        return reverse(
            "composer:youtube_video_action",
            kwargs={
                "workspace_id": self.workspace.id,
                "post_id": pp.post_id,
                "platform_post_id": pp.id,
                "action": action,
            },
        )

    def test_composer_panel_shows_url_embed_and_everything_read(self):
        item = _item(
            "vid1",
            contentDetails={
                "duration": "PT15M33S",
                "definition": "hd",
                "dimension": "2d",
                "licensedContent": True,
                "contentRating": {"ytRating": "ytAgeRestricted"},
                "regionRestriction": {"blocked": ["DE"]},
            },
            fileDetails={
                "fileName": "win5.mov",
                "fileSize": "1048576",
                "videoStreams": [{"widthPixels": 3840, "heightPixels": 2160, "frameRateFps": 30, "codec": "h264"}],
            },
            suggestions={"processingWarnings": ["inconsistentResolution"], "tagSuggestions": [{"tag": "handheld"}]},
            localizations={"de": {"title": "Titel", "description": "B"}},
            topicDetails={"topicCategories": ["https://en.wikipedia.org/wiki/Video_game_culture"]},
        )
        provider = _provider({"vid1": item}, captions=[{"id": "c", "snippet": {"language": "en", "trackKind": "ASR"}}])
        with self._patched(provider):
            response = self.client.post(self._panel_url(self.pp))
        body = response.content.decode()
        assert response.status_code == 200
        assert "Read from YouTube just now." in body
        assert 'value="https://www.youtube.com/watch?v=vid1"' in body
        assert "https://youtu.be/vid1" in body
        assert "&lt;iframe" in body and "https://www.youtube.com/embed/vid1" in body  # escaped, never raw
        assert "Refresh from YouTube" in body
        assert "15:33" in body and "3840×2160" in body
        assert "Claimed (licensed content)" in body and "Age-restricted" in body and "Blocked in DE" in body
        assert "The resolution changes during the video." in body and "handheld" in body
        assert "Titel" in body and "Video game culture" in body
        assert "automatic" in body

    def test_refresh_needs_no_publish_permission(self):
        editor = User.objects.create_user(email="ed@example.com", password="x", tos_accepted_at=timezone.now())
        WorkspaceMembership.objects.create(
            user=editor, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.EDITOR
        )
        self.post.author = editor
        self.post.save()
        self.client.force_login(editor)
        with self._patched(_provider({"vid1": _item("vid1")})):
            assert self.client.post(self._panel_url(self.pp)).status_code == 200

    def test_compose_page_shows_the_upload_now_url(self):
        pp = self._early()
        url = reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": pp.post_id})
        body = self.client.get(url).content.decode()
        assert 'value="https://www.youtube.com/watch?v=early1"' in body
        assert "Uploaded · private · public at" in body

    def test_publish_queue_and_calendar_show_the_upload_now_video(self):
        pp = self._early()
        body = self.client.get(
            reverse("calendar:publish_tab_queue", kwargs={"workspace_id": self.workspace.id})
        ).content.decode()
        assert 'data-yt-state="scheduled"' in body
        assert "https://www.youtube.com/watch?v=early1" in body
        assert "https://studio.youtube.com/video/early1/edit" in body
        assert "Copy embed" in body

        day = timezone.localtime(pp.scheduled_at, ZoneInfo("Europe/London")).date().isoformat()
        body = self.client.get(
            reverse("calendar:calendar", kwargs={"workspace_id": self.workspace.id})
            + f"?mode=calendar&view=month&date={day}"
        ).content.decode()
        assert 'data-yt-state="scheduled"' in body and ">Uploaded</span>" in body

    def test_sent_tab_shows_the_live_state(self):
        self._snapshot(self.pp, _item("vid1", privacy="unlisted"))
        body = self.client.get(
            reverse("calendar:publish_tab_sent", kwargs={"workspace_id": self.workspace.id})
        ).content.decode()
        assert 'data-yt-state="unlisted"' in body and "Watch ↗" in body and "Studio ↗" in body

    def test_channel_tabs_show_state_and_links(self):
        url = reverse("channels:detail", kwargs={"workspace_id": self.workspace.id, "account_id": self.account.id})
        body = self.client.get(url + "?tab=posts").content.decode()
        assert 'data-yt-state="public"' in body and "https://studio.youtube.com/video/vid1/edit" in body
        self._early()
        body = self.client.get(url + "?tab=queue").content.decode()
        assert 'data-yt-state="scheduled"' in body and "https://www.youtube.com/watch?v=early1" in body
        body = self.client.get(url).content.decode()
        assert "https://www.youtube.com/watch?v=vid1" in body

    def test_notifications_link_the_video(self):
        yv._notify(self.pp, "Thumbnail", "failed")
        n = Notification.objects.get()
        assert n.data["video_url"] == "https://www.youtube.com/watch?v=vid1"
        assert n.data["studio_url"] == "https://studio.youtube.com/video/vid1/edit"
        body = self.client.get(reverse("notifications:drawer")).content.decode()
        assert "Watch on YouTube ↗" in body


class TemplateHelperTests(_Base):
    def test_filters_and_retention_chart(self):
        from apps.publisher.templatetags import youtube_video_tags as tags

        assert tags.yt_number(1234567) == "1,234,567" and tags.yt_number(None) == "—"
        assert tags.yt_seconds(3723) == "1:02:03" and tags.yt_seconds(95) == "1:35"
        assert tags.yt_bytes(1048576) == "1.0 MB" and tags.yt_bitrate(40_000_000) == "40.0 Mbps"
        assert tags.yt_ratio_percent(0.034) == "3.4%" and tags.yt_percent(41.52) == "41.5%"
        svg = tags.retention_chart([{"ratio": 0.01, "watch_ratio": 1.2}, {"ratio": 1.0, "watch_ratio": 0.3}])
        assert svg.startswith("<svg") and 'aria-label="Audience retention"' in svg and "100%" in svg
        assert tags.retention_chart([]) == ""

    def test_state_tag_only_for_youtube(self):
        from django.template import Context, Template

        fb = SocialAccount.objects.create(
            workspace=self.workspace, platform="facebook", account_platform_id="fb", account_name="FB"
        )
        other = PlatformPost.objects.create(post=self.post, social_account=fb, status=PlatformPost.Status.PUBLISHED)
        template = Template(
            "{% load youtube_video_tags %}{% youtube_video_state pp as yt %}"
            '{% include "partials/_youtube_video_state.html" with yt=yt variant="badge" %}'
        )
        assert template.render(Context({"pp": other})).strip() == ""
        html = template.render(Context({"pp": self.pp, "display_timezone": "Europe/Berlin"}))
        assert 'data-yt-state="public"' in html and "https://www.youtube.com/watch?v=vid1" in html

    def test_the_sweep_is_registered(self):
        from background_task.models import Task

        from apps.publisher.apps import PublisherConfig

        PublisherConfig._register_tasks(sender=None)
        assert Task.objects.filter(verbose_name="sync_youtube_readback").exists()
