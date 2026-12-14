"""One check for brand mentions: what is kept, what is left out, who is told."""

from datetime import timedelta

import pytest

from apps.notifications.models import Notification
from apps.reputation.models import BrandMonitor, Mention, MutedThread
from apps.reputation.monitor import NO_REDDIT_ACCOUNT, check_monitor, run_due_checks

from .conftest import NOW, FakeReddit, comment, post

pytestmark = pytest.mark.django_db


def _ids(workspace, **filters):
    return sorted(Mention.objects.filter(workspace=workspace, **filters).values_list("platform_id", flat=True))


def test_posts_found_by_search_and_by_domain_are_stored_once(monitor, reddit_account, owner, use_reddit):
    found = post("t3_p1", "Is Acme any good?", body="Thinking of buying a handheld.", num_comments=0)
    linked = post("t3_p2", "New handheld", link_url="https://acme.example/p/1", subreddit="retro")
    fake = use_reddit(FakeReddit(search=[found, linked], domain=[linked]))

    stats = check_monitor(monitor, now=NOW)

    assert ("search", '"acme" OR "acme.example"') in fake.calls
    assert ("domain", "acme.example") in fake.calls
    assert _ids(monitor.workspace) == ["t3_p1", "t3_p2"]
    first = Mention.objects.get(platform_id="t3_p1")
    assert (first.kind, first.source, first.community, first.author) == ("post", "search", "handhelds", "alice")
    assert first.matched_terms == ["acme"]
    assert first.status == Mention.Status.NEW
    assert Mention.objects.get(platform_id="t3_p2").matched_terms == ["acme", "acme.example"]
    assert stats["new"] == 2
    monitor.refresh_from_db()
    assert monitor.last_checked_at == NOW
    assert monitor.last_error == ""
    assert monitor.check_started_at is None


def test_a_search_result_without_the_words_is_kept_and_says_so(monitor, reddit_account, use_reddit):
    # Reddit's search reads the text inside images.
    use_reddit(FakeReddit(search=[post("t3_img", "W support, price matched before shipping")]))

    check_monitor(monitor, now=NOW)

    mention = Mention.objects.get(platform_id="t3_img")
    assert mention.matched_terms == []
    assert mention.source == Mention.Source.SEARCH


def test_only_comments_that_match_are_kept_from_a_watched_subreddit(monitor, reddit_account, use_reddit):
    fake = use_reddit(
        FakeReddit(
            stream=[
                comment("t1_c1", "Acme is pretty solid - used them a few times"),
                comment("t1_c2", "I bought mine elsewhere"),
                comment("t1_c3", "got it from acme.example last year", thread="t3_other", title="Other thread"),
            ]
        )
    )

    stats = check_monitor(monitor, now=NOW)

    assert _ids(monitor.workspace) == ["t1_c1", "t1_c3"]
    mention = Mention.objects.get(platform_id="t1_c1")
    assert (mention.kind, mention.source, mention.thread_id, mention.thread_title) == (
        "comment",
        "subreddit",
        "t3_p1",
        "A thread",
    )
    assert stats["comments_read"] == 3
    stream_call = next(call for call in fake.calls if call[0] == "stream")
    assert stream_call[1] == ("handhelds",)
    # The first read goes back a day (and a little, for listings that lag).
    assert stream_call[2] == NOW - timedelta(hours=24, minutes=10)
    monitor.refresh_from_db()
    assert monitor.comments_read_until == NOW


def test_the_next_check_reads_comments_from_where_the_last_one_stopped(monitor, reddit_account, use_reddit):
    monitor.comments_read_until = NOW - timedelta(hours=6)
    monitor.save()
    fake = use_reddit(FakeReddit())

    check_monitor(monitor, now=NOW)

    assert next(call for call in fake.calls if call[0] == "stream")[2] == NOW - timedelta(hours=6, minutes=10)


def test_what_we_wrote_ourselves_is_not_a_mention(monitor, reddit_account, use_reddit):
    monitor.ignored_authors = ["Acme_Dave"]
    monitor.save()
    use_reddit(
        FakeReddit(
            search=[
                post("t3_own", "Acme review", author="acme_store"),
                post("t3_staff", "Acme news", author="acme_dave"),
                post("t3_gone", "Acme?", author="[deleted]"),
                post("t3_real", "Acme question"),
            ],
            stream=[comment("t1_bot", "Acme rule reminder", author="AutoModerator")],
        )
    )

    check_monitor(monitor, now=NOW)

    assert _ids(monitor.workspace) == ["t3_real"]


