"""The 0008 data migration, run directly on constructed rows."""

import importlib
from datetime import timedelta

import pytest
from django.apps import apps as global_apps
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.inbox.models import InboxMessage, InboxReply
from apps.notifications.models import Notification
from apps.social_accounts.models import SocialAccount

backfill_threads = importlib.import_module("apps.inbox.migrations.0008_backfill_inbox_threads").backfill_threads

pytestmark = pytest.mark.django_db
NOW = timezone.now()


@pytest.fixture
def workspace(organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Backfill WS", organization=organization)


def _account(workspace, platform, platform_id):
    return SocialAccount.objects.create(
        workspace=workspace, platform=platform, account_platform_id=platform_id, account_name=platform
    )


def _row(account, pmid, *, hours_ago=1, **kwargs):
    defaults = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": pmid,
        "sender_name": "Someone",
        "body": "text",
        "received_at": NOW - timedelta(hours=hours_ago),
    }
    defaults.update(kwargs)
    return InboxMessage.objects.create(**defaults)


def test_backfill_cleans_bodies_sets_direction_threads_and_activity(workspace, user):
    yt = _account(workspace, "youtube", "UCchannel0000000000000000")
    fb = _account(workspace, "facebook", "page-1")
    masto = _account(workspace, "mastodon", "m-1")
    refreshed_at = NOW - timedelta(days=3)

    post = PlatformPost.objects.create(
        post=Post.objects.create(workspace=workspace, title="Vid"), social_account=yt, platform_post_id="vid1"
    )
    top = _row(
        yt,
        "top",
        hours_ago=10,
        body="I hate it, don&#39;t<br>buy",
        sentiment="neutral",
        sender_handle="UCcustomer00000000000000",
        sender_name="@customer",
        api_refreshed_at=refreshed_at,
        extra={"video_id": "vid1"},
    )
    manual = _row(
        yt,
        "manual",
        hours_ago=9,
        body="great &amp; fine",
        sentiment="negative",
        sentiment_source="manual",
        extra={"video_id": "vid1", "parent_id": "top"},
    )
    own = _row(
        yt,
        "own",
        hours_ago=2,
        sender_handle="UCchannel0000000000000000",
        extra={"video_id": "vid1", "parent_id": "top"},
    )
    orphan = _row(yt, "orphan", extra={"video_id": "vid1", "parent_id": "missing"})
    fake = _row(yt, "yt:video:vid9", sender_name="YouTube", extra={"video_id": "vid9", "entry_id": "yt:video:vid9"})
    Notification.objects.create(
        user=user, event_type="new_inbox_message", title="t", body="b", data={"message_id": str(fake.pk)}
    )

    c1 = _row(fb, "c1", hours_ago=8, extra={"post_id": "page-1_p", "parent_id": ""})
    c2 = _row(fb, "c2", hours_ago=7, extra={"parent_id": "c1"})
    c3 = _row(fb, "c3", hours_ago=6, extra={"parent_id": "c2"})
    d_late = _row(fb, "d2", hours_ago=3, message_type="dm", extra={"conversation_id": "t1", "sender_id": "psid"})
    d_first = _row(fb, "d1", hours_ago=5, message_type="dm", extra={"conversation_id": "t1", "sender_id": "psid"})
    d_hook = _row(fb, "d3", hours_ago=1, message_type="dm", extra={"sender_id": "psid"})
    reply = InboxReply.objects.create(
        inbox_message=c1,
        author=user,
        body="answer",
        status=InboxReply.Status.SENT,
        platform_reply_id="c-copy",
        sent_at=NOW - timedelta(minutes=30),
    )
    copy = _row(fb, "c-copy", hours_ago=0.6, extra={"parent_id": "c1"})
    toot = _row(masto, "n1", body="it&#39;s ok")

    stats = backfill_threads(global_apps, batch_size=3)
    assert stats["deleted_fake"] == 1

    for obj in (top, manual, own, orphan, c1, c2, c3, d_late, d_first, d_hook, copy, toot):
        obj.refresh_from_db()

    # a. bodies, sentiment (auto only), api_refreshed_at untouched.
    assert top.body == "I hate it, don't\nbuy"
    assert top.sentiment == "negative"
    assert top.api_refreshed_at == refreshed_at
    assert manual.body == "great & fine" and manual.sentiment == "negative"
    assert toot.body == "it's ok"
    # The opaque channel id moves to extra; the handle becomes the display name.
    assert top.sender_handle == "@customer"
    assert top.extra["author_channel_id"] == "UCcustomer00000000000000"
    assert top.extra["post_id"] == "vid1"
    assert top.related_post_id == post.pk

    # b. direction.
    assert own.direction == "outbound" and own.status == "resolved"
    assert copy.direction == "outbound"
    assert top.direction == "inbound" and top.status == "unread"

    # c. threading.
    assert top.parent_message_id is None
    assert manual.parent_message_id == own.parent_message_id == top.pk
    assert orphan.parent_message_id is None
    assert c2.parent_message_id == c1.pk and c3.parent_message_id == c1.pk
    assert d_first.parent_message_id is None
    assert d_late.parent_message_id == d_first.pk and d_hook.parent_message_id == d_first.pk

    # d. last_activity_at on roots only.
    assert top.last_activity_at == own.received_at
    assert c1.last_activity_at == reply.sent_at
    assert d_first.last_activity_at == d_hook.received_at
    assert orphan.last_activity_at == orphan.received_at
    assert c2.last_activity_at is None

    # e. the fake PubSubHubbub row and its notification copy are gone.
    assert not InboxMessage.objects.filter(pk=fake.pk).exists()
    assert not Notification.objects.filter(data__message_id=str(fake.pk)).exists()

    # Idempotent.
    assert backfill_threads(global_apps)["updated"] == 0
