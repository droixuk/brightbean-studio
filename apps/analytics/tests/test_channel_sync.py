"""Channel-insights sync: contract mapping, per-kind isolation, follower snapshots, scheduling."""

from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from background_task.models import Task
from django.core.management import call_command
from django.utils import timezone

from apps.analytics import channel_sync
from apps.analytics.channel_insights import Kind, get_insight, save_insight
from apps.analytics.models import AccountInsightsSnapshot, ChannelInsight, ProviderQuotaBlock
from apps.analytics.tasks import sync_account_channel_insights, sync_all_channel_insights
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, QuotaExceededError, RateLimitError, TokenExpiredError
from providers.tiktok import TikTokProvider


@pytest.fixture
def workspace(db):
    org = Organization.objects.create(name="Insights Org")
    return Workspace.objects.create(organization=org, name="Insights WS")


def _account(workspace, platform, **extra):
    defaults = {
        "workspace": workspace,
        "platform": platform,
        "account_platform_id": f"{platform}-1",
        "account_name": f"DROIX {platform}",
        "oauth_access_token": "token",
        "connection_status": SocialAccount.ConnectionStatus.CONNECTED,
    }
    defaults.update(extra)
    account = SocialAccount(**defaults)
    account._skip_analytics_backfill = True
    account.save()
    return account


def _provider(**methods) -> MagicMock:
    provider = MagicMock()
    provider.credentials = {"client_id": "client"}
    for name, value in methods.items():
        mock = getattr(provider, name)
        if isinstance(value, Exception) or (isinstance(value, type) and issubclass(value, Exception)):
            mock.side_effect = value
        else:
            mock.return_value = value
    return provider


def _sync(account, provider):
    with patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(provider, "tok")):
        return channel_sync.sync_channel_insights(account)


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


class TestFinalize:
    def test_demographics_relabel_and_sort(self):
        data, followers = channel_sync.finalize(
            Kind.DEMOGRAPHICS,
            {
                "source": "followers",
                "unit": "count",
                "country": [{"key": "US", "label": "US", "value": 5}, {"key": "GB", "label": "GB", "value": 50}],
                "city": [{"key": "London, England", "label": "London, England", "value": 7}],
                "gender": [{"key": "F", "value": 3}, {"key": "M", "value": 4}, {"key": "U", "value": 1}],
                "age": [],
            },
        )
        assert followers is None
        assert data["country"] == [
            {"key": "GB", "label": "United Kingdom", "value": 50},
            {"key": "US", "label": "United States", "value": 5},
        ]
        assert data["city"] == [{"key": "London, England", "label": "London", "value": 7}]
        assert data["gender"] == [
            {"key": "male", "label": "Male", "value": 4},
            {"key": "female", "label": "Female", "value": 3},
            {"key": "unknown", "label": "Unspecified", "value": 1},
        ]
        assert "age" not in data  # empty breakdowns are left out

    def test_unknown_country_code_keeps_code(self):
        data, _ = channel_sync.finalize(Kind.DEMOGRAPHICS, {"country": [{"key": "ZZ", "value": 1}]})
        assert data["country"][0]["label"] == "ZZ"
        assert data["source"] == "followers" and data["unit"] == "count"

    def test_profile_extras_pops_follower_count_and_blanks(self):
        data, followers = channel_sync.finalize(
            Kind.PROFILE_EXTRAS, {"bio": "", "website": None, "media_count": 3, "follower_count": 10}
        )
        assert data == {"media_count": 3}
        assert followers == 10

    def test_missing_data(self):
        assert channel_sync.finalize(Kind.TOP_CONTENT, None) == ({}, None)


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


