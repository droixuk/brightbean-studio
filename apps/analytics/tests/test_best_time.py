"""Best time to post: platform "followers online" grid first, else our own posts."""

from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone

from apps.analytics.best_time import MIN_POSTS, best_time_grid
from apps.analytics.channel_insights import save_insight
from apps.analytics.models import PostInsightsSnapshot
from apps.composer.models import PlatformPost, Post
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def account(db):
    org = Organization.objects.create(name="Best Time Org", default_timezone="UTC")
    # Tokyo has no DST, so the expected cells do not depend on today's date.
    workspace = Workspace.objects.create(organization=org, name="Best Time WS", timezone="Asia/Tokyo")
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="instagram",
        account_platform_id="ig-best-time",
        account_name="Best Time IG",
        oauth_access_token="token",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _empty_grid():
    return [[0] * 24 for _ in range(7)]


def _published(account, when, n, **metrics):
    post = Post.objects.create(workspace=account.workspace, caption=f"post {n}")
    pp = PlatformPost.objects.create(
        post=post,
        social_account=account,
        status=PlatformPost.Status.PUBLISHED,
        published_at=when,
        platform_post_id=f"p-{n}",
    )
    today = timezone.now().date()
    for key, value in metrics.items():
        # An older, smaller value too: only the latest one may count.
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key=key, date=today - timedelta(days=1), value=1)
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key=key, date=today, value=value)
    return pp


def _recent_weekday(weekday, hour):
    """A UTC datetime in the last few weeks on ``weekday`` at ``hour``."""
    now = timezone.now().astimezone(UTC)
    day = (now - timedelta(days=7)).date()
    while day.weekday() != weekday:
        day -= timedelta(days=1)
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


@pytest.mark.django_db
def test_no_data_returns_none(account):
    assert best_time_grid(account) is None


@pytest.mark.django_db
def test_platform_grid_is_normalised_and_converted_to_workspace_tz(account):
    grid = _empty_grid()
    grid[0][0] = 50  # Monday 00:00 UTC -> Monday 09:00 Tokyo
    grid[6][20] = 100  # Sunday 20:00 UTC -> Monday 05:00 Tokyo (wraps a day)
    save_insight(account, "online_followers", {"tz": "UTC", "grid": grid})

    result = best_time_grid(account)

    assert result["source"] == "platform"
    assert result["tz"] == "Asia/Tokyo"
    assert len(result["grid"]) == 7 and all(len(row) == 24 for row in result["grid"])
    assert result["grid"][0][5] == 1.0
    assert result["grid"][0][9] == 0.5
    assert result["grid"][6][20] == 0
    assert result["grid"][0][0] == 0


@pytest.mark.django_db
def test_all_zero_platform_grid_falls_back_to_own_posts(account):
    save_insight(account, "online_followers", {"tz": "UTC", "grid": _empty_grid()})
    for n in range(MIN_POSTS):
        _published(account, _recent_weekday(1, 10) - timedelta(weeks=n % 3), n, likes=10)

    result = best_time_grid(account)

    assert result is not None
    assert result["source"] == "own_posts"


@pytest.mark.django_db
def test_own_posts_grid_peaks_at_the_best_engaging_local_hour(account):
    # Tuesdays 10:00 UTC (19:00 Tokyo) do well, Fridays 02:00 UTC (11:00 Tokyo) poorly.
    for n in range(5):
        _published(account, _recent_weekday(1, 10) - timedelta(weeks=n), n, likes=100, comments=20)
    for n in range(5, 10):
        _published(account, _recent_weekday(4, 2) - timedelta(weeks=n - 5), n, likes=5)

    result = best_time_grid(account)

    assert result["source"] == "own_posts"
    assert result["tz"] == "Asia/Tokyo"
    grid = result["grid"]
    assert grid[1][19] == 1.0
    # Smoothed onto neighbouring hours, weaker further out.
    assert 0 < grid[1][21] < grid[1][20] < grid[1][19]
    assert 0 < grid[4][11] < 0.2
    assert grid[3][3] == 0


@pytest.mark.django_db
def test_own_posts_below_threshold_returns_none(account):
    for n in range(MIN_POSTS - 1):
        _published(account, _recent_weekday(2, 12) - timedelta(weeks=n), n, likes=10)
    # Posts without any metrics and old posts do not count either.
    _published(account, _recent_weekday(2, 12), 100)
    _published(account, timezone.now() - timedelta(days=400), 101, likes=10)

    assert best_time_grid(account) is None


@pytest.mark.django_db
def test_own_posts_fall_back_to_primary_metric_without_engagement(account):
    for n in range(MIN_POSTS):
        hour = 8 if n < 4 else 16
        reach = 1000 if n < 4 else 10
        _published(account, _recent_weekday(0, hour) - timedelta(weeks=n % 4), n, reach=reach)

    result = best_time_grid(account)

    assert result["source"] == "own_posts"
    assert result["grid"][0][17] == 1.0  # 08:00 UTC -> 17:00 Tokyo


@pytest.mark.django_db
def test_own_posts_runs_in_one_query(account, django_assert_num_queries):
    for n in range(MIN_POSTS):
        _published(account, _recent_weekday(1, 10) - timedelta(weeks=n), n, likes=3)
    account = SocialAccount.objects.select_related("workspace__organization").get(pk=account.pk)

    # One for the (missing) ChannelInsight, one for the post metrics.
    with django_assert_num_queries(2):
        assert best_time_grid(account) is not None
