"""Per-video YouTube Analytics reports (DROIX): fetch, cadence, gates, quota, the drawer.

The provider is a MagicMock; nothing talks to YouTube.
"""

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics import youtube_video_reports as reports
from apps.analytics.models import ProviderQuotaBlock, YouTubeVideoReport
from apps.common import quota
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import QuotaExceededError

REPORT = {
    "video_id": "vid1",
    "start": "2026-11-20",
    "end": "2026-12-02",
    "errors": {},
    "totals": {
        "views": 1234.0,
        "estimatedMinutesWatched": 5000.0,
        "averageViewDuration": 245.0,
        "averageViewPercentage": 41.5,
        "likes": 90.0,
        "dislikes": 3.0,
        "comments": 12.0,
        "shares": 7.0,
        "subscribersGained": 20.0,
        "subscribersLost": 2.0,
    },
    "engagement": {"cardImpressions": 300.0, "cardClicks": 9.0, "cardClickRate": 0.03},
    "daily": [{"date": "2026-12-01", "views": 600.0}, {"date": "2026-12-02", "views": 634.0}],
    "retention": [
        {"ratio": 0.01, "watch_ratio": 1.0, "relative": 0.6, "started": 10.0, "stopped": 1.0},
        {"ratio": 1.0, "watch_ratio": 0.2, "relative": 0.5, "started": 0.0, "stopped": 9.0},
    ],
    "traffic_sources": [
        {"key": "YT_SEARCH", "label": "YouTube search", "views": 700, "watch_minutes": 3000, "share": 56.7}
    ],
    "traffic_details": {
        "YT_SEARCH": [{"key": "gpd win 5", "label": "gpd win 5", "views": 120, "watch_minutes": 600, "share": 100.0}]
    },
    "playback_locations": [
        {"key": "WATCH", "label": "Watch page", "views": 1000, "watch_minutes": 4000, "share": 81.0}
    ],
    "devices": [{"key": "MOBILE", "label": "Phone", "views": 800, "watch_minutes": 3000, "share": 64.8}],
    "operating_systems": [{"key": "ANDROID", "label": "Android", "views": 500, "watch_minutes": 2000, "share": 40.5}],
    "countries": [{"key": "GB", "label": "GB", "views": 400, "watch_minutes": 2000, "share": 32.4}],
    "demographics": {
        "age": [{"key": "age25-34", "label": "25-34", "value": 55.0}],
        "gender": [{"key": "male", "label": "Male", "value": 80.0}],
    },
}


def _provider(report=None):
    provider = MagicMock()
    provider.credentials = {"client_id": "cid"}
    provider.get_video_analytics.return_value = report or REPORT
    return provider


class _Base(TestCase):
    def setUp(self):
        AnalyticsPlatformConfig.objects.update_or_create(platform="youtube", defaults={"is_enabled": True})
        self.user = User.objects.create_user(
            email="yt-reports@example.com", password="testpass123", tos_accepted_at=timezone.now()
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
        self.post = Post.objects.create(workspace=self.workspace, author=self.user, title="GPD Win 5", caption="R")
        self.pp = PlatformPost.objects.create(
            post=self.post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="vid1",
            published_at=timezone.now() - timedelta(days=2),
        )

    def _patched(self, provider):
        return patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(provider, "tok"))


