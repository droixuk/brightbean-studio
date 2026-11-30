"""Channel page tabs: Posts / Analytics / Audience context and templates.

The tab templates are rendered directly (the way the channel page view
includes them) so these tests do not depend on the page shell.
"""

from datetime import timedelta

import pytest
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.channel_insights import save_insight
from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot
from apps.channels.tab_context import TAB_TEMPLATES, build
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

Role = WorkspaceMembership.WorkspaceRole


@pytest.fixture
def workspace(db):
    org = Organization.objects.create(name="Channel Tabs Org")
    return Workspace.objects.create(organization=org, name="Channel Tabs WS", timezone="Asia/Tokyo")


def _member(workspace, role, email):
    user = User.objects.create_user(email=email, password="testpass123", tos_accepted_at=timezone.now())
    OrgMembership.objects.create(user=user, organization=workspace.organization, org_role=OrgMembership.OrgRole.MEMBER)
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    return user


@pytest.fixture
def owner(workspace):
    return _member(workspace, Role.OWNER, "tabs-owner@example.com")


@pytest.fixture
def contributor(workspace):
    # Built-in contributors may not view analytics.
    return _member(workspace, Role.CONTRIBUTOR, "tabs-contributor@example.com")


def _account(workspace, platform="instagram"):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform=platform,
        account_platform_id=f"{platform}-tabs",
        account_name=f"Tabs {platform}",
        oauth_access_token="token",
        follower_count=1234,
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


@pytest.fixture
def account(workspace):
    return _account(workspace)


def _request(user, tab, htmx=False, **params):
    rf = RequestFactory()
    headers = {"HTTP_HX_REQUEST": "true"} if htmx else {}
    request = rf.get("/channel/", {"tab": tab, **params}, **headers)
    request.user = user
    return request


def _render(tab, request, account):
    ctx = build(tab, request, account)
    return ctx, render_to_string(TAB_TEMPLATES[tab], ctx, request=request)


def _published(account, n, permalink="", **metrics):
    post = Post.objects.create(workspace=account.workspace, caption=f"Caption {n}")
    pp = PlatformPost.objects.create(
        post=post,
        social_account=account,
        status=PlatformPost.Status.PUBLISHED,
        published_at=timezone.now() - timedelta(days=n + 1),
        platform_post_id=f"tabs-{n}",
        permalink=permalink,
    )
    for key, value in metrics.items():
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key=key, date=timezone.now().date(), value=value)
    return pp


def _account_snapshots(account, metric="reach", days=10):
    today = timezone.now().date()
    for i in range(days):
        AccountInsightsSnapshot.objects.create(
            social_account=account, metric_key=metric, date=today - timedelta(days=i), value=100 + i
        )


def test_unknown_tab_builds_nothing(account, owner):
    assert build("overview", _request(owner, "overview"), account) == {}


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------


def test_posts_empty_state(account, owner):
    ctx, html = _render("posts", _request(owner, "posts"), account)

    assert ctx["table"]["total"] == 0
    assert "No published posts yet" in html


def test_posts_list_with_metrics_permalink_and_drawer(account, owner):
    _published(account, 1, permalink="https://instagram.com/p/abc/", reach=50, likes=5)
    _published(account, 2, reach=500)

    ctx, html = _render("posts", _request(owner, "posts"), account)

    assert ctx["table"]["total"] == 2
    assert ctx["table"]["sort_key"] == "date"
    assert ctx["table"]["metric_labels"]
    assert html.count("View on platform") == 1
    assert 'href="https://instagram.com/p/abc/"' in html
    assert "data-post-url=" in html
    assert 'class="a-drawer"' in html
    # In-tab links stay on the channel page's Posts tab.
    assert "?tab=posts&range=30&sort=reach" in html
    assert 'hx-select="#analytics-post-table"' in html
    assert 'href="?range=' not in html


def test_posts_sort_filter_and_table_partial(account, owner):
    _published(account, 1, reach=50)
    _published(account, 2, reach=500)

    request = _request(owner, "posts", htmx=True, partial="table", sort="reach", dir="desc")
    ctx, html = _render("posts", request, account)

    assert ctx["tab_partial"] == "table"
    assert [r["stats"]["reach"] for r in ctx["table"]["rows"]] == [500, 50]
    assert html.lstrip().startswith('<div id="analytics-post-table">')
    assert "Published posts" not in html


