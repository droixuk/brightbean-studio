"""Google Business Profile account insights: sync, backfill, keywords and page wiring."""

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics import gbp_insights
from apps.analytics.models import AccountInsightsSnapshot, GBPSearchKeywordsReport
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError
from providers.google_business import GBP_METRIC_KEYS, GBPDailyMetrics, GBPSearchKeyword

TODAY = date(2026, 11, 30)


@pytest.fixture
def workspace(db):
    org = Organization.objects.create(name="GBP Org")
    return Workspace.objects.create(organization=org, name="GBP WS")


@pytest.fixture
def account(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="google_business",
        account_platform_id="locations/456",
        account_name="DROIX",
        oauth_access_token="token",
        oauth_refresh_token="refresh",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _day(d: date, reported: bool = True, **values) -> GBPDailyMetrics:
    metrics = dict.fromkeys(GBP_METRIC_KEYS, 0)
    metrics.update(values)
    return GBPDailyMetrics(day=d, metrics=metrics, reported=reported)


def _fake_provider(days=None, keywords=None) -> MagicMock:
    provider = MagicMock()
    provider.credentials = {"client_id": "gbp-client", "location_id": "locations/456"}
    provider.post_metrics_batch_size = 1
    provider.get_location_daily_metrics.return_value = days or []
    provider.get_search_keywords.return_value = keywords or []
    return provider


def _value(account, key, d):
    return AccountInsightsSnapshot.objects.get(social_account=account, metric_key=key, date=d).value


@pytest.mark.django_db
class TestDailyMetricsSync:
    def test_first_sync_fetches_history_and_skips_unprocessed_tail(self, account):
        yesterday = TODAY - timedelta(days=1)
        old_quiet = TODAY - timedelta(days=20)
        days = [
            _day(old_quiet, reported=False),  # an old quiet day is a real zero
            _day(TODAY - timedelta(days=5), profile_views=40, website_clicks=3),
            _day(TODAY - timedelta(days=4), reported=False),  # lag: not processed yet
            _day(TODAY - timedelta(days=3), reported=False),
            _day(yesterday, reported=False),
        ]
        provider = _fake_provider(days)

        written = gbp_insights.sync_daily_metrics(account, provider, "token", TODAY)

        _, location, start, end = provider.get_location_daily_metrics.call_args.args
        assert location == "locations/456"
        assert end == yesterday
        assert (end - start).days + 1 == gbp_insights.HISTORY_DAYS
        assert written == 2 * len(GBP_METRIC_KEYS)
        assert _value(account, "profile_views", TODAY - timedelta(days=5)) == 40
        assert _value(account, "website_clicks", TODAY - timedelta(days=5)) == 3
        assert _value(account, "calls", old_quiet) == 0
        assert not AccountInsightsSnapshot.objects.filter(
            social_account=account, date__gte=TODAY - timedelta(days=4)
        ).exists()
        row = AccountInsightsSnapshot.objects.filter(social_account=account).first()
        assert row.raw == {"source": "gbp_performance"}

    def test_later_sync_uses_rolling_window_and_updates_values(self, account):
        d = TODAY - timedelta(days=6)
        gbp_insights.sync_daily_metrics(account, _fake_provider([_day(d, calls=1)]), "token", TODAY)
        AccountInsightsSnapshot.objects.filter(social_account=account).update(
            captured_at=timezone.now() - timedelta(days=1)
        )
        provider = _fake_provider([_day(d, calls=4)])

        gbp_insights.sync_daily_metrics(account, provider, "token", TODAY)

        _, _, start, end = provider.get_location_daily_metrics.call_args.args
        assert (end - start).days + 1 == gbp_insights.ROLLING_DAYS
        assert _value(account, "calls", d) == 4
        assert AccountInsightsSnapshot.objects.filter(social_account=account, metric_key="calls").count() == 1

    def test_fresh_series_is_not_refetched_unless_forced(self, account):
        d = TODAY - timedelta(days=6)
        gbp_insights.sync_daily_metrics(account, _fake_provider([_day(d)]), "token", TODAY)
        provider = _fake_provider([_day(d)])

        assert gbp_insights.sync_daily_metrics(account, provider, "token", TODAY) == 0
        provider.get_location_daily_metrics.assert_not_called()

        gbp_insights.sync_daily_metrics(account, provider, "token", TODAY, force=True)
        _, _, start, end = provider.get_location_daily_metrics.call_args.args
        assert (end - start).days + 1 == gbp_insights.HISTORY_DAYS


@pytest.mark.django_db
class TestSearchKeywordsSync:
    def test_stores_previous_month(self, account):
        provider = _fake_provider(
            keywords=[GBPSearchKeyword("droix", value=450), GBPSearchKeyword("gpd win", threshold=15)]
        )

        assert gbp_insights.sync_search_keywords(account, provider, "token", TODAY) is True

        _, _, start_month, end_month = provider.get_search_keywords.call_args.args
        assert start_month == end_month == date(2026, 10, 1)
        report = GBPSearchKeywordsReport.objects.get(social_account=account)
        assert report.month == date(2026, 10, 1)
        assert report.keywords == [
            {"keyword": "droix", "value": 450, "threshold": None},
            {"keyword": "gpd win", "value": None, "threshold": 15},
        ]
        # A month with keywords is final.
        assert gbp_insights.sync_search_keywords(account, provider, "token", TODAY, force=True) is False

    def test_empty_month_is_retried_daily_not_hourly(self, account):
        provider = _fake_provider(keywords=[])
        assert gbp_insights.sync_search_keywords(account, provider, "token", TODAY) is True
        assert gbp_insights.sync_search_keywords(account, provider, "token", TODAY) is False

        GBPSearchKeywordsReport.objects.update(captured_at=timezone.now() - timedelta(days=2))
        assert gbp_insights.sync_search_keywords(account, provider, "token", TODAY) is True

    def test_top_search_terms_skips_unpublished_month(self, account):
        GBPSearchKeywordsReport.objects.create(
            social_account=account,
            month=date(2026, 9, 1),
            keywords=[
                {"keyword": "droix", "value": 1200, "threshold": None},
                {"keyword": "gpd", "value": None, "threshold": 15},
            ],
        )
        GBPSearchKeywordsReport.objects.create(social_account=account, month=date(2026, 10, 1), keywords=[])

        terms = gbp_insights.top_search_terms(account)

        assert terms["month"] == date(2026, 9, 1)
        assert [(r["keyword"], r["display"]) for r in terms["rows"]] == [("droix", "1,200"), ("gpd", "<15")]


@pytest.mark.django_db
class TestAnalyticsWiring:
    def _enable(self):
        AnalyticsPlatformConfig.objects.update_or_create(platform="google_business", defaults={"is_enabled": True})

    def test_hourly_cron_syncs_then_respects_freshness(self, account):
        from apps.analytics.tasks import sync_all_account_analytics

        self._enable()
        yesterday = timezone.now().date() - timedelta(days=10)
        provider = _fake_provider([_day(yesterday, profile_views=7)], [GBPSearchKeyword("droix", value=3)])

        with patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(provider, "token")):
            sync_all_account_analytics.now()
            sync_all_account_analytics.now()

        assert provider.get_location_daily_metrics.call_count == 1
        assert provider.get_search_keywords.call_count == 1
        provider.get_account_metrics.assert_not_called()
        assert _value(account, "profile_views", yesterday) == 7
        assert GBPSearchKeywordsReport.objects.filter(social_account=account).exists()

    def test_backfill_forces_full_history(self, account):
        from apps.analytics.tasks import backfill_account_analytics

        self._enable()
        provider = _fake_provider([_day(timezone.now().date() - timedelta(days=30), calls=2)])

        with patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(provider, "token")):
            backfill_account_analytics.now(str(account.id))

        _, _, start, end = provider.get_location_daily_metrics.call_args.args
        assert (end - start).days + 1 == gbp_insights.HISTORY_DAYS

    def test_disabled_api_does_not_ask_for_reconnect(self, account):
        from apps.analytics.tasks import _sync_google_business_insights

        provider = _fake_provider()
        provider.get_location_daily_metrics.side_effect = APIError(
            "Business Profile Performance API has not been used in project 1 before or it is disabled",
            platform="Google Business",
            status_code=403,
        )
        provider.get_search_keywords.side_effect = APIError(
            "SERVICE_DISABLED", platform="Google Business", status_code=403
        )

        _sync_google_business_insights(account, provider, "token", TODAY, force=True)

        account.refresh_from_db()
        assert account.analytics_needs_reconnect is False

    def test_unverified_location_does_not_ask_for_reconnect(self, account):
        # Google's answer for a location that is not verified (seen live).
        from apps.analytics.tasks import _sync_google_business_insights

        provider = _fake_provider()
        denied = APIError(
            'Google Business API error 403: {"error": {"code": 403, '
            '"message": "The caller does not have permission", "status": "PERMISSION_DENIED"}}',
            platform="Google Business",
            status_code=403,
        )
        provider.get_location_daily_metrics.side_effect = denied
        provider.get_search_keywords.side_effect = denied

        _sync_google_business_insights(account, provider, "token", TODAY, force=True)

        account.refresh_from_db()
        assert account.analytics_needs_reconnect is False

    def test_scope_error_asks_for_reconnect_and_keywords_still_run(self, account):
        from apps.analytics.tasks import _sync_google_business_insights

        provider = _fake_provider(keywords=[GBPSearchKeyword("droix", value=1)])
        provider.get_location_daily_metrics.side_effect = APIError(
            "Request had insufficient authentication scopes.", platform="Google Business", status_code=403
        )

        _sync_google_business_insights(account, provider, "token", TODAY, force=True)

        account.refresh_from_db()
        assert account.analytics_needs_reconnect is True
        assert GBPSearchKeywordsReport.objects.filter(social_account=account).exists()