class TestSyncIsolation:
    def test_one_failing_kind_does_not_stop_the_others(self, workspace):
        account = _account(workspace, "instagram")
        provider = _provider(
            get_channel_profile_extras={"bio": "Hi", "follower_count": 5},
            get_channel_demographics=APIError("(#100) not enough followers", status_code=400),
            get_channel_online_followers={"tz": "UTC", "grid": [[0] * 24] * 7},
        )
        results = _sync(account, provider)

        assert results[Kind.PROFILE_EXTRAS] == "ok"
        assert results[Kind.ONLINE_FOLLOWERS] == "ok"
        assert "not enough followers" in results[Kind.DEMOGRAPHICS]
        assert get_insight(account, Kind.PROFILE_EXTRAS) == {"bio": "Hi"}
        row = ChannelInsight.objects.get(social_account=account, kind=Kind.DEMOGRAPHICS)
        assert "not enough followers" in row.error
        account.refresh_from_db()
        # "Not enough followers" is not something a reconnect fixes.
        assert account.analytics_needs_reconnect is False
        assert account.analytics_status != SocialAccount.AnalyticsStatus.RECONNECT
        # Instagram followers come from the analytics sync, not from here.
        assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()

    def test_error_keeps_previous_data_and_success_clears_error(self, workspace):
        account = _account(workspace, "facebook")
        save_insight(account, Kind.DEMOGRAPHICS, {"source": "followers", "country": [{"key": "GB", "value": 1}]})
        provider = _provider(
            get_channel_profile_extras={"bio": "x"},
            get_channel_demographics=APIError("metric deprecated", status_code=400),
        )
        _sync(account, provider)
        row = ChannelInsight.objects.get(social_account=account, kind=Kind.DEMOGRAPHICS)
        assert row.data["country"] == [{"key": "GB", "value": 1}]
        assert "deprecated" in row.error

        provider.get_channel_demographics.side_effect = None
        provider.get_channel_demographics.return_value = {"country": [{"key": "US", "value": 2}]}
        _sync(account, provider)
        row.refresh_from_db()
        assert row.error == ""
        assert row.data["country"] == [{"key": "US", "label": "United States", "value": 2}]

    def test_unsupported_platform_is_a_no_op(self, workspace):
        account = _account(workspace, "bluesky")
        assert channel_sync.sync_channel_insights(account) == {}

    def test_provider_build_failure_is_reported_not_raised(self, workspace):
        account = _account(workspace, "tiktok")
        with patch("apps.analytics.tasks._analytics_provider_and_token", side_effect=RuntimeError("no creds")):
            results = channel_sync.sync_channel_insights(account)
        assert "no creds" in results[Kind.PROFILE_EXTRAS]

    def test_quota_trips_breaker_and_skips_kinds_on_that_budget(self, workspace):
        account = _account(workspace, "youtube", account_platform_id="UC1")
        quota = QuotaExceededError(
            "YouTube daily quota exhausted (analytics quota)",
            resets_at=timezone.now() + timedelta(hours=5),
            quota_scope="analytics",
        )
        provider = _provider(
            get_channel_profile_extras={"bio": "b"},
            get_channel_content_split=quota,
            get_channel_traffic_sources={"rows": []},
            get_channel_demographics={"age": []},
            get_channel_top_content={"rows": []},
        )
        results = _sync(account, provider)

        assert results[Kind.PROFILE_EXTRAS] == "ok"  # Data API budget, unaffected
        assert results[Kind.TRAFFIC_SOURCES] == "skipped"
        assert results[Kind.DEMOGRAPHICS] == "skipped"
        assert results[Kind.TOP_CONTENT] == "skipped"
        provider.get_channel_traffic_sources.assert_not_called()
        assert ProviderQuotaBlock.objects.filter(platform="youtube", quota_scope="analytics").exists()

    def test_rate_limit_stops_the_pass(self, workspace):
        account = _account(workspace, "instagram")
        provider = _provider(get_channel_profile_extras=RateLimitError("429"))
        results = _sync(account, provider)
        assert list(results) == [Kind.PROFILE_EXTRAS]
        provider.get_channel_demographics.assert_not_called()

    def test_rejected_token_flags_reconnect_and_stops(self, workspace):
        account = _account(workspace, "threads")
        provider = _provider(get_channel_profile_extras=TokenExpiredError("expired", platform="threads"))
        with patch("apps.analytics.tasks._enqueue_health_check") as health:
            results = _sync(account, provider)
        assert list(results) == [Kind.PROFILE_EXTRAS]
        account.refresh_from_db()
        assert account.analytics_needs_reconnect is True
        health.assert_called_once()

    def test_youtube_error_does_not_refresh_captured_at(self, workspace):
        account = _account(workspace, "youtube", account_platform_id="UC1")
        save_insight(account, Kind.TOP_CONTENT, {"rows": [{"id": "v"}]})
        old = timezone.now() - timedelta(days=10)
        ChannelInsight.objects.filter(social_account=account).update(captured_at=old)
        provider = _provider(
            get_channel_profile_extras={},
            get_channel_content_split={"rows": []},
            get_channel_traffic_sources={"rows": []},
            get_channel_demographics={},
            get_channel_top_content=APIError("boom", status_code=500),
        )
        _sync(account, provider)
        row = ChannelInsight.objects.get(social_account=account, kind=Kind.TOP_CONTENT)
        assert row.captured_at == old
        assert row.data == {"rows": [{"id": "v"}]}
        assert "boom" in row.error

    def test_youtube_reconnect_mid_pass_writes_nothing(self, workspace):
        account = _account(workspace, "youtube", account_platform_id="UC1")
        provider = _provider(get_channel_profile_extras={"bio": "b"})
        SocialAccount.objects.filter(pk=account.pk).update(youtube_data_generation=account.youtube_data_generation + 1)
        _sync(account, provider)
        assert not ChannelInsight.objects.filter(social_account=account).exists()

    def test_youtube_uses_28_day_window_and_channel_id(self, workspace):
        account = _account(workspace, "youtube", account_platform_id="UC1")
        provider = _provider(
            get_channel_profile_extras={},
            get_channel_content_split={"rows": []},
            get_channel_traffic_sources={"rows": []},
            get_channel_demographics={},
            get_channel_top_content={"rows": []},
        )
        _sync(account, provider)
        _, channel_id, start, end = provider.get_channel_content_split.call_args.args
        assert channel_id == "UC1"
        assert (end - start).days + 1 == 28