def test_posts_without_analytics_permission_hide_metrics_and_drawer(account, contributor):
    _published(account, 1, permalink="https://instagram.com/p/abc/", reach=50)

    ctx, html = _render("posts", _request(contributor, "posts"), account)

    assert ctx["can_view_analytics"] is False
    assert ctx["table"]["metric_labels"] == []
    assert "data-post-url=" not in html
    assert 'class="a-drawer"' not in html
    assert "View on platform" in html


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------


def test_analytics_locked_without_permission(account, contributor):
    ctx, html = _render("analytics", _request(contributor, "analytics"), account)

    assert ctx["locked"] is True
    assert "hero_cards" not in ctx
    assert "not available to your role" in html


def test_analytics_fresh_account_shows_empty_state(account, owner):
    ctx, html = _render("analytics", _request(owner, "analytics"), account)

    assert ctx["is_fresh"] is True
    assert "is connected" in html


def test_analytics_unavailable_platform(workspace, owner):
    account = _account(workspace, "bluesky")

    ctx, html = _render("analytics", _request(owner, "analytics"), account)

    assert ctx["analytics_unavailable"] is True
    assert "aren&#x27;t available" in html or "aren't available" in html


def test_analytics_with_data_keeps_tab_in_links(account, owner):
    _account_snapshots(account)

    ctx, html = _render("analytics", _request(owner, "analytics", range="7"), account)

    assert ctx["days"] == 7
    assert ctx["hero_cards"]
    assert ctx["chart"]["metric"] == "reach"
    assert 'id="analytics-area-chart"' in html
    assert 'hx-get="?tab=analytics&range=90&partial=analytics"' in html
    assert 'hx-select="#channel-analytics-tab"' in html
    assert "?tab=analytics&range=7&chart_metric=" in html
    assert 'hx-select="#analytics-hero-chart"' in html
    assert 'href="?range=' not in html


def test_analytics_chart_partial_renders_only_the_chart(account, owner):
    _account_snapshots(account, metric="views")

    request = _request(owner, "analytics", htmx=True, partial="chart", chart_metric="views")
    ctx, html = _render("analytics", request, account)

    assert ctx["chart"]["metric"] == "views"
    assert html.lstrip().startswith('<div id="analytics-hero-chart">')
    assert "channel-analytics-tab" not in html


def test_partial_ignored_without_htmx_header(account, owner):
    _account_snapshots(account)

    ctx, html = _render("analytics", _request(owner, "analytics", partial="chart"), account)

    assert ctx["tab_partial"] == ""
    assert 'id="channel-analytics-tab"' in html


def test_google_business_analytics_shows_search_terms(workspace, owner):
    account = _account(workspace, "google_business")
    _account_snapshots(account, metric="profile_views")

    ctx, html = _render("analytics", _request(owner, "analytics"), account)

    assert 'id="analytics-search-terms"' in html


# ---------------------------------------------------------------------------
# Audience
# ---------------------------------------------------------------------------


def test_audience_locked_without_permission(account, contributor):
    ctx, html = _render("audience", _request(contributor, "audience"), account)

    assert ctx["locked"] is True
    assert "not available to your role" in html
    assert "channel-follower-growth" not in html


def test_audience_empty_states(account, owner):
    ctx, html = _render("audience", _request(owner, "audience"), account)

    assert ctx["demographics"] is None
    assert ctx["best_time"] is None
    assert "Instagram shares audience data once you have 100+ followers." in html
    assert "Not enough data yet" in html