def test_catalog_labels_and_post_columns():
    from apps.analytics.metrics import has_engagement_card, hero_card_metrics, post_metrics_for
    from apps.analytics.services import _label, hero_chart_metrics

    assert [_label(m) for m in hero_card_metrics("google_business")] == [
        "Profile views",
        "Website clicks",
        "Calls",
        "Direction requests",
        "Bookings",
    ]
    assert "search_views" in hero_chart_metrics(SocialAccount(platform="google_business"))
    assert post_metrics_for("google_business") == ["impressions", "clicks"]
    assert has_engagement_card("google_business") is False


@pytest.mark.django_db
def test_page_shows_gbp_cards_and_search_terms(client, workspace, account):
    AnalyticsPlatformConfig.objects.update_or_create(platform="google_business", defaults={"is_enabled": True})
    user = User.objects.create_user(email="gbp@example.com", password="pw-12345678", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=user, organization=workspace.organization, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(
        user=user, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    client.force_login(user)
    day = timezone.now().date() - timedelta(days=5)
    for key, value in (("profile_views", 321), ("website_clicks", 12), ("calls", 4)):
        AccountInsightsSnapshot.objects.create(
            social_account=account, metric_key=key, date=day, value=value, raw={"source": "gbp_performance"}
        )
    GBPSearchKeywordsReport.objects.create(
        social_account=account,
        month=date(2026, 10, 1),
        keywords=[{"keyword": "droix handheld", "value": 88, "threshold": None}],
    )

    response = client.get(reverse("analytics:account", kwargs={"workspace_id": workspace.id, "account_id": account.id}))

    html = response.content.decode()
    assert response.status_code == 200
    for text in ("Profile views", "Website clicks", "Direction requests", "Top search terms (monthly)"):
        assert text in html
    assert "droix handheld" in html
    assert "October 2026" in html
    assert "a few days late" in html
