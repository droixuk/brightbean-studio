"""Conversation threads: ingest-side linking/direction and the read-side helpers."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.inbox.models import InboxMessage, InboxReply, InternalNote, YouTubeVideoMeta
from apps.inbox.services import send_reply
from apps.inbox.tasks import InboxSyncEngine
from apps.inbox.threads import (
    annotate_threads,
    build_thread,
    mark_thread_read,
    message_source,
    message_sources,
    thread_root,
)
from apps.inbox.webhooks import _handle_facebook_messaging, _process_youtube_notification, _upsert_facebook_comment
from apps.social_accounts.models import SocialAccount

pytestmark = pytest.mark.django_db

NOW = timezone.now()


@pytest.fixture
def workspace(organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Threads WS", organization=organization)


@pytest.fixture
def youtube(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="UCchannel",
        account_name="Channel",
        oauth_access_token="tok",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


@pytest.fixture
def facebook(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="facebook",
        account_platform_id="page-1",
        account_name="Page",
        oauth_access_token="tok",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _yt(comment_id, *, parent=None, author="UCcustomer", minutes_ago=10, text="hello", video="vid1"):
    extra = {"video_id": video, "post_id": video, "comment_id": comment_id, "author_channel_id": author}
    if parent:
        extra["parent_id"] = parent
    return SimpleNamespace(
        platform_message_id=comment_id,
        sender_id=author,
        sender_name="@" + author.lower(),
        text=text,
        message_type="comment",
        timestamp=NOW - timedelta(minutes=minutes_ago),
        extra=extra,
    )


def _dm(mid, *, conversation="conv-1", sender="psid-1", minutes_ago=10):
    return SimpleNamespace(
        platform_message_id=mid,
        sender_id=sender,
        sender_name="Customer",
        text=f"dm {mid}",
        message_type="dm",
        timestamp=NOW - timedelta(minutes=minutes_ago),
        extra={"conversation_id": conversation, "sender_id": sender} if conversation else {"sender_id": sender},
    )


def _row(account, pmid, **kwargs):
    defaults = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": pmid,
        "sender_name": "Someone",
        "body": "text",
        "received_at": NOW - timedelta(hours=1),
    }
    defaults.update(kwargs)
    return InboxMessage.objects.create(**defaults)


def _get(account, pmid):
    return InboxMessage.objects.get(social_account=account, platform_message_id=pmid)


# --------------------------------------------------------------------- ingest


def test_youtube_reply_links_to_root_and_raises_last_activity(youtube):
    engine = InboxSyncEngine()
    engine._upsert_message(youtube, _yt("top", minutes_ago=60), notify=False)
    engine._upsert_message(youtube, _yt("r1", parent="top", minutes_ago=5), notify=False)

    root, reply = _get(youtube, "top"), _get(youtube, "r1")
    assert root.parent_message_id is None
    assert reply.parent_message_id == root.pk
    assert root.last_activity_at == reply.received_at
    assert reply.last_activity_at is None
    assert thread_root(reply) == root


def test_own_youtube_reply_is_outbound_resolved_and_silent(youtube):
    engine = InboxSyncEngine()
    engine._upsert_message(youtube, _yt("top", minutes_ago=60), notify=False)
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
        engine._upsert_message(youtube, _yt("own", parent="top", author="UCchannel", text="Thanks!"))
    notify_new.assert_not_called()

    own = _get(youtube, "own")
    assert own.direction == InboxMessage.Direction.OUTBOUND
    assert own.is_outbound
    assert own.status == InboxMessage.Status.RESOLVED
    assert own.parent_message_id == _get(youtube, "top").pk


def test_own_reply_never_reopens_a_resolved_thread(youtube):
    engine = InboxSyncEngine()
    engine._upsert_message(youtube, _yt("top", minutes_ago=60), notify=False)
    InboxMessage.objects.filter(platform_message_id="top").update(status=InboxMessage.Status.RESOLVED)
    engine._upsert_message(youtube, _yt("own", parent="top", author="UCchannel"), notify=False)
    assert _get(youtube, "top").status == InboxMessage.Status.RESOLVED


def test_new_inbound_child_reopens_resolved_or_archived_root(youtube):
    engine = InboxSyncEngine()
    engine._upsert_message(youtube, _yt("top", minutes_ago=60), notify=False)
    for status, pmid in ((InboxMessage.Status.RESOLVED, "r1"), (InboxMessage.Status.ARCHIVED, "r2")):
        InboxMessage.objects.filter(platform_message_id="top").update(status=status)
        engine._upsert_message(youtube, _yt(pmid, parent="top"), notify=False)
        assert _get(youtube, "top").status == InboxMessage.Status.OPEN


def test_copy_of_a_brightbean_reply_is_outbound_on_any_platform(facebook, user):
    root = _row(facebook, "c-root", message_type="comment")
    InboxReply.objects.create(
        inbox_message=root, author=user, body="Hi", status=InboxReply.Status.SENT, platform_reply_id="c-ours"
    )
    msg = SimpleNamespace(
        platform_message_id="c-ours",
        sender_id="page-1",
        sender_name="Page",
        text="Hi",
        message_type="comment",
        timestamp=NOW,
        extra={"parent_id": "c-root"},
    )
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify_new:
        InboxSyncEngine()._upsert_message(facebook, msg)
    notify_new.assert_not_called()
    copy = _get(facebook, "c-ours")
    assert copy.is_outbound
    assert copy.parent_message_id == root.pk


def test_orphan_reply_is_adopted_when_its_root_arrives(youtube):
    engine = InboxSyncEngine()
    engine._upsert_message(youtube, _yt("r1", parent="top", minutes_ago=1), notify=False)
    assert _get(youtube, "r1").parent_message_id is None

    engine._upsert_message(youtube, _yt("top", minutes_ago=60), notify=False)
    root = _get(youtube, "top")
    assert _get(youtube, "r1").parent_message_id == root.pk
    assert root.last_activity_at == _get(youtube, "r1").received_at


def test_meta_reply_of_a_reply_points_at_the_top_level_comment(facebook):
    def event(comment_id, parent_id=None):
        value = {
            "item": "comment",
            "verb": "add",
            "comment_id": comment_id,
            "post_id": "page-1_post-1",
            "message": f"text {comment_id}",
            "from": {"id": "user-1", "name": "User"},
        }
        if parent_id:
            value["parent_id"] = parent_id
        return value

    with patch("apps.inbox.tasks.InboxSyncEngine._notify_new_message"):
        _upsert_facebook_comment(facebook, event("c3", "c2"))  # arrives first: orphan
        _upsert_facebook_comment(facebook, event("c1", "page-1_post-1"))  # top level (parent = post)
        _upsert_facebook_comment(facebook, event("c2", "c1"))

    top = _get(facebook, "c1")
    assert top.parent_message_id is None
    assert _get(facebook, "c2").parent_message_id == top.pk
    assert _get(facebook, "c3").parent_message_id == top.pk


def test_dm_conversation_threads_on_earliest_message_and_reroots(facebook):
    engine = InboxSyncEngine()
    engine._upsert_message(facebook, _dm("m2", minutes_ago=20), notify=False)
    engine._upsert_message(facebook, _dm("m3", minutes_ago=5), notify=False)
    assert _get(facebook, "m3").parent_message_id == _get(facebook, "m2").pk

    # An earlier message turns up later (backfill): it becomes the root.
    engine._upsert_message(facebook, _dm("m1", minutes_ago=60), notify=False)
    m1 = _get(facebook, "m1")
    assert m1.parent_message_id is None
    assert _get(facebook, "m2").parent_message_id == m1.pk
    assert _get(facebook, "m3").parent_message_id == m1.pk
    assert m1.last_activity_at == _get(facebook, "m3").received_at
    assert _get(facebook, "m2").last_activity_at is None


def test_webhook_dm_without_conversation_id_joins_the_customers_thread(facebook):
    InboxSyncEngine()._upsert_message(facebook, _dm("m1", minutes_ago=60), notify=False)
    with patch("apps.inbox.tasks.InboxSyncEngine._notify_new_message"):
        _handle_facebook_messaging(
            facebook,
            {
                "sender": {"id": "psid-1"},
                "recipient": {"id": "page-1"},
                "timestamp": int(NOW.timestamp() * 1000),
                "message": {"mid": "m-webhook", "text": "again"},
            },
        )
    assert _get(facebook, "m-webhook").parent_message_id == _get(facebook, "m1").pk


def test_youtube_pubsubhubbub_notification_creates_no_rows(youtube):
    xml = b"""<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
      <entry><id>yt:video:vid9</id><yt:videoId>vid9</yt:videoId><yt:channelId>UCchannel</yt:channelId>
      <title>New video</title></entry>
    </feed>"""
    _process_youtube_notification(xml)
    assert not InboxMessage.objects.exists()


def test_sending_a_reply_raises_the_roots_last_activity(facebook, user):
    root = _row(facebook, "dm-1", message_type="dm", received_at=NOW - timedelta(hours=3))
    child = _row(
        facebook,
        "dm-2",
        message_type="dm",
        received_at=NOW - timedelta(hours=2),
        parent_message=root,
    )
    InboxMessage.objects.filter(pk=root.pk).update(last_activity_at=child.received_at)
    with patch("apps.inbox.services._dispatch_to_platform", return_value="sent-1"):
        reply = send_reply(message=child, body="On it", author=user)
    root.refresh_from_db()
    assert root.last_activity_at == reply.sent_at
    assert root.status != InboxMessage.Status.UNREAD


def test_mark_thread_read_opens_root_and_children(youtube):
    root = _row(youtube, "top")
    child = _row(youtube, "r1", parent_message=root)
    assert mark_thread_read(child) == 2
    assert set(InboxMessage.objects.values_list("status", flat=True)) == {InboxMessage.Status.OPEN}


# ------------------------------------------------------------- build_thread


def test_build_thread_orders_items_dedupes_reply_copies_and_puts_drafts_last(facebook, user):
    root = _row(facebook, "dm-1", message_type="dm", received_at=NOW - timedelta(hours=5))
    child = _row(facebook, "dm-2", message_type="dm", received_at=NOW - timedelta(hours=4), parent_message=root)
    # A reply sent against the CHILD (the latest customer message), and the
    # platform's copy of it, which must not show twice.
    sent = InboxReply.objects.create(
        inbox_message=child,
        author=user,
        body="Answer",
        status=InboxReply.Status.SENT,
        platform_reply_id="out-1",
        sent_at=NOW - timedelta(hours=3),
    )
    _row(
        facebook,
        "out-1",
        message_type="dm",
        direction=InboxMessage.Direction.OUTBOUND,
        received_at=NOW - timedelta(hours=3),
        parent_message=root,
    )
    own_studio = _row(
        facebook,
        "out-2",
        message_type="dm",
        direction=InboxMessage.Direction.OUTBOUND,
        received_at=NOW - timedelta(hours=2),
        parent_message=root,
    )
    note = InternalNote.objects.create(inbox_message=child, author=user, body="VIP")
    InternalNote.objects.filter(pk=note.pk).update(created_at=NOW - timedelta(hours=1))
    draft = InboxReply.objects.create(inbox_message=root, author=user, body="draft", status=InboxReply.Status.DRAFT)

    with CaptureQueriesContext(connection) as ctx:
        items = build_thread(child)
    assert len(ctx.captured_queries) <= 4

    assert [(item.kind, item.obj.pk) for item in items] == [
        ("inbound", root.pk),
        ("inbound", child.pk),
        ("reply", sent.pk),
        ("outbound", own_studio.pk),
        ("note", note.pk),
        ("draft", draft.pk),
    ]
    assert items[0].is_root and not any(item.is_root for item in items[1:])


# ------------------------------------------------------------ message_source


def test_youtube_source_uses_video_meta_or_public_thumbnail(youtube):
    with_meta = _row(youtube, "c1", extra={"video_id": "vid1"})
    without = _row(youtube, "c2", extra={"video_id": "vid2"})
    YouTubeVideoMeta.objects.create(
        social_account=youtube,
        video_id="vid1",
        title="Unboxing",
        thumbnail_url="https://i.ytimg.com/vi/vid1/custom.jpg",
        api_refreshed_at=NOW,
    )
    source = message_source(with_meta)
    assert (source.platform, source.kind, source.title) == ("youtube", "video", "Unboxing")
    assert source.url == "https://www.youtube.com/watch?v=vid1"
    assert source.thumbnail_url == "https://i.ytimg.com/vi/vid1/custom.jpg"
    assert source.account == youtube

    fallback = message_source(without)
    assert fallback.title == ""
    assert fallback.thumbnail_url == "https://i.ytimg.com/vi/vid2/mqdefault.jpg"


def test_youtube_source_prefers_the_published_post_title(youtube, workspace):
    post = Post.objects.create(workspace=workspace, title="Authored title", caption="c")
    platform_post = PlatformPost.objects.create(post=post, social_account=youtube, platform_post_id="vid1")
    msg = _row(youtube, "c1", extra={"video_id": "vid1"}, related_post=platform_post)
    source = message_source(msg)
    assert source.title == "Authored title"
    assert source.related_post == platform_post


def test_meta_sources_read_stored_post_fields_and_dms_have_none(facebook, workspace):
    instagram = SocialAccount.objects.create(
        workspace=workspace, platform="instagram", account_platform_id="ig-1", account_name="IG"
    )
    fb_comment = _row(
        facebook,
        "c1",
        extra={
            "post_id": "page-1_p1",
            "post_permalink_url": "https://facebook.example/p1",
            "post_caption": "Launch day " * 20,
            "post_picture_url": "https://scontent.example/p1.jpg",
        },
    )
    ig_comment = _row(
        instagram,
        "c2",
        extra={"post_id": "m1", "post_permalink_url": "https://instagram.example/p/m1", "post_caption": "Reel"},
    )
    dm = _row(facebook, "d1", message_type="dm", extra={"conversation_id": "x"})

    sources = message_sources(InboxMessage.objects.filter(pk__in=[fb_comment.pk, ig_comment.pk, dm.pk]))
    fb = sources[fb_comment.pk]
    assert (fb.platform, fb.kind, fb.url) == ("facebook", "post", "https://facebook.example/p1")
    assert fb.title.startswith("Launch day") and fb.title.endswith("…")
    assert fb.thumbnail_url == "https://scontent.example/p1.jpg"
    ig = sources[ig_comment.pk]
    assert (ig.platform, ig.title, ig.url) == ("instagram", "Reel", "https://instagram.example/p/m1")
    assert sources[dm.pk] is None


def test_message_sources_uses_a_fixed_number_of_queries(youtube, facebook):
    rows = [_row(youtube, f"y{i}", extra={"video_id": f"v{i}"}) for i in range(10)]
    rows += [_row(facebook, f"f{i}", extra={"post_id": "p", "post_caption": "x"}) for i in range(10)]
    page = list(InboxMessage.objects.filter(pk__in=[r.pk for r in rows]).select_related("social_account"))
    with CaptureQueriesContext(connection) as ctx:
        sources = message_sources(page)
    assert len(sources) == 20
    assert len(ctx.captured_queries) <= 2


# ----------------------------------------------------------- annotate_threads


def test_annotate_threads_counts_replies_flags_unread_and_orders_by_activity(youtube, user):
    quiet = _row(youtube, "quiet", status=InboxMessage.Status.RESOLVED, received_at=NOW - timedelta(hours=1))
    quiet.last_activity_at = quiet.received_at
    quiet.save(update_fields=["last_activity_at"])

    busy = _row(youtube, "busy", status=InboxMessage.Status.OPEN, received_at=NOW - timedelta(days=2))
    _row(youtube, "b1", parent_message=busy, status=InboxMessage.Status.UNREAD)
    _row(youtube, "b2", parent_message=busy, direction="outbound", status=InboxMessage.Status.RESOLVED)
    # The platform copy of a Brightbean reply counts once, as the reply.
    _row(youtube, "b3", parent_message=busy, direction="outbound", status=InboxMessage.Status.RESOLVED)
    InboxReply.objects.create(
        inbox_message=busy, author=user, body="x", status=InboxReply.Status.SENT, platform_reply_id="b3", sent_at=NOW
    )
    InboxReply.objects.create(inbox_message=busy, author=user, body="draft", status=InboxReply.Status.DRAFT)
    busy.last_activity_at = NOW
    busy.save(update_fields=["last_activity_at"])

    feed = annotate_threads(InboxMessage.objects.filter(workspace=youtube.workspace).select_related("social_account"))
    rows = list(feed)
    assert [r.platform_message_id for r in rows] == ["busy", "quiet"]
    assert (rows[0].reply_count, rows[0].has_unread) == (3, True)
    assert (rows[1].reply_count, rows[1].has_unread) == (0, False)

    # Annotations survive filtering after annotate (including on themselves).
    assert list(feed.filter(has_unread=True).values_list("platform_message_id", flat=True)) == ["busy"]
    assert list(feed.filter(status=InboxMessage.Status.RESOLVED).values_list("reply_count", flat=True)) == [0]


def test_sync_fetches_new_video_meta_once_per_cycle(youtube):
    provider = MagicMock()
    provider.get_messages.return_value = [_yt("c1", video="vid1"), _yt("c2", video="vid2")]
    provider.get_video_snippets.return_value = {
        "vid1": {"title": "First", "thumbnail_url": "https://i.ytimg.com/vi/vid1/mqdefault.jpg"}
    }
    provider.last_call_quota_units = 0
    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch.object(InboxSyncEngine, "_notify_new_message"),
    ):
        InboxSyncEngine().sync_all()
    provider.get_video_snippets.assert_called_once_with("tok", ["vid1", "vid2"])
    meta = YouTubeVideoMeta.objects.get(social_account=youtube, video_id="vid1")
    assert meta.title == "First" and meta.api_refreshed_at is not None

    # Known videos cost nothing on later polls.
    provider.get_video_snippets.reset_mock()
    YouTubeVideoMeta.objects.create(social_account=youtube, video_id="vid2", api_refreshed_at=NOW)
    SocialAccount.objects.filter(pk=youtube.pk).update(inbox_last_polled_at=None)
    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch.object(InboxSyncEngine, "_notify_new_message"),
    ):
        InboxSyncEngine().sync_all()
    provider.get_video_snippets.assert_not_called()
