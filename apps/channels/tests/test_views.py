"""Channel page: permissions, scoping, tabs and the manager-only endpoints."""

from datetime import time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import AccountInsightsSnapshot
from apps.calendar.models import PostingSlot
from apps.composer.models import PlatformPost
from apps.social_accounts.models import AnalyticsPlatformConfig

pytestmark = pytest.mark.django_db


class TestAccess:
    @pytest.mark.parametrize("role", ["viewer", "client", "contributor", "editor", "manager", "owner"])
    def test_every_member_can_open_the_page(self, client, member, account, page_url, role):
        client.force_login(member(role))
        response = client.get(page_url(account))
        assert response.status_code == 200
        assert account.account_name in response.content.decode()

    def test_non_member_is_refused(self, client, member, other_workspace, account, page_url):
        client.force_login(member("manager", ws=other_workspace))
        assert client.get(page_url(account)).status_code == 403

    def test_account_from_another_workspace_is_404(self, client, member, make_account, workspace, other_workspace):
        foreign = make_account(ws=other_workspace)
        client.force_login(member("manager"))
        url = reverse("channels:detail", kwargs={"workspace_id": workspace.id, "account_id": foreign.id})
        assert client.get(url).status_code == 404
        post = reverse("channels:save_goal", kwargs={"workspace_id": workspace.id, "account_id": foreign.id})
        assert client.post(post, {"weekly_post_goal": "3"}).status_code == 404

    def test_anonymous_is_redirected_to_login(self, client, account, page_url):
        response = client.get(page_url(account))
        assert response.status_code == 302


class TestSectionGating:
    def test_manager_sees_tools_compose_settings_and_analytics(self, client, member, account, page_url):
        client.force_login(member("manager"))
        body = client.get(page_url(account)).content.decode()
        assert "Compose" in body
        assert "Channel settings" in body
        assert "Weekly goal" in body
        assert "Copy schedule from" in body
        assert reverse("channels:kpis", kwargs={"workspace_id": account.workspace_id, "account_id": account.id}) in body
        assert "?tab=analytics" in body and "?tab=audience" in body
        # Editable slots grid (shared partial).
        assert f"slots-grid-{account.id}" in body

    def test_editor_composes_but_cannot_manage(self, client, member, account, page_url):
        client.force_login(member("editor"))
        body = client.get(page_url(account)).content.decode()
        assert "Compose" in body
        assert "Weekly goal" not in body
        assert "Channel settings" not in body
        assert f"slots-readonly-{account.id}" in body
        assert f"slots-grid-{account.id}" not in body

    def test_client_sees_no_compose_and_no_tools(self, client, member, account, page_url):
        client.force_login(member("client"))
        body = client.get(page_url(account)).content.decode()
        assert f"?account={account.id}" not in body  # no composer links at all
        assert "Weekly goal" not in body
        assert "?tab=analytics" in body  # clients may view analytics

    def test_contributor_has_no_analytics(self, client, member, account, page_url):
        client.force_login(member("contributor"))
        body = client.get(page_url(account)).content.decode()
        assert "?tab=analytics" not in body
        assert "channels/" in body and "/kpis/" not in body
        # Asking for the tab directly falls back to the overview.
        response = client.get(page_url(account, tab="analytics"))
        assert response.status_code == 200
        assert 'data-tab="overview"' in response.content.decode()

    def test_kpis_need_view_analytics(self, client, member, account, action_url):
        client.force_login(member("contributor"))
        assert client.get(action_url("kpis", account)).status_code == 403

    def test_kpis_render_followers(self, client, member, make_account, action_url):
        acct = make_account(follower_count=1234)
        client.force_login(member("viewer"))
        response = client.get(action_url("kpis", acct))
        assert response.status_code == 200
        assert "1.2k" in response.content.decode()

    def test_kpis_show_rating_not_followers_for_google_business(self, client, member, make_account, action_url):
        from apps.analytics.channel_insights import save_insight

        acct = make_account(platform="google_business", account_platform_id="locations/1")
        save_insight(acct, "profile_extras", {"rating": 4.7, "review_count": 249})
        client.force_login(member("viewer"))
        body = client.get(action_url("kpis", acct)).content.decode()
        assert "★ 4.7" in body and "249 reviews on Google" in body
        assert 'data-kpi="followers"' not in body

    @pytest.mark.parametrize("role", ["viewer", "client", "editor"])
    def test_non_managers_cannot_post(self, client, member, account, action_url, role):
        client.force_login(member(role))
        assert client.post(action_url("save_goal", account), {"weekly_post_goal": "3"}).status_code == 403
        assert client.post(action_url("set_paused", account), {"paused": "1"}).status_code == 403
        assert client.post(action_url("copy_schedule", account), {"source": str(account.id)}).status_code == 403
        account.refresh_from_db()
        assert account.weekly_post_goal is None
        assert account.publishing_paused is False

    def test_inbox_snippet_needs_use_inbox(self, client, member, account, page_url):
        client.force_login(member("editor"))
        assert "Latest in the inbox" in client.get(page_url(account)).content.decode()
        client.force_login(member("viewer"))
        assert "Latest in the inbox" not in client.get(page_url(account)).content.decode()


