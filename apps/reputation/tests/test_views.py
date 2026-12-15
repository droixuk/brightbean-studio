"""The Reputation page and its settings."""

import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.reputation.models import BrandMonitor, Mention, MutedThread

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner_client(client, owner):
    client.force_login(owner)
    return client


@pytest.fixture
def viewer_client(client, django_user_model, organization, workspace):
    """A client-role member: may look at analytics, may not use the inbox or change settings."""
    viewer = django_user_model.objects.create_user(
        email="viewer@example.com", password="x" * 12, name="Viewer", tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.create(user=viewer, organization=organization, org_role="member")
    WorkspaceMembership.objects.create(user=viewer, workspace=workspace, workspace_role="viewer")
    client.force_login(viewer)
    return client


def _url(name, workspace, **kwargs):
    return reverse(f"reputation:{name}", kwargs={"workspace_id": workspace.id, **kwargs})


def _mention(workspace, platform_id, **fields):
    defaults = {
        "kind": Mention.Kind.POST,
        "source": Mention.Source.SEARCH,
        "thread_id": platform_id,
        "thread_title": "Is Acme any good?",
        "community": "handhelds",
        "author": "alice",
        "title": "Is Acme any good?",
        "body": "Thinking of buying from Acme <b>today</b>.",
        "url": "https://www.reddit.com/r/handhelds/comments/p1/",
        "matched_terms": ["acme"],
        "published_at": timezone.now() - timedelta(hours=2),
    }
    return Mention.objects.create(workspace=workspace, platform_id=platform_id, **{**defaults, **fields})


def _messages(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def test_the_page_asks_for_terms_before_anything_else(owner_client, workspace):
    response = owner_client.get(_url("index", workspace))

    assert response.status_code == 200
    assert b"Tell Brightbean what to look for" in response.content
    assert BrandMonitor.objects.filter(workspace=workspace).exists()


def test_new_mentions_are_listed_with_the_term_highlighted(owner_client, workspace, monitor, reddit_account):
    _mention(workspace, "t3_p1")
    _mention(workspace, "t3_p2", title="Reviewed already", status=Mention.Status.REVIEWED)

    response = owner_client.get(_url("index", workspace))
    html = response.content.decode()

    assert 'Is <mark class="reputation-mark">Acme</mark> any good?' in html
    # The body is escaped before the term is marked.
    assert "&lt;b&gt;today&lt;/b&gt;" in html
    assert "Reviewed already" not in html
    assert "Open on Reddit" in html
    assert 'href="https://www.reddit.com/r/handhelds/comments/p1/"' in html


def test_filters_narrow_the_list(owner_client, workspace, monitor, reddit_account):
    _mention(workspace, "t3_a", title="In handhelds", community="handhelds")
    _mention(workspace, "t3_b", title="In retro", community="retro", sentiment=Mention.Sentiment.NEGATIVE)
    _mention(
        workspace,
        "t1_c",
        kind=Mention.Kind.COMMENT,
        title="",
        body="A comment naming the shop",
        thread_id="t3_a",
        matched_terms=["acme.example"],
    )

    def titles(query):
        html = owner_client.get(_url("index", workspace) + query).content.decode()
        return [text for text in ("In handhelds", "In retro", "A comment naming the shop") if text in html]

    assert titles("") == ["In handhelds", "In retro", "A comment naming the shop"]
    assert titles("?community=retro") == ["In retro"]
    assert titles("?sentiment=negative") == ["In retro"]
    assert titles("?kind=comment") == ["A comment naming the shop"]
    assert titles("?term=acme.example") == ["A comment naming the shop"]
    assert titles("?thread=t3_a") == ["In handhelds", "A comment naming the shop"]
    assert titles("?status=reviewed") == []


def test_a_link_to_one_discussion_shows_reviewed_mentions_too(owner_client, workspace, monitor, reddit_account):
    _mention(workspace, "t3_a", title="Seen before", status=Mention.Status.REVIEWED)

    html = owner_client.get(_url("index", workspace) + "?thread=t3_a").content.decode()

    assert "Seen before" in html
    assert "Showing one discussion" in html


def test_marking_a_mention_reviewed_and_back(owner_client, owner, workspace, monitor):
    mention = _mention(workspace, "t3_p1")
    url = _url("set_status", workspace, mention_id=mention.id)
    back = _url("index", workspace) + "?community=handhelds"

    response = owner_client.post(url, {"status": "reviewed", "next": back})

    assert response.status_code == 302 and response["Location"] == back
    mention.refresh_from_db()
    assert (mention.status, mention.reviewed_by) == (Mention.Status.REVIEWED, owner)
    assert mention.reviewed_at is not None

    owner_client.post(url, {"status": "new"})
    mention.refresh_from_db()
    assert (mention.status, mention.reviewed_by, mention.reviewed_at) == (Mention.Status.NEW, None, None)

    assert owner_client.post(url, {"status": "nonsense"}).status_code == 400


def test_the_return_address_cannot_leave_the_page(owner_client, workspace, monitor):
    mention = _mention(workspace, "t3_p1")
    url = _url("set_status", workspace, mention_id=mention.id)

    for target in ("https://evil.example/", "//evil.example/", "/workspace/other/"):
        response = owner_client.post(url, {"status": "reviewed", "next": target})
        assert response["Location"] == _url("index", workspace)


def test_a_mention_can_be_marked_upvoted_and_back(owner_client, owner, workspace, monitor):
    mention = _mention(workspace, "t3_p1")
    other = _mention(workspace, "t3_p2", title="Not this one")
    url = _url("set_upvoted", workspace, mention_id=mention.id)

    response = owner_client.post(url, {"upvoted": "1", "next": _url("index", workspace) + "?status=all"})
    assert response.url == _url("index", workspace) + f"?status=all#mention-{mention.id}"
    mention.refresh_from_db()
    assert mention.upvoted_at is not None and mention.upvoted_by == owner
    # It still waits for someone to deal with it.
    assert mention.status == "new"

    page = owner_client.get(_url("index", workspace), {"status": "upvoted"})
    assert [m.pk for m in page.context["page"].object_list] == [mention.pk]
    assert ("upvoted", "Upvoted", 1) in page.context["tabs"]
    assert ("all", "All", 2) in page.context["tabs"]
    assert other.upvoted_at is None

    owner_client.post(url, {"upvoted": "0"})
    mention.refresh_from_db()
    assert mention.upvoted_at is None and mention.upvoted_by is None


def test_terms_carry_the_logo_of_their_site(owner_client, workspace, monitor):
    monitor.domain_icons = {
        "acme.example": {"url": "https://acme.example/i.png", "checked_at": "2026-06-01T12:00:00+00:00"}
    }
    monitor.save()
    _mention(workspace, "t3_p1", matched_terms=["acme", "old-term"])

    page = owner_client.get(_url("index", workspace))

    assert page.context["page"].object_list[0].term_labels == [("acme", "https://acme.example/i.png"), ("old-term", "")]
    assert page.content.decode().count('src="https://acme.example/i.png"') == 1


def test_the_page_has_no_inline_event_handlers(owner_client, workspace, monitor):
    # The Content Security Policy blocks them in production, without a word.
    _mention(workspace, "t3_p1")
    for name in ("index", "settings"):
        html = owner_client.get(_url(name, workspace)).content.decode()
        main = html[html.index("<main") :]
        assert not re.search(r"\son(change|click|submit|input|error|load)=", main), name


def test_mark_all_reviewed_follows_the_filters(owner_client, workspace, monitor):
    _mention(workspace, "t3_a", community="handhelds")
    _mention(workspace, "t3_b", community="retro")

    response = owner_client.post(_url("review_all", workspace) + "?community=retro")

    assert response.status_code == 302
    assert Mention.objects.get(platform_id="t3_b").status == Mention.Status.REVIEWED
    assert Mention.objects.get(platform_id="t3_a").status == Mention.Status.NEW


def test_muting_and_unmuting_a_thread(owner_client, owner, workspace, monitor, reddit_account):
    _mention(workspace, "t3_p1")

    owner_client.post(_url("mute_thread", workspace), {"thread_id": "t3_p1"})

    muted = MutedThread.objects.get(workspace=workspace)
    assert (muted.thread_id, muted.title, muted.muted_by) == ("t3_p1", "Is Acme any good?", owner)
    html = owner_client.get(_url("index", workspace)).content.decode()
    assert "Muted thread" in html and "Unmute thread" in html

    owner_client.post(_url("mute_thread", workspace), {"thread_id": "t3_p1"})
    assert MutedThread.objects.filter(workspace=workspace).count() == 1

    owner_client.post(_url("unmute_thread", workspace), {"thread_id": "t3_p1"})
    assert not MutedThread.objects.filter(workspace=workspace).exists()

    assert owner_client.post(_url("mute_thread", workspace), {"thread_id": "t3_unknown"}).status_code == 404


def test_check_now_queues_a_check_and_then_waits(owner_client, workspace, monitor, reddit_account):
    with patch("apps.reputation.views.check_brand_monitor") as queued:
        response = owner_client.post(_url("check_now", workspace))
        assert "Checking now" in _messages(response)[0]
        queued.assert_called_once_with(str(monitor.pk))
        monitor.refresh_from_db()
        assert monitor.check_requested_at is not None

        response = owner_client.post(_url("check_now", workspace))
        assert "already on its way" in _messages(response)[-1]

        BrandMonitor.objects.filter(pk=monitor.pk).update(
            check_requested_at=None, last_checked_at=timezone.now() - timedelta(minutes=3)
        )
        response = owner_client.post(_url("check_now", workspace))
        assert "a few minutes ago" in _messages(response)[-1]
        assert queued.call_count == 1


def test_saving_settings_cleans_what_was_typed(owner_client, workspace):
    with patch("apps.reputation.views.check_brand_monitor") as queued:
        response = owner_client.post(
            _url("settings", workspace),
            {
                "keywords": "Acme\nacme\n  Acme Store ",
                "domains": "https://www.Acme.example/shop, shop.example",
                "subreddits": "r/handhelds\n/r/Retro\nhandhelds",
                "ignored_authors": "u/Acme_Dave",
                "check_interval_hours": "6",
                "is_enabled": "on",
            },
        )

    assert response.status_code == 302 and response["Location"] == _url("index", workspace)
    monitor = BrandMonitor.objects.get(workspace=workspace)
    assert monitor.keywords == ["Acme", "Acme Store"]
    assert monitor.domains == ["acme.example", "shop.example"]
    assert monitor.subreddits == ["handhelds", "Retro"]
    assert monitor.ignored_authors == ["Acme_Dave"]
    assert (monitor.check_interval_hours, monitor.is_enabled) == (6, True)
    # New terms: collect the backlog quietly, and soon.
    assert monitor.baseline_pending is True
    queued.assert_called_once_with(str(monitor.pk))


def test_saving_without_new_terms_keeps_notifications_on(owner_client, workspace, monitor):
    with patch("apps.reputation.views.check_brand_monitor") as queued:
        owner_client.post(
            _url("settings", workspace),
            {
                "keywords": "acme",
                "domains": "acme.example",
                "subreddits": "handhelds\nretro",
                "ignored_authors": "",
                "check_interval_hours": "12",
                "is_enabled": "on",
            },
        )

    monitor.refresh_from_db()
    assert monitor.baseline_pending is False
    assert monitor.subreddits == ["handhelds", "retro"]
    assert monitor.check_interval_hours == 12
    queued.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("domains", "not a domain", "is not a domain name"),
        ("subreddits", "r/this has spaces", "is not a subreddit name"),
        ("ignored_authors", "u/a b", "is not a Reddit username"),
        ("keywords", "x", "between 2 and 60 characters"),
    ],
)
def test_settings_say_what_is_wrong(owner_client, workspace, monitor, field, value, message):
    data = {
        "keywords": "acme",
        "domains": "",
        "subreddits": "",
        "ignored_authors": "",
        "check_interval_hours": "6",
        "is_enabled": "on",
        field: value,
    }

    response = owner_client.post(_url("settings", workspace), data)

    assert response.status_code == 200
    assert message in response.content.decode()
    monitor.refresh_from_db()
    assert monitor.keywords == ["acme"] and monitor.subreddits == ["handhelds"]