class RefreshReportTests(_Base):
    def test_fetches_the_publish_day_to_today_and_stores_it(self):
        provider = _provider()
        with self._patched(provider):
            report = reports.refresh_report(self.pp)
        args = provider.get_video_analytics.call_args.args
        assert args[:2] == ("tok", "vid1")
        assert isinstance(args[2], date) and args[2] <= args[3]
        assert report.data["totals"]["views"] == 1234.0
        assert report.captured_at is not None and report.error == ""
        assert report.next_sync_at <= timezone.now() + reports.FIRST_WEEK_INTERVAL

    def test_every_kind_refused_keeps_the_last_good_data(self):
        with self._patched(_provider()):
            reports.refresh_report(self.pp)
        refused = {"video_id": "vid1", "start": "x", "end": "y", "errors": {"totals": "Forbidden"}}
        with self._patched(_provider(refused)):
            report = reports.refresh_report(self.pp)
        assert report.error == "Forbidden" and report.failure_count == 1
        assert report.data["totals"]["views"] == 1234.0

    def test_gates(self):
        self.pp.status = PlatformPost.Status.SCHEDULED
        with self.assertRaisesMessage(reports.ReportUnavailableError, "once the video is published"):
            reports.refresh_report(self.pp)
        self.pp.status = PlatformPost.Status.PUBLISHED
        self.account.analytics_needs_reconnect = True
        with self.assertRaisesMessage(reports.ReportUnavailableError, "grant analytics access"):
            reports.refresh_report(self.pp)
        self.account.analytics_needs_reconnect = False
        AnalyticsPlatformConfig.objects.filter(platform="youtube").update(is_enabled=False)
        with self.assertRaisesMessage(reports.ReportUnavailableError, "not currently enabled"):
            reports.refresh_report(self.pp)

    def test_quota(self):
        quota.trip_quota_block(
            "youtube",
            quota.credential_key({"client_id": "cid"}),
            "analytics",
            until=timezone.now() + timedelta(hours=1),
        )
        provider = _provider()
        with self._patched(provider), self.assertRaisesMessage(reports.ReportUnavailableError, "quota is spent"):
            reports.refresh_report(self.pp)
        provider.get_video_analytics.assert_not_called()

        ProviderQuotaBlock.objects.all().delete()
        provider.get_video_analytics.side_effect = QuotaExceededError(
            "spent", resets_at=timezone.now() + timedelta(hours=2), quota_scope="analytics", platform="YouTube"
        )
        with self._patched(provider), self.assertRaises(reports.ReportUnavailableError):
            reports.refresh_report(self.pp)
        assert ProviderQuotaBlock.objects.filter(quota_scope="analytics").exists()

    def test_a_reconnect_during_the_fetch_discards_it(self):
        provider = _provider()

        def fetch(*args):
            SocialAccount.objects.filter(pk=self.account.pk).update(youtube_data_generation=9)
            return REPORT

        provider.get_video_analytics.side_effect = fetch
        with self._patched(provider), self.assertRaisesMessage(reports.ReportUnavailableError, "reconnected"):
            reports.refresh_report(self.pp)
        assert not YouTubeVideoReport.objects.exists()


class SweepTests(_Base):
    def test_new_videos_first_then_due_ones(self):
        old_post = Post.objects.create(workspace=self.workspace, author=self.user, title="Old", caption="O")
        old = PlatformPost.objects.create(
            post=old_post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id="vid0",
            published_at=timezone.now() - timedelta(days=60),
        )
        YouTubeVideoReport.objects.create(
            platform_post=old, video_id="vid0", next_sync_at=timezone.now() + timedelta(days=3)
        )
        provider = _provider()
        with self._patched(provider):
            assert reports.sweep() == 1
        assert [c.args[1] for c in provider.get_video_analytics.call_args_list] == ["vid1"]

        YouTubeVideoReport.objects.filter(platform_post=old).update(next_sync_at=timezone.now() - timedelta(minutes=1))
        provider.get_video_analytics.reset_mock()
        with self._patched(provider):
            assert reports.sweep() == 1
        assert [c.args[1] for c in provider.get_video_analytics.call_args_list] == ["vid0"]
        assert YouTubeVideoReport.objects.get(platform_post=old).next_sync_at > timezone.now() + timedelta(days=6)

    def test_nothing_when_analytics_is_off_or_quota_spent(self):
        provider = _provider()
        AnalyticsPlatformConfig.objects.filter(platform="youtube").update(is_enabled=False)
        with self._patched(provider):
            assert reports.sweep() == 0
        AnalyticsPlatformConfig.objects.filter(platform="youtube").update(is_enabled=True)
        quota.trip_quota_block(
            "youtube",
            quota.credential_key({"client_id": "cid"}),
            "analytics",
            until=timezone.now() + timedelta(hours=1),
        )
        with self._patched(provider):
            assert reports.sweep() == 0
        provider.get_video_analytics.assert_not_called()

    def test_an_error_backs_off(self):
        provider = _provider()
        provider.get_video_analytics.side_effect = RuntimeError("boom")
        with self._patched(provider):
            assert reports.sweep() == 0
        report = YouTubeVideoReport.objects.get()
        assert report.failure_count == 1 and "boom" in report.error and report.next_sync_at > timezone.now()

    def test_cadence(self):
        now = timezone.now()
        self.pp.published_at = now - timedelta(days=2)
        assert reports.next_sync_after(self.pp, now) == now + reports.FIRST_WEEK_INTERVAL
        self.pp.published_at = now - timedelta(days=20)
        assert reports.next_sync_after(self.pp, now) == now + reports.FIRST_MONTH_INTERVAL
        self.pp.published_at = now - timedelta(days=200)
        assert reports.next_sync_after(self.pp, now) == now + reports.LATER_INTERVAL