def test_old_posts_are_left_out(monitor, reddit_account, use_reddit, settings):
    settings.REPUTATION_BACKLOG_DAYS = 30
    use_reddit(
        FakeReddit(
            search=[post("t3_old", "Acme in 2024", age=timedelta(days=31)), post("t3_new", "Acme now")],
        )
    )

    check_monitor(monitor, now=NOW)

    assert _ids(monitor.workspace) == ["t3_new"]


def test_comments_in_a_connected_subreddit_are_left_to_the_inbox(monitor, reddit_account, use_reddit):
    monitor.subreddits = ["handhelds", "AcmeOfficial"]
    monitor.save()
    use_reddit(
        FakeReddit(
            search=[post("t3_ours", "Acme AMA", subreddit="AcmeOfficial", num_comments=3)],
            stream=[comment("t1_in", "love Acme", subreddit="acmeofficial"), comment("t1_out", "love Acme")],
        )
    )

    check_monitor(monitor, now=NOW)

    # The post is a mention; its comments and the comment made there are not read here.
    assert _ids(monitor.workspace) == ["t1_out", "t3_ours"]


def test_replies_under_a_post_that_mentions_the_brand_are_collected(monitor, reddit_account, use_reddit):
    thread = post("t3_p1", "Did anybody buy from Acme?", num_comments=2)
    fake = use_reddit(
        FakeReddit(
            search=[thread],
            threads={
                "t3_p1": [
                    comment("t1_r1", "Yes, twice. No problems.", title="Did anybody buy from Acme?"),
                    comment("t1_r2", "Acme were fine for me", title="Did anybody buy from Acme?"),
                    comment("t1_r3", "we are happy to help", author="acme_store"),
                ]
            },
        )
    )

    stats = check_monitor(monitor, now=NOW)

    assert ("thread", "t3_p1") in fake.calls
    assert _ids(monitor.workspace) == ["t1_r1", "t1_r2", "t3_p1"]
    quiet = Mention.objects.get(platform_id="t1_r1")
    assert (quiet.source, quiet.matched_terms) == ("thread", [])
    assert Mention.objects.get(platform_id="t1_r2").matched_terms == ["acme"]
    assert Mention.objects.get(platform_id="t3_p1").comments_read_at_count == 2
    assert stats["threads_read"] == 1


def test_under_a_post_that_only_mentions_the_brand_in_passing_only_naming_replies_are_kept(
    monitor, reddit_account, use_reddit
):
    thread = post("t3_p1", "Best place to buy a handheld?", body="Acme, or somewhere else?", num_comments=2)
    fake = use_reddit(
        FakeReddit(
            search=[thread],
            threads={
                "t3_p1": [
                    comment("t1_r1", "I got mine at the mall."),
                    comment("t1_r2", "Acme is pretty solid, used them a few times"),
                ]
            },
        )
    )

    check_monitor(monitor, now=NOW)

    assert ("thread", "t3_p1") in fake.calls
    assert _ids(monitor.workspace) == ["t1_r2", "t3_p1"]
    assert Mention.objects.get(platform_id="t1_r2").source == Mention.Source.THREAD


def test_falling_behind_a_busy_subreddit_is_reported_but_not_on_the_first_read(monitor, reddit_account, use_reddit):
    use_reddit(FakeReddit(complete=False))
    assert check_monitor(monitor, now=NOW)["comments_complete"] is True

    use_reddit(FakeReddit(complete=False))
    assert check_monitor(monitor, now=NOW + timedelta(hours=6))["comments_complete"] is False