def test_settings_suggest_subreddits_where_mentions_were_found(owner_client, workspace, monitor, reddit_account):
    _mention(workspace, "t3_a", community="retro")
    _mention(workspace, "t3_b", community="handhelds")

    html = owner_client.get(_url("settings", workspace)).content.decode()
    assert "+ r/retro" in html and "+ r/handhelds" not in html

    owner_client.post(_url("add_subreddit", workspace), {"subreddit": "retro"})
    monitor.refresh_from_db()
    assert monitor.subreddits == ["handhelds", "retro"]
    assert monitor.baseline_pending is False


def test_a_viewer_can_read_but_not_act_or_configure(viewer_client, workspace, monitor, reddit_account):
    mention = _mention(workspace, "t3_p1")

    response = viewer_client.get(_url("index", workspace))
    assert (response.status_code, response.get("Location")) == (200, None)
    html = response.content.decode()
    assert "Is <mark" in html
    assert "Mark reviewed" not in html and "Check now" not in html and ">Settings<" not in html.replace("\n", "")

    assert (
        viewer_client.post(_url("set_status", workspace, mention_id=mention.id), {"status": "reviewed"}).status_code
        == 403
    )
    assert (
        viewer_client.post(_url("set_upvoted", workspace, mention_id=mention.id), {"upvoted": "1"}).status_code == 403
    )
    assert viewer_client.post(_url("mute_thread", workspace), {"thread_id": "t3_p1"}).status_code == 403
    assert viewer_client.post(_url("check_now", workspace)).status_code == 403
    assert viewer_client.get(_url("settings", workspace)).status_code == 403


