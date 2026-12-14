from datetime import UTC, datetime, timedelta

import pytest

from apps.reputation.models import BrandMonitor
from apps.social_accounts.models import SocialAccount
from providers.reddit import RedditItem

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Test WS", organization=organization)


@pytest.fixture
def owner(user, organization, workspace):
    from apps.members.models import OrgMembership, WorkspaceMembership

    OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="owner")
    return user


@pytest.fixture
def reddit_account(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="reddit",
        account_platform_id="t5_own",
        account_name="Acme community",
        account_handle="r/AcmeOfficial",
        oauth_access_token="ca_abc123:acme_store",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


@pytest.fixture
def monitor(workspace):
    return BrandMonitor.objects.create(
        workspace=workspace,
        keywords=["acme"],
        domains=["acme.example"],
        subreddits=["handhelds"],
        baseline_pending=False,
    )


def post(name, title, *, body="", author="alice", subreddit="handhelds", age=timedelta(hours=1), **extra):
    return RedditItem(
        kind="post",
        id=name,
        thread_id=name,
        thread_title=title,
        subreddit=subreddit,
        author=author,
        title=title,
        body=body,
        url=f"https://www.reddit.com/r/{subreddit}/comments/{name[3:]}/",
        link_url=extra.pop("link_url", ""),
        created_at=NOW - age,
        num_comments=extra.pop("num_comments", 0),
    )


def comment(
    name, body, *, thread="t3_p1", title="A thread", author="bob", subreddit="handhelds", age=timedelta(hours=1)
):
    return RedditItem(
        kind="comment",
        id=name,
        thread_id=thread,
        thread_title=title,
        subreddit=subreddit,
        author=author,
        title="",
        body=body,
        url=f"https://www.reddit.com/r/{subreddit}/comments/{thread[3:]}/x/{name[3:]}/",
        link_url="",
        created_at=NOW - age,
    )


class FakeReddit:
    """Stands in for the Reddit provider: answers from lists, records what was asked."""

    def __init__(self, *, search=(), domain=(), stream=(), threads=None, complete=True, fail_on=None):
        self.search = list(search)
        self.domain = list(domain)
        self.stream = list(stream)
        self.threads = threads or {}
        self.complete = complete
        self.fail_on = fail_on
        self.calls: list[tuple] = []

    def _maybe_fail(self, name):
        if self.fail_on == name:
            from providers.exceptions import APIError

            raise APIError("Reddit answered HTTP 500", platform="reddit")

    def search_posts(self, token, query, **kwargs):
        self.calls.append(("search", query))
        self._maybe_fail("search")
        return list(self.search)

    def domain_posts(self, token, domain, **kwargs):
        self.calls.append(("domain", domain))
        self._maybe_fail("domain")
        return list(self.domain)

    def subreddit_comments(self, token, subreddits, *, since, **kwargs):
        self.calls.append(("stream", tuple(subreddits), since))
        self._maybe_fail("stream")
        return list(self.stream), self.complete

    def post_comments(self, token, post_id):
        self.calls.append(("thread", post_id))
        self._maybe_fail("thread")
        return list(self.threads.get(post_id, []))


@pytest.fixture
def use_reddit(monkeypatch):
    """Make the monitor talk to a ``FakeReddit`` instead of Composio."""

    def install(fake):
        monkeypatch.setattr("apps.reputation.monitor.get_provider", lambda platform, credentials: fake)
        return fake

    return install