class TestFollowerSnapshots:
    @pytest.mark.parametrize("platform", ["threads", "tiktok"])
    def test_follower_total_is_snapshotted_daily(self, workspace, platform):
        account = _account(workspace, platform, follower_count=0)
        provider = _provider(
            get_channel_profile_extras={"bio": "b", "follower_count": 321},
            get_channel_demographics={},
        )
        _sync(account, provider)

        snap = AccountInsightsSnapshot.objects.get(social_account=account, metric_key="followers")
        assert snap.value == 321.0
        assert snap.date == timezone.now().date()
        account.refresh_from_db()
        assert account.follower_count == 321
        assert "follower_count" not in get_insight(account, Kind.PROFILE_EXTRAS)

        # Re-running the same day updates the one row, never duplicates it.
        provider.get_channel_profile_extras.return_value = {"follower_count": 322}
        _sync(account, provider)
        assert AccountInsightsSnapshot.objects.filter(social_account=account, metric_key="followers").count() == 1
        account.refresh_from_db()
        assert account.follower_count == 322

    def test_no_follower_count_writes_no_snapshot(self, workspace):
        account = _account(workspace, "tiktok", follower_count=50)
        _sync(account, _provider(get_channel_profile_extras={"bio": "b"}))
        assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()
        account.refresh_from_db()
        assert account.follower_count == 50


# ---------------------------------------------------------------------------
# TikTok optional scopes
# ---------------------------------------------------------------------------


class TestTikTokOptionalScopes:
    def test_existing_connection_is_not_flagged_missing_scopes(self, workspace):
        from apps.social_accounts.webhooks import record_missing_scopes

        account = _account(workspace, "tiktok", missing_scopes=[])
        provider = TikTokProvider({"client_key": "k", "client_secret": "s"})
        with patch("apps.social_accounts.webhooks._get_provider_for_platform", return_value=provider):
            assert record_missing_scopes(account) == []
        account.refresh_from_db()
        assert account.missing_scopes == []


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


class TestScheduling:
    def test_daily_fan_out_staggers_one_job_per_covered_account(self, workspace):
        a = _account(workspace, "youtube", account_platform_id="UC1")
        b = _account(workspace, "tiktok")
        _account(workspace, "bluesky")
        _account(workspace, "facebook", connection_status=SocialAccount.ConnectionStatus.DISCONNECTED)
        Task.objects.filter(task_name=sync_account_channel_insights.name).delete()

        sync_all_channel_insights.now()

        tasks = list(Task.objects.filter(task_name=sync_account_channel_insights.name).order_by("run_at"))
        assert len(tasks) == 2
        assert {str(a.pk), str(b.pk)} == {t.params()[0][0] for t in tasks}
        assert tasks[1].run_at - tasks[0].run_at >= timedelta(seconds=25)

    def test_connect_queues_a_one_off_sync(self, workspace, django_capture_on_commit_callbacks):
        Task.objects.filter(task_name=sync_account_channel_insights.name).delete()
        with (
            patch("apps.analytics.tasks.backfill_account_analytics"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            account = SocialAccount.objects.create(
                workspace=workspace,
                platform="threads",
                account_platform_id="t1",
                account_name="DROIX",
                oauth_access_token="token",
            )
        task = Task.objects.get(task_name=sync_account_channel_insights.name)
        assert task.params()[0] == [str(account.pk)]
        assert task.run_at > timezone.now() + timedelta(seconds=60)

    def test_one_off_task_runs_the_sync(self, workspace):
        account = _account(workspace, "google_business", account_platform_id="locations/2")
        provider = _provider(get_channel_profile_extras={"rating": 4.5, "verification_state": "verified"})
        with patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(provider, "tok")):
            sync_account_channel_insights.now(str(account.pk))
        assert get_insight(account, Kind.PROFILE_EXTRAS) == {"rating": 4.5, "verification_state": "verified"}

    def test_management_command(self, workspace):
        account = _account(workspace, "tiktok")
        other = _account(workspace, "threads")
        target = "apps.analytics.management.commands.sync_channel_insights.sync_channel_insights"
        out = StringIO()
        with patch(target, return_value={"profile_extras": "ok"}) as sync:
            call_command("sync_channel_insights", "--platform", "tiktok", stdout=out)
        assert [c.args[0].pk for c in sync.call_args_list] == [account.pk]
        assert "profile_extras: ok" in out.getvalue()

        with patch(target, return_value={}) as sync:
            call_command("sync_channel_insights", "--account", str(other.pk), stdout=out)
        assert [c.args[0].pk for c in sync.call_args_list] == [other.pk]
