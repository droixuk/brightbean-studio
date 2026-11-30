"""Retention of the inbox's YouTube copies: video metadata and merged comment refreshes."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage, YouTubeVideoMeta
from apps.notifications.models import Notification
from apps.social_accounts.models import SocialAccount
from apps.social_accounts.youtube_compliance import DELETE_DAYS, check_connection, delete_comments, purge_connection
from apps.workspaces.models import Workspace
from providers.types import AccountProfile, PostMetrics

pytestmark = pytest.mark.django_db


@pytest.fixture
def channel(organization):
    workspace = Workspace.objects.create(organization=organization, name="Inbox retention")
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="youtube",
        account_platform_id="UCVerify",
        account_name="Channel",
        oauth_access_token="fictional-access",
        oauth_refresh_token="fictional-refresh",
    )


def _provider(channel, *, existing=("vid1",)):
    provider = Mock()
    provider.credentials = {"client_id": "fictional", "client_secret": "fictional"}
    provider.get_profile.return_value = AccountProfile(platform_id=channel.account_platform_id, name="Verified")

    def metrics(token, ids, video_meta=None):
        found = [v for v in ids if v in existing]
        if video_meta is not None:
            video_meta.update(
                {v: {"title": f"Title {v}", "thumbnail_url": f"https://i.ytimg.com/vi/{v}/m.jpg"} for v in found}
            )
        return {v: PostMetrics() for v in found}

    provider.get_post_metrics_batch.side_effect = metrics
    provider.get_comments_by_id.return_value = {}
    return provider


def _comment(channel, pmid="c1", *, video="vid1", refreshed=None, **kwargs):
    return InboxMessage.objects.create(
        workspace=channel.workspace,
        social_account=channel,
        platform_message_id=pmid,
        sender_name="Sender",
        body="API copy",
        received_at=timezone.now() - timedelta(days=1),
        api_refreshed_at=refreshed or timezone.now(),
        extra={"video_id": video},
        **kwargs,
    )


def test_check_connection_refreshes_video_meta_from_the_existing_call(channel):
    _comment(channel)
    provider = _provider(channel)
    check_connection(channel, provider=provider)
    assert provider.get_post_metrics_batch.call_count == 1  # no extra request
    meta = YouTubeVideoMeta.objects.get(social_account=channel, video_id="vid1")
    assert meta.title == "Title vid1"
    assert meta.api_refreshed_at is not None


def test_meta_of_a_video_that_no_longer_exists_is_deleted(channel):
    _comment(channel, video="gone")
    YouTubeVideoMeta.objects.create(social_account=channel, video_id="gone", api_refreshed_at=timezone.now())
    check_connection(channel, provider=_provider(channel, existing=()))
    assert not YouTubeVideoMeta.objects.filter(video_id="gone").exists()
    assert not InboxMessage.objects.filter(social_account=channel).exists()


def test_unrefreshed_meta_expires_after_delete_days(channel):
    now = timezone.now()
    YouTubeVideoMeta.objects.create(
        social_account=channel, video_id="old", api_refreshed_at=now - timedelta(days=DELETE_DAYS)
    )
    YouTubeVideoMeta.objects.create(social_account=channel, video_id="fresh", api_refreshed_at=now - timedelta(days=3))
    check_connection(channel, provider=_provider(channel, existing=()), now=now)
    assert list(YouTubeVideoMeta.objects.values_list("video_id", flat=True)) == ["fresh"]


def test_purge_removes_video_meta(channel):
    YouTubeVideoMeta.objects.create(social_account=channel, video_id="vid1", api_refreshed_at=timezone.now())
    purge_connection(channel)
    assert not YouTubeVideoMeta.objects.exists()


def test_comment_refresh_merges_extra_and_keeps_threading(channel):
    now = timezone.now()
    root = _comment(channel, "top", refreshed=now - timedelta(days=26))
    reply = _comment(channel, "own", refreshed=now - timedelta(days=26), parent_message=root)
    InboxMessage.objects.filter(pk=reply.pk).update(
        extra={"video_id": "vid1", "parent_id": "top", "sla_notified": True, "comment_id": "own"}
    )
    provider = _provider(channel)
    provider.get_comments_by_id.return_value = {
        "top": {
            "textOriginal": "It's fine",
            "authorDisplayName": "@fan",
            "videoId": "vid1",
            "authorChannelId": {"value": "UCfan"},
        },
        "own": {
            "textDisplay": "Thanks &amp; bye",
            "authorDisplayName": "@channel",
            "videoId": "vid1",
            "parentId": "top",
            "authorChannelId": {"value": "UCVerify"},
        },
    }
    check_connection(channel, provider=provider, now=now)

    root.refresh_from_db()
    reply.refresh_from_db()
    assert root.body == "It's fine"
    assert root.sender_handle == "@fan"
    assert root.extra["author_channel_id"] == "UCfan"
    assert root.direction == InboxMessage.Direction.INBOUND
    assert reply.body == "Thanks & bye"
    assert reply.extra["sla_notified"] is True
    assert reply.extra["comment_id"] == "own"
    assert reply.extra["parent_id"] == "top"
    assert reply.parent_message_id == root.pk
    assert reply.direction == InboxMessage.Direction.OUTBOUND
    assert reply.api_refreshed_at == now


def test_deleting_a_root_removes_its_replies_notification_copies(channel, user):
    root = _comment(channel, "top")
    child = _comment(channel, "r1", parent_message=root)
    notice = Notification.objects.create(
        user=user, event_type="new_inbox_message", title="t", body="b", data={"message_id": str(child.pk)}
    )
    delete_comments(InboxMessage.objects.filter(pk=root.pk))
    assert not InboxMessage.objects.filter(pk=child.pk).exists()
    assert not Notification.objects.filter(pk=notice.pk).exists()
