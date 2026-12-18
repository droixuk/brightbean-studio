"""The all-channels analytics overview (DROIX): figures, totals and the page."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics import overview
from apps.analytics.models import AccountInsightsSnapshot, YouTubePeriodReport
from apps.analytics.youtube_reports import YOUTUBE_SOURCE, reporting_window
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

DAYS = 7


@pytest.fixture
def workspace(db):
    org = Organization.objects.create(name="Overview Org")
    return Workspace.objects.create(organization=org, name="Overview WS")


@pytest.fixture
def owner_client(client, workspace):
    user = User.objects.create_user(
        email="overview@example.com", password="testpass123", tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.create(user=user, organization=workspace.organization, org_role=OrgMembership.OrgRole.OWNER)
    WorkspaceMembership.objects.create(
        user=user, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    client.force_login(user)
    return client


def _account(workspace, platform, name, followers=0):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform=platform,
        account_platform_id=f"{platform}-1",
        account_name=name,
        oauth_access_token="token",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        follower_count=followers,
    )


def _snap(account, metric, days_ago, value, **raw):
    AccountInsightsSnapshot.objects.create(
        social_account=account,
        metric_key=metric,
        date=timezone.now().date() - timedelta(days=days_ago),
        value=value,
        raw=raw,
    )


def _publish(workspace, account, days_ago):
    post = Post.objects.create(workspace=workspace, caption="Hello")
    return PlatformPost.objects.create(
        post=post,
        social_account=account,
        status=PlatformPost.Status.PUBLISHED,
        published_at=timezone.now() - timedelta(days=days_ago),
    )


def _row(data, account):
    return next(r for r in data["rows"] if r["account"].id == account.id)


def _url(workspace):
    return reverse("analytics:index", kwargs={"workspace_id": workspace.id})


@pytest.mark.django_db
class TestFigures:
    def test_views_are_summed_per_window_and_compared_with_the_one_before(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        _snap(facebook, "views", 0, 100)
        _snap(facebook, "views", 3, 50)
        _snap(facebook, "views", DAYS, 60)  # the newest day of the window before

        figure = _row(overview.build([facebook], DAYS), facebook)["figures"]["views"]

        assert (figure.value, figure.previous) == (150, 60)
        assert figure.delta == 150.0
        assert figure.current_series[-1] == 100 and figure.previous_series[-1] == 60
        assert figure.label == ""

    def test_a_platform_without_views_uses_its_impressions_and_says_so(self, workspace):
        linkedin = _account(workspace, "linkedin_company", "Company")
        _snap(linkedin, "impressions", 1, 40)

        figure = _row(overview.build([linkedin], DAYS), linkedin)["figures"]["views"]

        assert figure.value == 40
        assert figure.label == "Impressions"

    def test_engagements_add_up_the_platforms_engagement_counts(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        _snap(facebook, "reactions", 1, 5)
        _snap(facebook, "comments", 1, 2)
        _snap(facebook, "clicks", 2, 3)
        _snap(facebook, "views", 1, 1000)  # not an engagement

        row = _row(overview.build([facebook], DAYS), facebook)

        assert row["figures"]["engagements"].value == 10
        assert row["rate"].value == 1.0  # 10 ÷ 1000 views

    def test_new_followers_from_daily_figures_and_from_running_totals(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        threads = _account(workspace, "threads", "Threads")
        _snap(facebook, "follows", 1, 4)
        _snap(facebook, "follows", DAYS + 1, 1)
        for days_ago, total in ((DAYS + 3, 90), (DAYS, 95), (5, 100), (0, 112)):
            _snap(threads, "followers", days_ago, total)

        data = overview.build([facebook, threads], DAYS)

        assert _row(data, facebook)["figures"]["followers"].value == 4
        gained = _row(data, threads)["figures"]["followers"]
        assert (gained.value, gained.previous) == (12, 5)
        assert gained.estimated is True
        assert data["totals"]["followers"].value == 16

    def test_posts_are_counted_for_every_channel_even_without_analytics(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        discord = _account(workspace, "discord", "#news")
        _publish(workspace, facebook, 1)
        _publish(workspace, discord, 2)
        _publish(workspace, discord, DAYS + 2)

        data = overview.build([facebook, discord], DAYS)

        row = _row(data, discord)
        assert row["unavailable"]
        assert set(row["figures"]) == {"posts"}
        assert (row["figures"]["posts"].value, row["figures"]["posts"].previous) == (1, 1)
        assert data["totals"]["posts"].value == 2
        assert data["counted"] == {"views": 1, "engagements": 1, "followers": 1, "posts": 2}

    def test_followers_in_all_leave_out_channels_without_a_count(self, workspace):
        facebook = _account(workspace, "facebook", "Page", followers=900)
        threads = _account(workspace, "threads", "Threads", followers=100)
        business = _account(workspace, "google_business", "Shop")

        data = overview.build([facebook, threads, business], DAYS)

        assert (data["audience"], data["audience_channels"]) == (1000, 2)
        assert _row(data, business)["figures"]["views"].label == "Profile views"


@pytest.mark.django_db
class TestYouTubeStaysApart:
    def _youtube(self, workspace):
        youtube = _account(workspace, "youtube", "Channel", followers=5000)
        start, end = reporting_window(DAYS)
        YouTubePeriodReport.objects.create(
            social_account=youtube, start_date=start, end_date=end, metrics={"views": 777, "likes": 12}
        )
        AccountInsightsSnapshot.objects.create(
            social_account=youtube, metric_key="views", date=end, value=777, raw={"source": YOUTUBE_SOURCE}
        )
        return youtube

    def test_youtube_enters_no_total_and_gets_its_own_section(self, workspace):
        facebook = _account(workspace, "facebook", "Page", followers=900)
        _snap(facebook, "views", 1, 100)
        youtube = self._youtube(workspace)
        _publish(workspace, youtube, 1)

        data = overview.build([facebook, youtube], DAYS)

        assert data["totals"]["views"].value == 100
        assert data["counted"]["views"] == 1
        assert data["audience"] == 900
        row = _row(data, youtube)
        assert row["is_youtube"] and set(row["figures"]) == {"posts"}
        assert row["rate"] is None and row["audience"] is None
        # Its own figures are there, untouched, in the section of their own.
        (section,) = data["youtube"]
        views = next(c for c in section["cards"] if c["metric"] == "views")
        assert views["derived"].value == 777
        # Posts are BrightBean's count, so they are counted like anyone's.
        assert data["totals"]["posts"].value == 1

    def test_youtube_is_not_ranked_against_other_channels(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        _snap(facebook, "views", 1, 100)
        youtube = self._youtube(workspace)

        data = overview.build([facebook, youtube], DAYS)

        assert [b["row"]["account"].id for b in overview.ranked_bars(data["rows"], "views")] == [facebook.id]
        ordered = overview.sort_rows(data["rows"], "views")
        assert ordered[-1]["account"].id == youtube.id


@pytest.mark.django_db
class TestOrdering:
    def test_bars_are_ranked_and_scaled_to_the_largest_value_of_either_window(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        threads = _account(workspace, "threads", "Threads")
        _snap(facebook, "views", 1, 50)
        _snap(facebook, "views", DAYS + 1, 200)
        _snap(threads, "views", 1, 100)

        bars = overview.ranked_bars(overview.build([facebook, threads], DAYS)["rows"], "views")

        assert [b["row"]["account"].id for b in bars] == [threads.id, facebook.id]
        assert [(b["width"], b["previous_width"]) for b in bars] == [(50.0, 0.0), (25.0, 100.0)]

    def test_channels_without_the_figure_sort_last_in_both_directions(self, workspace):
        facebook = _account(workspace, "facebook", "Page")
        threads = _account(workspace, "threads", "Threads")
        discord = _account(workspace, "discord", "#news")
        _snap(facebook, "views", 1, 50)
        _snap(threads, "views", 1, 100)
        rows = overview.build([facebook, threads, discord], DAYS)["rows"]

        down = [r["account"].id for r in overview.sort_rows(rows, "views", descending=True)]
        up = [r["account"].id for r in overview.sort_rows(rows, "views", descending=False)]

        assert down == [threads.id, facebook.id, discord.id]
        assert up == [facebook.id, threads.id, discord.id]


@pytest.mark.django_db
class TestPage:
    def test_a_single_channel_goes_straight_to_its_own_page(self, owner_client, workspace):
        account = _account(workspace, "facebook", "Page")

        response = owner_client.get(_url(workspace))

        assert response.status_code == 302
        assert response.url == reverse(
            "analytics:account", kwargs={"workspace_id": workspace.id, "account_id": account.id}
        )

    def test_several_channels_land_on_the_overview(self, owner_client, workspace):
        facebook = _account(workspace, "facebook", "Page", followers=900)
        _account(workspace, "discord", "#news")
        _snap(facebook, "views", 1, 1234)

        response = owner_client.get(_url(workspace))

        assert response.status_code == 200
        assert [t.name for t in response.templates][0] == "analytics/overview.html"
        body = response.content.decode()
        assert "All channels" in body and "Channels compared" in body
        assert "1.2k" in body
        assert 'data-previous="[' in body
        assert response.context["days"] == 30 and response.context["metric"] == "views"

    def test_period_metric_and_sorting_come_from_the_address(self, owner_client, workspace):
        facebook = _account(workspace, "facebook", "Page")
        threads = _account(workspace, "threads", "Threads")
        _publish(workspace, threads, 1)

        response = owner_client.get(_url(workspace), {"range": "7", "metric": "posts", "sort": "name", "dir": "desc"})

        context = response.context
        assert (context["days"], context["metric"], context["sort"], context["sort_dir"]) == (
            7,
            "posts",
            "name",
            "desc",
        )
        assert [r["account"].id for r in context["rows"]] == [threads.id, facebook.id]
        assert [b["row"]["account"].id for b in context["bars"]][0] == threads.id

    def test_unknown_values_fall_back_instead_of_failing(self, owner_client, workspace):
        _account(workspace, "facebook", "Page")
        _account(workspace, "threads", "Threads")

        response = owner_client.get(_url(workspace), {"range": "abc", "metric": "nope", "sort": "nope"})

        assert response.status_code == 200
        assert (response.context["days"], response.context["metric"], response.context["sort"]) == (
            30,
            "views",
            "views",
        )

    def test_the_youtube_section_says_where_its_figures_come_from(self, owner_client, workspace):
        _account(workspace, "facebook", "Page")
        _account(workspace, "youtube", "Channel")

        body = owner_client.get(_url(workspace)).content.decode()

        assert "data-youtube-section" in body
        assert "Reported by YouTube" in body
        assert "includes no YouTube data" in body

    def test_the_account_page_offers_the_way_back_to_the_overview(self, owner_client, workspace):
        facebook = _account(workspace, "facebook", "Page")
        _account(workspace, "threads", "Threads")

        response = owner_client.get(
            reverse("analytics:account", kwargs={"workspace_id": workspace.id, "account_id": facebook.id})
        )

        assert _url(workspace) in response.content.decode()