class TestTabs:
    @pytest.mark.parametrize("tab", ["overview", "queue", "posts", "analytics", "audience"])
    def test_each_tab_renders(self, client, member, account, page_url, tab):
        client.force_login(member("manager"))
        response = client.get(page_url(account, tab=tab))
        assert response.status_code == 200
        assert f'data-tab="{tab}"' in response.content.decode()

    def test_unknown_tab_falls_back_to_overview(self, client, member, account, page_url):
        client.force_login(member("manager"))
        assert 'data-tab="overview"' in client.get(page_url(account, tab="nope")).content.decode()

    def test_partial_returns_only_the_tab_area(self, client, member, account, page_url):
        client.force_login(member("manager"))
        body = client.get(page_url(account, tab="queue", partial="1")).content.decode()
        assert body.lstrip().startswith('<div id="channel-tab-area">') or 'id="channel-tab-area"' in body
        assert "<html" not in body
        assert 'data-tab="queue"' in body

    def test_tab_context_is_merged(self, client, member, account, page_url):
        client.force_login(member("manager"))
        with patch("apps.channels.views.tab_context.build", return_value={"tab_marker": "xyz"}) as build:
            response = client.get(page_url(account, tab="posts"))
        assert response.status_code == 200
        build.assert_called_once()
        assert build.call_args.args[0] == "posts"

    @pytest.mark.parametrize("platform", ["instagram", "facebook", "threads", "youtube"])
    def test_audience_tab_where_the_platform_shares_its_audience(
        self, client, member, make_account, page_url, platform
    ):
        client.force_login(member("manager"))
        assert "?tab=audience" in client.get(page_url(make_account(platform))).content.decode()

    @pytest.mark.parametrize("platform", ["google_business", "linkedin_company", "tiktok"])
    def test_no_audience_tab_without_audience_data(self, client, member, make_account, page_url, platform):
        client.force_login(member("manager"))
        account = make_account(platform)
        body = client.get(page_url(account)).content.decode()
        assert "?tab=analytics" in body
        assert "?tab=audience" not in body
        # An old link still lands somewhere useful.
        assert 'data-tab="overview"' in client.get(page_url(account, tab="audience")).content.decode()

    def test_neither_tab_where_the_platform_reports_nothing(self, client, member, make_account, page_url):
        client.force_login(member("manager"))
        account = make_account("reddit")
        body = client.get(page_url(account)).content.decode()
        assert "?tab=analytics" not in body and "?tab=audience" not in body
        assert 'data-tab="overview"' in client.get(page_url(account, tab="analytics")).content.decode()

    def test_analytics_tab_stays_when_an_admin_switched_it_off(self, client, member, make_account, page_url):
        client.force_login(member("manager"))
        AnalyticsPlatformConfig.objects.update_or_create(platform="facebook", defaults={"is_enabled": False})
        assert "?tab=analytics" in client.get(page_url(make_account("facebook"))).content.decode()

    def test_no_follower_figure_without_a_total(self, client, member, make_account, page_url):
        client.force_login(member("manager"))
        account = make_account("google_business")
        AccountInsightsSnapshot.objects.create(
            social_account=account, metric_key="profile_views", date=timezone.now().date(), value=5
        )
        body = client.get(page_url(account, tab="analytics", partial="1")).content.decode()
        assert "Followers" not in body
        account.follower_count = 1234
        account.save()
        assert "1,234" in client.get(page_url(account, tab="analytics", partial="1")).content.decode()

    def test_audience_tab_appears_once_followers_are_stored(self, client, member, make_account, page_url):
        client.force_login(member("manager"))
        account = make_account("tiktok")
        AccountInsightsSnapshot.objects.create(
            social_account=account, metric_key="followers", date=timezone.now().date(), value=120
        )
        assert "?tab=audience" in client.get(page_url(account)).content.decode()

    def test_business_tab_only_for_locations(self, client, member, make_account, page_url):
        client.force_login(member("viewer"))
        ig = make_account()
        assert "?tab=business" not in client.get(page_url(ig)).content.decode()
        assert 'data-tab="overview"' in client.get(page_url(ig, tab="business")).content.decode()

        gbp = make_account(platform="google_business", account_platform_id="locations/1")
        body = client.get(page_url(gbp, tab="business")).content.decode()
        assert 'data-tab="business"' in body
        assert (
            reverse("business_profiles:profile", kwargs={"workspace_id": gbp.workspace_id, "account_id": gbp.id})
            in body
        )

    def test_queue_sections_and_filter(self, client, member, account, make_pp, page_url):
        soon = timezone.now() + timedelta(days=1)
        make_pp(account, scheduled_at=soon, caption="Scheduled one")
        make_pp(account, status=PlatformPost.Status.PENDING_REVIEW, caption="Needs review")
        make_pp(account, status=PlatformPost.Status.DRAFT, caption="Just a draft")
        make_pp(account, status=PlatformPost.Status.FAILED, caption="Broken", publish_error="Token expired")
        client.force_login(member("editor"))

        body = client.get(page_url(account, tab="queue")).content.decode()
        for text in (
            "Scheduled one",
            "Needs review",
            "Just a draft",
            "Broken",
            "Token expired",
            "Fix &amp; reschedule",
        ):
            assert text in body

        failed = client.get(page_url(account, tab="queue", status="failed")).content.decode()
        assert "Broken" in failed
        assert "Just a draft" not in failed
        assert 'data-section="drafts"' not in failed

    def test_queue_hides_other_channels_posts(self, client, member, account, make_account, make_pp, page_url):
        other = make_account()
        make_pp(other, status=PlatformPost.Status.DRAFT, caption="Other channel draft")
        client.force_login(member("editor"))
        assert "Other channel draft" not in client.get(page_url(account, tab="queue")).content.decode()