def test_a_thread_is_read_again_only_when_it_has_new_comments(monitor, reddit_account, use_reddit):
    use_reddit(FakeReddit(search=[post("t3_p1", "Acme?", num_comments=2)]))
    check_monitor(monitor, now=NOW)

    same = use_reddit(FakeReddit(search=[post("t3_p1", "Acme?", num_comments=2)]))
    check_monitor(monitor, now=NOW + timedelta(hours=6))
    assert not [call for call in same.calls if call[0] == "thread"]

    grown = use_reddit(
        FakeReddit(
            search=[post("t3_p1", "Acme?", num_comments=3)],
            threads={"t3_p1": [comment("t1_late", "late reply", age=timedelta(0))]},
        )
    )
    check_monitor(monitor, now=NOW + timedelta(hours=12))
    assert [call for call in grown.calls if call[0] == "thread"] == [("thread", "t3_p1")]
    assert "t1_late" in _ids(monitor.workspace)


def test_muted_and_old_threads_are_not_read(monitor, reddit_account, use_reddit, settings):
    settings.REPUTATION_FOLLOW_THREAD_DAYS = 7
    MutedThread.objects.create(workspace=monitor.workspace, thread_id="t3_muted")
    fake = use_reddit(
        FakeReddit(
            search=[
                post("t3_muted", "Acme drama", num_comments=40),
                post("t3_stale", "Acme last month", num_comments=5, age=timedelta(days=8)),
            ]
        )
    )

    check_monitor(monitor, now=NOW)

    assert not [call for call in fake.calls if call[0] == "thread"]


def test_new_mentions_notify_owners_and_managers_once_a_thread(monitor, reddit_account, owner, use_reddit):
    use_reddit(
        FakeReddit(
            search=[post("t3_p1", "Did anybody buy from Acme?", num_comments=2)],
            threads={
                "t3_p1": [
                    comment("t1_r1", "Yes, twice.", title="Did anybody buy from Acme?"),
                    comment("t1_r2", "Acme were fine", title="Did anybody buy from Acme?"),
                ]
            },
            stream=[comment("t1_c9", "acme shipped fast", thread="t3_else", title="Elsewhere", subreddit="retro")],
        )
    )

    check_monitor(monitor, now=NOW)

    notes = list(Notification.objects.filter(user=owner).order_by("created_at"))
    assert sorted(note.title for note in notes) == ["3 new mentions in r/handhelds", "New mention in r/retro"]
    thread_note = next(note for note in notes if note.title.startswith("3"))
    assert thread_note.event_type == "brand_mention"
    assert thread_note.data["action_url"].endswith(f"/workspace/{monitor.workspace_id}/reputation/?thread=t3_p1")
    assert "Did anybody buy from Acme?" in thread_note.body


def test_the_first_check_of_new_terms_notifies_nobody(monitor, reddit_account, owner, use_reddit):
    monitor.baseline_pending = True
    monitor.save()
    use_reddit(FakeReddit(search=[post("t3_p1", "Acme backlog")]))

    check_monitor(monitor, now=NOW)

    assert _ids(monitor.workspace) == ["t3_p1"]
    assert not Notification.objects.filter(user=owner).exists()
    monitor.refresh_from_db()
    assert monitor.baseline_pending is False

    use_reddit(FakeReddit(search=[post("t3_p1", "Acme backlog"), post("t3_p2", "Acme again", age=timedelta(0))]))
    check_monitor(monitor, now=NOW + timedelta(hours=6))
    assert Notification.objects.filter(user=owner).count() == 1


def test_a_muted_thread_collects_mentions_without_notifying(monitor, reddit_account, owner, use_reddit):
    MutedThread.objects.create(workspace=monitor.workspace, thread_id="t3_p1")
    use_reddit(FakeReddit(stream=[comment("t1_c1", "Acme again", thread="t3_p1")]))

    check_monitor(monitor, now=NOW)

    assert _ids(monitor.workspace) == ["t1_c1"]
    assert not Notification.objects.filter(user=owner).exists()


def test_a_mention_already_stored_is_not_announced_again(monitor, reddit_account, owner, use_reddit):
    use_reddit(FakeReddit(search=[post("t3_p1", "Acme?")]))
    check_monitor(monitor, now=NOW)
    Mention.objects.filter(platform_id="t3_p1").update(status=Mention.Status.REVIEWED)

    use_reddit(FakeReddit(search=[post("t3_p1", "Acme?", num_comments=0)]))
    check_monitor(monitor, now=NOW + timedelta(hours=6))

    assert Notification.objects.filter(user=owner).count() == 1
    assert Mention.objects.get(platform_id="t3_p1").status == Mention.Status.REVIEWED


