"""The inbox as conversations: one feed row per thread, a chat-style panel, source context."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage, InboxReply, InternalNote
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount

NOW = timezone.now()


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Conv WS", organization=organization, timezone="Europe/London")


@pytest.fixture
def member(workspace, org_owner):
    WorkspaceMembership.objects.create(
        user=org_owner, workspace=workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
    )
    return org_owner


@pytest.fixture
def youtube(db, workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="UCchannel",
        account_name="DROIX",
        oauth_access_token="tok",
    )


@pytest.fixture
def instagram(db, workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="instagram",
        account_platform_id="ig-1",
        account_name="DROIX IG",
        oauth_access_token="tok",
    )


def _msg(account, pid, body, *, hours_ago, parent=None, outbound=False, **kw):
    fields = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": pid,
        "message_type": kw.pop("message_type", InboxMessage.MessageType.COMMENT),
        "sender_name": kw.pop("sender_name", "@viewer"),
        "body": body,
        "received_at": NOW - timedelta(hours=hours_ago),
        "parent_message": parent,
        "direction": InboxMessage.Direction.OUTBOUND if outbound else InboxMessage.Direction.INBOUND,
        "status": kw.pop("status", InboxMessage.Status.UNREAD),
    }
    fields.update(kw)
    return InboxMessage.objects.create(**fields)


@pytest.fixture
def thread(youtube):
    root = _msg(youtube, "c-root", "what size screw driver is that", hours_ago=72, extra={"video_id": "vid123"})
    ours = _msg(
        youtube,
        "c-ours",
        "It's a PH0 Phillips.",
        hours_ago=70,
        parent=root,
        outbound=True,
        sender_name="@DroiX_Store",
        status=InboxMessage.Status.OPEN,
        extra={"video_id": "vid123", "parent_id": "c-root"},
    )
    follow = _msg(
        youtube,
        "c-follow",
        "Thanks! I'm getting one now",
        hours_ago=2,
        parent=root,
        extra={"video_id": "vid123", "parent_id": "c-root"},
    )
    root.last_activity_at = follow.received_at
    root.save(update_fields=["last_activity_at"])
    return root, ours, follow


def _feed(client, workspace, query=""):
    return client.get(f"/workspace/{workspace.id}/inbox/{query}")


def _panel(client, workspace, message):
    return client.get(f"/workspace/{workspace.id}/inbox/{message.id}/", HTTP_HX_REQUEST="true")


@pytest.mark.django_db
def test_feed_lists_one_row_per_conversation_with_its_reply_count(client, workspace, member, thread):
    root, ours, follow = thread
    client.force_login(member)

    body = _feed(client, workspace).content.decode()

    assert f'id="msg-{root.id}"' in body
    assert f'id="msg-{ours.id}"' not in body
    assert f'id="msg-{follow.id}"' not in body
    assert 'title="2 replies"' in body


@pytest.mark.django_db
def test_feed_orders_conversations_by_latest_activity(client, workspace, member, youtube, thread):
    root, _, _ = thread
    newer_root = _msg(youtube, "c-new", "brand new question", hours_ago=10, extra={"video_id": "vid9"})
    newer_root.last_activity_at = newer_root.received_at
    newer_root.save(update_fields=["last_activity_at"])
    client.force_login(member)

    body = _feed(client, workspace).content.decode()

    # The old thread has a reply from 2h ago, so it sorts above the 10h-old one.
    assert body.index(f'id="msg-{root.id}"') < body.index(f'id="msg-{newer_root.id}"')


@pytest.mark.django_db
def test_feed_search_finds_a_conversation_by_a_reply(client, workspace, member, thread):
    root, _, _ = thread
    client.force_login(member)

    body = _feed(client, workspace, "?q=getting+one").content.decode()

    assert f'id="msg-{root.id}"' in body


@pytest.mark.django_db
def test_feed_shows_the_video_the_comment_is_on(client, workspace, member, thread):
    client.force_login(member)

    body = _feed(client, workspace).content.decode()

    assert "i.ytimg.com/vi/vid123" in body
    assert "https://www.youtube.com/watch?v=vid123" in body


@pytest.mark.django_db
def test_feed_pages_with_load_more(client, workspace, member, youtube):
    for i in range(55):
        root = _msg(youtube, f"c-{i}", f"question {i}", hours_ago=i + 1)
        root.last_activity_at = root.received_at
        root.save(update_fields=["last_activity_at"])
    client.force_login(member)

    first = _feed(client, workspace).content.decode()
    assert "Load more" in first
    assert first.count('id="msg-') == 50

    second = client.get(f"/workspace/{workspace.id}/inbox/?page=2", HTTP_HX_REQUEST="true").content.decode()
    assert second.count('id="msg-') == 5
    assert "Load more" not in second


@pytest.mark.django_db
def test_panel_shows_the_conversation_as_a_chat_with_the_source(client, workspace, member, thread):
    root, ours, follow = thread
    client.force_login(member)

    body = _panel(client, workspace, root).content.decode()

    # Customer messages and our reply, in order, ours on the right.
    assert body.index("what size screw driver is that") < body.index("PH0 Phillips") < body.index("getting one now")
    assert f'id="thread-msg-{ours.id}"' in body
    assert "Replied on YouTube" in body
    # What it's about, with YouTube attribution linking to the video.
    assert "Comment on video" in body
    assert "https://www.youtube.com/watch?v=vid123" in body
    # The list row is refreshed out of band.
    assert 'hx-swap-oob="true"' in body


@pytest.mark.django_db
def test_opening_any_message_shows_its_conversation_and_reads_it(client, workspace, member, thread):
    root, _, follow = thread
    client.force_login(member)

    body = _panel(client, workspace, follow).content.decode()

    assert "what size screw driver is that" in body
    assert InboxMessage.objects.filter(id__in=[root.id, follow.id], status=InboxMessage.Status.UNREAD).count() == 0


@pytest.mark.django_db
def test_panel_shows_replies_notes_and_drafts_in_the_thread(client, workspace, member, thread):
    root, _, _ = thread
    InboxReply.objects.create(
        inbox_message=root, author=member, body="Sent from Brightbean", status=InboxReply.Status.SENT, sent_at=NOW
    )
    InboxReply.objects.create(
        inbox_message=root, author=member, body="Pending draft text", status=InboxReply.Status.DRAFT
    )
    InternalNote.objects.create(inbox_message=root, author=member, body="Check stock first")
    client.force_login(member)

    body = _panel(client, workspace, root).content.decode()

    assert "Sent from Brightbean" in body
    assert "Sent by" in body
    assert "Pending draft text" in body
    assert "Internal note" in body and "Check stock first" in body


@pytest.mark.django_db
def test_reply_goes_to_the_top_comment_and_returns_a_bubble_and_the_row(client, workspace, member, thread):
    root, _, _ = thread
    client.force_login(member)

    with patch("apps.inbox.services._dispatch_to_platform", return_value="yt-reply-1") as dispatch:
        resp = client.post(
            f"/workspace/{workspace.id}/inbox/{root.id}/reply/", {"body": "Here you go"}, HTTP_HX_REQUEST="true"
        )

    assert resp.status_code == 200
    assert dispatch.call_args.args[0] == root
    body = resp.content.decode()
    assert "Here you go" in body
    assert f'id="msg-{root.id}"' in body and 'hx-swap-oob="true"' in body


@pytest.mark.django_db
def test_dm_composer_replies_to_the_latest_customer_message(client, workspace, member, instagram):
    first = _msg(instagram, "dm-1", "hello?", hours_ago=30, message_type=InboxMessage.MessageType.DM)
    latest = _msg(
        instagram, "dm-2", "are you there", hours_ago=1, parent=first, message_type=InboxMessage.MessageType.DM
    )
    client.force_login(member)

    body = _panel(client, workspace, first).content.decode()

    assert f"/inbox/{latest.id}/reply/" in body
    assert f"/inbox/{first.id}/note/" in body


@pytest.mark.django_db
def test_bulk_action_keeps_the_filters_and_reads_whole_conversations(client, workspace, member, youtube, thread):
    root, _, follow = thread
    other = _msg(youtube, "c-other", "unrelated", hours_ago=5, status=InboxMessage.Status.OPEN)
    client.force_login(member)

    body = client.post(
        f"/workspace/{workspace.id}/inbox/bulk-action/",
        {"message_ids": str(root.id), "action": "mark_read", "q": "screw"},
        HTTP_HX_REQUEST="true",
    ).content.decode()

    follow.refresh_from_db()
    assert follow.status == InboxMessage.Status.OPEN
    assert f'id="msg-{root.id}"' in body
    assert f'id="msg-{other.id}"' not in body  # still filtered by the search


@pytest.mark.django_db
def test_resolving_a_conversation_reads_its_replies(client, workspace, member, thread):
    root, _, follow = thread
    client.force_login(member)

    client.post(f"/workspace/{workspace.id}/inbox/{root.id}/status/", {"status": "resolved"}, HTTP_HX_REQUEST="true")

    root.refresh_from_db()
    follow.refresh_from_db()
    assert root.status == InboxMessage.Status.RESOLVED
    assert follow.status == InboxMessage.Status.OPEN