class TestOverview:
    def test_recent_posts_and_permalink(self, client, member, account, make_pp, page_url):
        pp = make_pp(account, status=PlatformPost.Status.PUBLISHED, caption="Went out")
        pp.published_at = timezone.now() - timedelta(hours=2)
        pp.permalink = "https://www.instagram.com/p/abc/"
        pp.save()
        client.force_login(member("viewer"))
        body = client.get(page_url(account)).content.decode()
        assert "Went out" in body
        assert "https://www.instagram.com/p/abc/" in body
        assert "View on platform" in body

    def test_free_slot_links_to_composer(self, client, member, account, page_url):
        tomorrow = (timezone.now() + timedelta(days=1)).astimezone(ZoneInfo("Europe/London"))
        PostingSlot.objects.create(social_account=account, day_of_week=tomorrow.weekday(), time=time(10, 0))
        client.force_login(member("editor"))
        body = client.get(page_url(account)).content.decode()
        assert f"scheduled_date={tomorrow.date().isoformat()}&scheduled_time=10:00" in body
        assert "Free slot" in body

    def test_best_time_heatmap_when_grid_present(self, client, member, account, page_url):
        grid = [[0.0] * 24 for _ in range(7)]
        grid[1][18] = 1.0
        client.force_login(member("viewer"))
        with patch(
            "apps.channels.views.best_time_grid", return_value={"tz": "UTC", "source": "own_posts", "grid": grid}
        ):
            body = client.get(page_url(account)).content.decode()
        assert "Best times to post" in body
        assert "Tue 18:00" in body

    def test_best_time_absent_when_none(self, client, member, account, page_url):
        client.force_login(member("viewer"))
        assert "Best times to post" not in client.get(page_url(account)).content.decode()

    def test_week_goal_progress(self, client, member, make_account, make_pp, page_url):
        acct = make_account(weekly_post_goal=4)
        pp = make_pp(acct, status=PlatformPost.Status.PUBLISHED)
        pp.published_at = timezone.now()
        pp.save()
        client.force_login(member("viewer"))
        body = client.get(page_url(acct)).content.decode()
        assert "/ 4" in body