def test_a_failure_part_way_keeps_what_was_found_and_says_what_happened(monitor, reddit_account, owner, use_reddit):
    monitor.comments_read_until = NOW - timedelta(hours=6)
    monitor.baseline_pending = True
    monitor.save()
    use_reddit(FakeReddit(search=[post("t3_p1", "Acme?")], fail_on="stream"))

    check_monitor(monitor, now=NOW)

    assert _ids(monitor.workspace) == ["t3_p1"]
    monitor.refresh_from_db()
    assert "HTTP 500" in monitor.last_error
    assert monitor.last_checked_at == NOW
    # The comments were not read, so the next check starts from the same place,
    # and an unfinished first look is still a first look.
    assert monitor.comments_read_until == NOW - timedelta(hours=6)
    assert monitor.baseline_pending is True
    assert monitor.check_started_at is None


def test_without_a_reddit_account_the_check_says_so(monitor, use_reddit):
    fake = use_reddit(FakeReddit())

    check_monitor(monitor, now=NOW)

    monitor.refresh_from_db()
    assert monitor.last_error == NO_REDDIT_ACCOUNT
    assert fake.calls == []
    # Still due: the first real check must not wait a whole interval once an
    # account is connected.
    assert monitor.last_checked_at is None
    assert monitor.is_due(NOW + timedelta(minutes=15))


def test_the_first_check_follows_soon_after_reddit_is_connected(monitor, use_reddit):
    fake = use_reddit(FakeReddit(search=[post("t3_p1", "Acme?")]))
    assert run_due_checks(now=NOW) == 1
    assert fake.calls == []

    from apps.social_accounts.models import SocialAccount

    SocialAccount.objects.create(
        workspace=monitor.workspace,
        platform="reddit",
        account_platform_id="t5_own",
        account_handle="r/AcmeOfficial",
        oauth_access_token="ca_abc123:acme_store",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    assert run_due_checks(now=NOW + timedelta(minutes=15)) == 1
    assert _ids(monitor.workspace) == ["t3_p1"]
    monitor.refresh_from_db()
    assert monitor.last_error == "" and monitor.last_checked_at == NOW + timedelta(minutes=15)


def test_a_check_already_running_is_not_started_twice(monitor, reddit_account, use_reddit):
    BrandMonitor.objects.filter(pk=monitor.pk).update(check_started_at=NOW - timedelta(minutes=5))
    fake = use_reddit(FakeReddit())

    assert check_monitor(monitor, now=NOW) is None
    assert fake.calls == []

    # A claim that old belongs to a check that died.
    BrandMonitor.objects.filter(pk=monitor.pk).update(check_started_at=NOW - timedelta(minutes=31))
    assert check_monitor(monitor, now=NOW) is not None


def test_run_due_checks_respects_each_workspaces_interval(monitor, reddit_account, use_reddit):
    fake = use_reddit(FakeReddit())
    monitor.check_interval_hours = 6
    monitor.last_checked_at = NOW - timedelta(hours=5)
    monitor.save()

    assert run_due_checks(now=NOW) == 0
    assert run_due_checks(now=NOW + timedelta(hours=1)) == 1
    assert fake.calls

    # "Check now" does not wait for the interval.
    BrandMonitor.objects.filter(pk=monitor.pk).update(check_requested_at=NOW)
    assert run_due_checks(now=NOW + timedelta(hours=2)) == 1
    monitor.refresh_from_db()
    assert monitor.check_requested_at is None


def test_run_due_checks_skips_disabled_and_empty_monitors(monitor, reddit_account, use_reddit):
    fake = use_reddit(FakeReddit())
    monitor.is_enabled = False
    monitor.save()
    assert run_due_checks(now=NOW) == 0

    monitor.is_enabled = True
    monitor.keywords = []
    monitor.domains = []
    monitor.save()
    assert run_due_checks(now=NOW) == 0
    assert fake.calls == []


def test_an_unexpected_error_releases_the_claim(monitor, reddit_account, monkeypatch):
    def boom(platform, credentials):
        raise RuntimeError("boom")

    monkeypatch.setattr("apps.reputation.monitor.get_provider", boom)

    check_monitor(monitor, now=NOW)

    monitor.refresh_from_db()
    assert monitor.check_started_at is None
    assert "unexpected error" in monitor.last_error