def test_audience_demographics_percent_and_counts(account, owner):
    save_insight(
        account,
        "demographics",
        {
            "source": "followers",
            "unit": "percent",
            "age": [
                {"key": "18-24", "label": "18-24", "value": 20.0},
                {"key": "25-34", "label": "25-34", "value": 40.0},
            ],
            "gender": [
                {"key": "female", "label": "Female", "value": 60.0},
                {"key": "male", "label": "Male", "value": 40.0},
            ],
            "country": [{"key": "GB", "label": "United Kingdom", "value": 55.5}],
        },
    )

    ctx, html = _render("audience", _request(owner, "audience"), account)

    demo = ctx["demographics"]
    assert demo["audience_label"] == "Followers"
    assert [r["label"] for r in demo["age"]] == ["25-34", "18-24"]
    assert demo["age"][0]["width"] == 100 and demo["age"][1]["width"] == 50
    assert demo["age"][0]["display"] == "40%"
    assert demo["gender"][0]["share"] == 60
    assert demo["country"][0]["flag"] == "🇬🇧"
    assert demo["city"] == []
    assert "Top countries" in html and "55.5%" in html
    assert "Top cities" not in html


def test_audience_viewer_counts(workspace, owner):
    account = _account(workspace, "youtube")
    save_insight(
        account,
        "demographics",
        {"source": "viewers", "unit": "count", "country": [{"key": "US", "label": "United States", "value": 12000}]},
    )
    save_insight(
        account,
        "content_split",
        {
            "range_days": 28,
            "rows": [
                {"key": "SHORTS", "label": "Shorts", "views": 300},
                {"key": "VIDEO", "label": "Videos", "views": 100},
            ],
        },
    )

    ctx, html = _render("audience", _request(owner, "audience"), account)

    assert ctx["demographics"]["audience_label"] == "Viewers"
    assert ctx["demographics"]["country"][0]["display"] == "12,000"
    assert [r["label"] for r in ctx["content_split"]] == ["Shorts", "Videos"]
    assert ctx["content_split"][0]["share"] == 75
    assert ctx["traffic_sources"] == []
    assert "Views by content type" in html and "Last 28 days" in html
    assert "has not reported traffic sources" in html


def test_audience_best_time_heatmap_from_platform(account, owner):
    grid = [[0] * 24 for _ in range(7)]
    grid[0][0] = 10  # Monday 00:00 UTC = Monday 09:00 in Tokyo
    save_insight(account, "online_followers", {"tz": "UTC", "grid": grid})

    ctx, html = _render("audience", _request(owner, "audience"), account)

    heat = ctx["best_time"]
    assert heat["tz"] == "Asia/Tokyo"
    assert heat["best"] == ["Mon 09:00"]
    assert [r["label"] for r in heat["rows"]] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert heat["rows"][0]["cells"][9]["alpha"] == 1.0
    assert "From Instagram: when your followers are online" in html
    assert "Times in Asia/Tokyo" in html


def test_audience_follower_growth_chart_and_partial(account, owner):
    today = timezone.now().date()
    for i in range(10):
        AccountInsightsSnapshot.objects.create(
            social_account=account, metric_key="followers", date=today - timedelta(days=9 - i), value=1000 + i * 3
        )

    ctx, html = _render("audience", _request(owner, "audience", range="7"), account)
    assert ctx["growth"]["has_data"] is True
    assert ctx["growth"]["label"] == "New followers"
    assert 'id="channel-follower-growth"' in html
    assert 'hx-get="?tab=audience&range=30&partial=growth"' in html
    assert "<canvas" in html

    ctx, html = _render("audience", _request(owner, "audience", htmx=True, partial="growth", range="30"), account)
    assert ctx["tab_partial"] == "growth"
    assert "demographics" not in ctx
    assert html.strip().startswith('<section id="channel-follower-growth"')
    assert "Best time to post" not in html


# ---------------------------------------------------------------------------
# The analytics page keeps its own links
# ---------------------------------------------------------------------------


def test_analytics_page_links_unchanged(client, account, owner):
    _account_snapshots(account)
    _published(account, 1, reach=10)
    client.force_login(owner)
    url = reverse("analytics:account", kwargs={"workspace_id": account.workspace_id, "account_id": account.id})

    response = client.get(url)
    html = response.content.decode()
    assert response.status_code == 200
    assert 'hx-get="?range=30&chart_metric=' in html
    assert 'hx-get="?range=30&sort=' in html
    assert "?tab=" not in html
    assert "View on platform" not in html
    assert ".a-drawer {" in html

    response = client.get(url, {"partial": "table", "sort": "reach"}, HTTP_HX_REQUEST="true")
    assert response.content.decode().lstrip().startswith('<div id="analytics-post-table">')