class TestManagerActions:
    def test_save_and_clear_goal(self, client, member, account, action_url):
        client.force_login(member("manager"))
        response = client.post(action_url("save_goal", account), {"weekly_post_goal": "5"})
        assert response.status_code == 302
        account.refresh_from_db()
        assert account.weekly_post_goal == 5

        client.post(action_url("save_goal", account), {"weekly_post_goal": ""})
        account.refresh_from_db()
        assert account.weekly_post_goal is None

    def test_invalid_goal_is_rejected(self, client, member, account, action_url):
        client.force_login(member("manager"))
        response = client.post(action_url("save_goal", account), {"weekly_post_goal": "500"}, HTTP_HX_REQUEST="true")
        assert response.status_code == 200
        assert "between 0 and 100" in response.content.decode()
        account.refresh_from_db()
        assert account.weekly_post_goal is None

    def test_pause_and_resume(self, client, member, account, action_url, page_url):
        client.force_login(member("manager"))
        response = client.post(action_url("set_paused", account), {"paused": "1"}, HTTP_HX_REQUEST="true")
        assert response.status_code == 200
        assert "Publishing is paused" in response.content.decode()
        account.refresh_from_db()
        assert account.publishing_paused is True

        client.post(action_url("set_paused", account), {"paused": "0"})
        account.refresh_from_db()
        assert account.publishing_paused is False

    def test_copy_schedule_replaces_slots(self, client, member, make_account, action_url):
        source, target = make_account(), make_account()
        PostingSlot.objects.create(social_account=source, day_of_week=0, time=time(9, 0))
        PostingSlot.objects.create(social_account=source, day_of_week=2, time=time(18, 30), is_active=False)
        PostingSlot.objects.create(social_account=target, day_of_week=5, time=time(7, 0))
        client.force_login(member("manager"))

        response = client.post(action_url("copy_schedule", target), {"source": str(source.id)}, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert "Copied 2 posting slots" in response.content.decode()
        slots = sorted(
            PostingSlot.objects.filter(social_account=target).values_list("day_of_week", "time", "is_active")
        )
        assert slots == [(0, time(9, 0), True), (2, time(18, 30), False)]
        assert PostingSlot.objects.filter(social_account=source).count() == 2

    def test_copy_schedule_refuses_foreign_or_self(self, client, member, make_account, other_workspace, action_url):
        target = make_account()
        foreign = make_account(ws=other_workspace)
        PostingSlot.objects.create(social_account=foreign, day_of_week=0, time=time(9, 0))
        PostingSlot.objects.create(social_account=target, day_of_week=1, time=time(9, 0))
        client.force_login(member("manager"))

        for source in (foreign, target):
            client.post(action_url("copy_schedule", target), {"source": str(source.id)})
        assert list(PostingSlot.objects.filter(social_account=target).values_list("day_of_week", flat=True)) == [1]


class TestSidebar:
    def test_channel_links_to_its_page_and_is_active(self, client, member, account, make_account, page_url):
        bad = make_account(connection_status="disconnected")
        client.force_login(member("viewer"))
        body = client.get(page_url(account)).content.decode()
        assert f'href="{page_url(account)}" class="sidebar-nav-item active"' in body
        # Unhealthy channels link to their page too, and keep Reconnect.
        assert f'href="{page_url(bad)}"' in body
        assert (
            reverse("social_accounts:reconnect", kwargs={"workspace_id": bad.workspace_id, "account_id": bad.id})
            in body
        )
