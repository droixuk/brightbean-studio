"""One look for a workspace's brand terms on Reddit.

Reddit's API searches posts and not comments, so a check reads four things:

1. Reddit's post search for every keyword and domain (all of Reddit).
2. The posts that link to each watched domain.
3. The newest comments of the watched subreddits, matched here.
4. The comments under recent posts that mention the brand. Where the post's
   title names the brand the discussion is about it, and every reply is kept
   whether or not it repeats the name; where the brand is only somewhere in
   the post's text, only the replies that name it are.

What this cannot see is a comment that names the brand under an unrelated post
in a subreddit nobody listed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import cast

from django.conf import settings
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from apps.inbox.sentiment import analyze_sentiment
from apps.members.models import WorkspaceMembership
from apps.notifications.engine import notify
from apps.notifications.models import EventType
from apps.social_accounts.models import SocialAccount
from providers import get_provider
from providers.exceptions import ProviderError
from providers.reddit import RedditItem, RedditProvider, clean_subreddit_name, split_connection_token

from .matching import matched_terms, search_queries
from .models import BrandMonitor, Mention, MutedThread

logger = logging.getLogger(__name__)

# A check that has held its claim this long has died; another may take over.
CLAIM_TIMEOUT = timedelta(minutes=30)
# The first read of the watched subreddits goes back this far.
FIRST_COMMENT_WINDOW = timedelta(hours=24)
# Listings lag a little behind what was just written.
COMMENT_OVERLAP = timedelta(minutes=10)
# How many discussions get their comments read in one check, newest first.
MAX_THREADS_PER_CHECK = 20
# More threads than this in one check are summed up in a single notification.
MAX_THREAD_NOTIFICATIONS = 15

_NEVER_A_MENTION = frozenset({"", "[deleted]", "automoderator"})

NO_REDDIT_ACCOUNT = "Connect a Reddit account to this workspace: mentions are read through it."


@dataclass
class _Check:
    monitor: BrandMonitor
    now: datetime
    cutoff: datetime
    ours: set[str]
    own_subreddits: set[str]
    new: list[Mention] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def reddit_account_for(workspace) -> SocialAccount | None:
    """The Reddit account a workspace reads through: any connected one will do."""
    return (
        SocialAccount.objects.filter(
            workspace=workspace,
            platform="reddit",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        .order_by("created_at")
        .first()
    )


def run_due_checks(now=None) -> int:
    """Check every monitor whose time has come. Returns how many ran."""
    now = now or timezone.now()
    ran = 0
    for monitor in BrandMonitor.objects.filter(is_enabled=True, workspace__is_archived=False).select_related(
        "workspace"
    ):
        if monitor.is_due(now) and check_monitor(monitor, now=now) is not None:
            ran += 1
    return ran


def check_monitor(monitor: BrandMonitor, *, now=None) -> dict | None:
    """Look for ``monitor``'s terms once. Returns the check's figures, or
    ``None`` when another check of the same monitor is already running."""
    now = now or timezone.now()
    claimed = (
        BrandMonitor.objects.filter(pk=monitor.pk)
        .filter(Q(check_started_at__isnull=True) | Q(check_started_at__lt=now - CLAIM_TIMEOUT))
        .update(check_started_at=now)
    )
    if not claimed:
        return None
    monitor.refresh_from_db()
    try:
        return _check(monitor, now)
    except Exception:
        logger.exception("Reputation check failed for workspace %s", monitor.workspace_id)
        return _finish(monitor, now, {}, error="The check stopped on an unexpected error. It will run again.")
    finally:
        BrandMonitor.objects.filter(pk=monitor.pk).update(check_started_at=None)


def _check(monitor: BrandMonitor, now) -> dict:
    if not monitor.has_terms:
        return _finish(monitor, now, {}, error="")

    account = reddit_account_for(monitor.workspace)
    if account is None:
        # Not counted as a check: the monitor stays due, so the first real
        # look happens within minutes of an account being connected instead
        # of a whole interval later. Finding that out costs no API request.
        return _finish(monitor, now, {}, error=NO_REDDIT_ACCOUNT, checked=False)

    from apps.publisher.engine import _resolve_publish_credentials

    provider = cast(RedditProvider, get_provider("reddit", _resolve_publish_credentials(account)))
    token = account.oauth_access_token or ""
    username = split_connection_token(token)[1]
    connected = SocialAccount.objects.filter(workspace=monitor.workspace, platform="reddit")
    check = _Check(
        monitor=monitor,
        now=now,
        cutoff=now - timedelta(days=settings.REPUTATION_BACKLOG_DAYS),
        ours={username.lower(), *(author.lower() for author in monitor.ignored_authors)} | _NEVER_A_MENTION,
        own_subreddits={name.lower() for name in (clean_subreddit_name(a.account_handle) for a in connected) if name},
        stats={"posts_found": 0, "comments_read": 0, "threads_read": 0, "comments_complete": True},
    )

    comments_read_until = monitor.comments_read_until
    try:
        for query in search_queries(monitor.terms):
            for item in provider.search_posts(token, query):
                check.stats["posts_found"] += 1
                _store(check, item, Mention.Source.SEARCH)
        for domain in monitor.domains:
            for item in provider.domain_posts(token, domain):
                _store(check, item, Mention.Source.DOMAIN)
        if monitor.subreddits:
            since = (monitor.comments_read_until or now - FIRST_COMMENT_WINDOW) - COMMENT_OVERLAP
            comments, complete = provider.subreddit_comments(token, monitor.subreddits, since=since)
            check.stats["comments_read"] = len(comments)
            # The first read asks for a whole day, which busy subreddits
            # outrun; only falling behind between two checks is worth saying.
            check.stats["comments_complete"] = complete or monitor.comments_read_until is None
            for item in comments:
                _store(check, item, Mention.Source.SUBREDDIT)
            comments_read_until = now
        _read_threads(check, provider, token)
    except ProviderError as exc:
        logger.warning("Reputation check for workspace %s: %s", monitor.workspace_id, exc)
        # What was found before the failure is kept and announced; the parts
        # not reached are simply read by the next check.
        _notify(check)
        return _finish(monitor, now, check.stats, error=str(exc)[:500], new=len(check.new))

    _notify(check)
    return _finish(
        monitor, now, check.stats, error="", new=len(check.new), comments_read_until=comments_read_until, ok=True
    )


def _read_threads(check: _Check, provider: RedditProvider, token: str) -> None:
    """Read the comments under recent posts that mention the brand, where there are new ones."""
    monitor = check.monitor
    muted = set(
        MutedThread.objects.filter(workspace=monitor.workspace, platform="reddit").values_list("thread_id", flat=True)
    )
    posts = (
        Mention.objects.filter(
            workspace=monitor.workspace,
            platform="reddit",
            kind=Mention.Kind.POST,
            published_at__gte=check.now - timedelta(days=settings.REPUTATION_FOLLOW_THREAD_DAYS),
            num_comments__gt=0,
        )
        .exclude(status=Mention.Status.DISMISSED)
        .exclude(thread_id__in=muted)
        .filter(Q(comments_read_at_count__isnull=True) | Q(num_comments__gt=F("comments_read_at_count")))
        .order_by("-published_at")[:MAX_THREADS_PER_CHECK]
    )
    for post in posts:
        # Comments in a subreddit this workspace has connected already reach
        # the inbox; reading them again here would only spend a request.
        if post.community.lower() in check.own_subreddits:
            continue
        about_us = bool(matched_terms(post.title, monitor.keywords, monitor.domains))
        for item in provider.post_comments(token, post.thread_id):
            _store(check, item, Mention.Source.THREAD, keep_unmatched=about_us)
        check.stats["threads_read"] += 1
        Mention.objects.filter(pk=post.pk).update(comments_read_at_count=post.num_comments)


def _store(check: _Check, item: RedditItem, source: str, *, keep_unmatched: bool = True) -> Mention | None:
    """Keep ``item`` if it is a mention we do not have yet. Returns the new row.

    ``keep_unmatched`` is whether text that names none of the terms is still a
    mention: yes for what Reddit's own search returned (it reads images too)
    and for replies in a discussion about the brand; never for a comment that
    merely happened to be made in a watched subreddit.
    """
    monitor = check.monitor
    if item.author.lower() in check.ours or item.created_at < check.cutoff:
        return None
    is_comment = item.kind == "comment"
    if is_comment and item.subreddit.lower() in check.own_subreddits:
        return None  # The inbox shows comments made in a connected subreddit.
    text = "\n".join(part for part in (item.title, item.body, item.link_url) if part)
    terms = matched_terms(text, monitor.keywords, monitor.domains)
    if not terms and (source == Mention.Source.SUBREDDIT or not keep_unmatched):
        return None

    mention, created = Mention.objects.get_or_create(
        workspace=monitor.workspace,
        platform="reddit",
        platform_id=item.id,
        defaults={
            "kind": Mention.Kind.COMMENT if is_comment else Mention.Kind.POST,
            "source": source,
            "thread_id": item.thread_id or item.id,
            "thread_title": item.thread_title[:300],
            "community": item.subreddit[:100],
            "author": item.author[:100],
            "title": item.title[:300],
            "body": item.body[:20000],
            "url": item.url[:1000],
            "link_url": item.link_url[:2000],
            "matched_terms": terms,
            "sentiment": analyze_sentiment(text),
            "num_comments": item.num_comments,
            "published_at": item.created_at,
        },
    )
    if not created:
        if not is_comment and mention.num_comments != item.num_comments:
            Mention.objects.filter(pk=mention.pk).update(num_comments=item.num_comments)
        return None
    check.new.append(mention)
    return mention


def _notify(check: _Check) -> None:
    """Tell the workspace's owners and managers what is new, one notification a discussion."""
    monitor = check.monitor
    if monitor.baseline_pending or not check.new:
        return
    muted = set(
        MutedThread.objects.filter(workspace=monitor.workspace, platform="reddit").values_list("thread_id", flat=True)
    )
    threads: dict[str, list[Mention]] = {}
    for mention in check.new:
        if mention.thread_id not in muted:
            threads.setdefault(mention.thread_id, []).append(mention)
    if not threads:
        return

    users = [
        membership.user
        for membership in WorkspaceMembership.objects.filter(
            workspace=monitor.workspace, workspace_role__in=["owner", "manager"]
        ).select_related("user")
    ]
    page = reverse("reputation:index", kwargs={"workspace_id": monitor.workspace_id})
    grouped = list(threads.items())
    for thread_id, mentions in grouped[:MAX_THREAD_NOTIFICATIONS]:
        # A reply that names the brand says more than one that does not.
        lead = next((m for m in mentions if m.matched_terms), mentions[0])
        count = len(mentions)
        title = f"New mention in r/{lead.community}" if count == 1 else f"{count} new mentions in r/{lead.community}"
        excerpt = " ".join((lead.body or lead.title).split())[:160]
        body = f"{lead.thread_title or lead.title}\nu/{lead.author}: {excerpt}"
        for user in users:
            notify(
                user=user,
                event_type=EventType.BRAND_MENTION,
                title=title,
                body=body[:400],
                data={
                    "action_url": f"{page}?thread={thread_id}",
                    "workspace_id": str(monitor.workspace_id),
                    "thread_id": thread_id,
                    "mention_ids": [str(m.id) for m in mentions[:50]],
                },
            )
    rest = grouped[MAX_THREAD_NOTIFICATIONS:]
    if rest:
        count = sum(len(mentions) for _thread_id, mentions in rest)
        for user in users:
            notify(
                user=user,
                event_type=EventType.BRAND_MENTION,
                title=f"{count} more new mentions in {len(rest)} other discussions",
                body="Open the Reputation page to read them.",
                data={"action_url": page, "workspace_id": str(monitor.workspace_id)},
            )


def _finish(monitor, now, stats, *, error, new=0, comments_read_until=None, ok=False, checked=True) -> dict:
    stats = {**stats, "new": new}
    monitor.check_requested_at = None
    monitor.last_error = error
    monitor.last_stats = stats
    fields = ["check_requested_at", "last_error", "last_stats", "updated_at"]
    if checked:
        monitor.last_checked_at = now
        fields.append("last_checked_at")
    if ok:
        # Only a check that got all the way through has seen the backlog.
        monitor.baseline_pending = False
        fields.append("baseline_pending")
    if comments_read_until is not None:
        monitor.comments_read_until = comments_read_until
        fields.append("comments_read_until")
    monitor.save(update_fields=fields)
    return stats