class DrawerTests(_Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.url = reverse("analytics:post_detail", kwargs={"workspace_id": self.workspace.id, "post_id": self.pp.id})

    def test_drawer_shows_state_links_and_every_breakdown(self):
        YouTubeVideoReport.objects.create(
            platform_post=self.pp,
            video_id="vid1",
            data=REPORT,
            start_date=date(2026, 11, 20),
            end_date=date(2026, 12, 2),
            captured_at=timezone.now(),
        )
        body = self.client.get(self.url, HTTP_HX_REQUEST="true").content.decode()
        assert 'data-yt-state="public"' in body
        assert 'value="https://www.youtube.com/watch?v=vid1"' in body and "Copy" in body
        assert "Refresh from YouTube" in body
        assert "YouTube Analytics" in body
        assert "1,234" in body and "4:05" in body and "41.5%" in body  # views, avg duration, avg %
        assert 'aria-label="Audience retention"' in body
        assert "Traffic sources" in body and "YouTube search" in body and "gpd win 5" in body
        assert "Playback locations" in body and "Device types" in body and "Operating systems" in body
        assert "Top countries" in body and "United Kingdom" in body
        assert "25-34" in body and "Male" in body
        assert "Card click rate" in body and "3.0%" in body

    def test_drawer_without_a_report_says_when(self):
        body = self.client.get(self.url, HTTP_HX_REQUEST="true").content.decode()
        assert "Not read yet" in body

    def test_refresh_button_reads_the_video_and_its_reports(self):
        from apps.publisher.models import YouTubeVideoSnapshot

        data_provider = MagicMock()
        data_provider.credentials = {"client_id": "cid"}
        data_provider.get_videos_readback.return_value = {
            "vid1": {"id": "vid1", "status": {"uploadStatus": "processed", "privacyStatus": "unlisted"}}
        }
        url = reverse(
            "analytics:post_youtube_refresh", kwargs={"workspace_id": self.workspace.id, "post_id": self.pp.id}
        )
        with (
            self._patched(_provider()),
            patch("apps.publisher.engine._provider_and_access_token", return_value=(data_provider, "tok")),
        ):
            body = self.client.post(url, HTTP_HX_REQUEST="true").content.decode()
        assert "Read from YouTube just now." in body
        assert 'data-yt-state="unlisted"' in body
        data_provider.list_captions.assert_not_called()  # 50 units; left to the composer
        assert YouTubeVideoSnapshot.objects.get().data["status"]["privacy_status"] == "unlisted"
        assert YouTubeVideoReport.objects.get().data["totals"]["views"] == 1234.0

    def test_analytics_table_has_the_youtube_column(self):
        url = reverse("analytics:account", kwargs={"workspace_id": self.workspace.id, "account_id": self.account.id})
        body = self.client.get(url + "?partial=table", HTTP_HX_REQUEST="true").content.decode()
        assert "On YouTube" in body and "https://studio.youtube.com/video/vid1/edit" in body


class RetentionTests(_Base):
    def test_delete_expired_copies(self):
        from apps.publisher.models import YouTubeVideoSnapshot
        from apps.social_accounts import youtube_compliance

        now = timezone.now()
        old = now - timedelta(days=40)
        YouTubeVideoReport.objects.create(platform_post=self.pp, video_id="vid1", data=REPORT, captured_at=old)
        snap = YouTubeVideoSnapshot.objects.create(
            platform_post=self.pp, video_id="vid1", data={"x": 1}, fetched_at=now, captions=[{"id": "c"}]
        )
        YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(captions_fetched_at=old)
        PlatformPost.objects.filter(pk=self.pp.pk).update(youtube_video_checked_at=now)
        SocialAccount.objects.filter(pk=self.account.pk).update(
            youtube_profile_refreshed_at=now, youtube_authorization_checked_at=now
        )
        self.account.refresh_from_db()

        youtube_compliance._delete_expired(self.account, now)

        assert not YouTubeVideoReport.objects.exists()
        snap.refresh_from_db()
        assert snap.data == {"x": 1} and snap.captions == [] and snap.captions_fetched_at is None

        YouTubeVideoSnapshot.objects.filter(pk=snap.pk).update(fetched_at=old)
        youtube_compliance._delete_expired(self.account, now)
        assert not YouTubeVideoSnapshot.objects.exists()