@pytest.mark.parametrize(("role", "allowed"), [("manager", True), ("editor", False)])
def test_managers_can_configure_and_editors_cannot(
    client, django_user_model, organization, workspace, monitor, role, allowed
):
    member = django_user_model.objects.create_user(
        email=f"{role}@example.com", password="x" * 12, name=role, tos_accepted_at=timezone.now()
    )
    OrgMembership.objects.create(user=member, organization=organization, org_role="admin")
    WorkspaceMembership.objects.create(user=member, workspace=workspace, workspace_role=role)
    client.force_login(member)

    page = client.get(_url("index", workspace))
    assert page.status_code == 200
    assert page.context["can_configure"] is allowed
    assert (_url("settings", workspace) in page.content.decode()) is allowed

    assert client.get(_url("settings", workspace)).status_code == (200 if allowed else 403)
    added = client.post(_url("add_subreddit", workspace), {"subreddit": "somewhere_new"})
    assert added.status_code == (302 if allowed else 403)
    monitor.refresh_from_db()
    assert ("somewhere_new" in monitor.subreddits) is allowed


def test_another_workspaces_mentions_are_out_of_reach(owner_client, organization, workspace, monitor):
    from apps.workspaces.models import Workspace

    other = Workspace.objects.create(name="Other", organization=organization)
    foreign = _mention(other, "t3_x", title="Not yours")

    assert (
        owner_client.post(_url("set_status", workspace, mention_id=foreign.id), {"status": "reviewed"}).status_code
        == 404
    )
    assert "Not yours" not in owner_client.get(_url("index", workspace)).content.decode()
    assert owner_client.get(_url("index", other)).status_code == 403


def test_signed_out_visitors_are_sent_to_log_in(client, workspace):
    response = client.get(_url("index", workspace))
    assert response.status_code == 302 and "/accounts/login/" in response["Location"]


def test_the_sidebar_link_shows_the_count_of_new_mentions(owner_client, workspace, monitor, reddit_account):
    _mention(workspace, "t3_a")
    _mention(workspace, "t3_b")
    _mention(workspace, "t3_muted")
    MutedThread.objects.create(workspace=workspace, thread_id="t3_muted")

    response = owner_client.get(_url("index", workspace))

    assert response.context["sidebar_show_reputation"] is True
    assert response.context["sidebar_new_mentions_count"] == 2
    assert _url("index", workspace) in response.content.decode()


def test_the_sidebar_link_is_hidden_where_it_could_do_nothing(owner_client, workspace):
    response = owner_client.get(reverse("notifications:list"))
    assert response.context["sidebar_show_reputation"] is False
