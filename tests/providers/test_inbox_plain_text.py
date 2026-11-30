"""Inbox bodies arrive as plain text, and comment rows carry what identifies their source."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from providers.facebook import FacebookProvider
from providers.mastodon import MastodonProvider
from providers.meta_comments import fetch_instagram_comments
from providers.text import html_to_text
from providers.youtube import API_BASE, YouTubeProvider


def _resp(payload):
    return MagicMock(json=MagicMock(return_value=payload))


def _snippet(text_display, *, text_original=None, author="UCcustomer", name="@customer"):
    snippet = {
        "publishedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "videoId": "vid1",
        "authorDisplayName": name,
        "authorProfileImageUrl": "https://yt3.example/avatar.jpg",
        "textDisplay": text_display,
        "authorChannelId": {"value": author},
    }
    if text_original is not None:
        snippet["textOriginal"] = text_original
    return snippet


def test_html_to_text_handles_breaks_links_and_entities():
    assert html_to_text("It&#39;s <b>great</b><br>line two") == "It's great\nline two"
    assert html_to_text('<a href="https://x.example">link</a> &amp; more') == "link & more"
    # Plain text that merely contains "<" survives the known-tag strip.
    assert html_to_text("a <3 b and c > d") == "a <3 b and c > d"
    assert html_to_text("<p>one</p><p>two</p>", is_html=True) == "one\n\ntwo"


@patch.object(YouTubeProvider, "_request")
def test_youtube_poll_asks_for_plain_text_and_unescapes(mock_request):
    thread = {
        "snippet": {
            "topLevelComment": {"id": "top-1", "snippet": _snippet("Don&#39;t stop")},
            "totalReplyCount": 1,
        },
        "replies": {
            "comments": [
                {
                    "id": "reply-1",
                    "snippet": _snippet(
                        "ignored", text_original="Thanks & see you", author="UCchannel", name="@mychannel"
                    ),
                }
            ]
        },
    }
    mock_request.return_value = _resp({"items": [thread]})

    messages = YouTubeProvider().get_messages("tok", channel_id="UCchannel")

    params = mock_request.call_args.kwargs["params"]
    assert params["textFormat"] == "plainText"
    top, reply = messages
    assert top.text == "Don't stop"
    assert reply.text == "Thanks & see you"  # textOriginal wins
    assert top.extra["author_channel_id"] == "UCcustomer"
    assert top.extra["sender_handle"] == "@customer"
    assert top.extra["post_id"] == "vid1"
    assert "parent_id" not in top.extra
    assert reply.extra["parent_id"] == "top-1"
    assert reply.sender_id == "UCchannel"


@patch.object(YouTubeProvider, "_request")
def test_youtube_full_reply_walk_asks_for_plain_text(mock_request):
    mock_request.return_value = _resp({"items": []})
    YouTubeProvider()._all_comment_replies("tok", "top-1")
    assert mock_request.call_args.kwargs["params"]["textFormat"] == "plainText"


@patch.object(YouTubeProvider, "_request")
def test_youtube_reply_to_a_reply_targets_the_top_level_comment(mock_request):
    mock_request.return_value = _resp({"id": "new-reply"})

    YouTubeProvider().reply_to_comment("tok", "reply-1", "Hello", extra={"parent_id": "top-1"})

    assert mock_request.call_args.args[1] == f"{API_BASE}/comments"
    assert mock_request.call_args.kwargs["json"]["snippet"]["parentId"] == "top-1"


@patch.object(YouTubeProvider, "_request")
def test_youtube_reply_to_a_top_level_comment_targets_itself(mock_request):
    mock_request.return_value = _resp({"id": "new-reply"})
    YouTubeProvider().reply_to_comment("tok", "top-1", "Hello", extra={"video_id": "vid1"})
    assert mock_request.call_args.kwargs["json"]["snippet"]["parentId"] == "top-1"


@patch.object(YouTubeProvider, "_request")
def test_video_snippets_is_one_call_and_metrics_batch_can_carry_them(mock_request):
    item = {
        "id": "vid1",
        "snippet": {
            "title": "Tom &amp; Jerry",
            "thumbnails": {
                "default": {"url": "https://i.ytimg.com/d.jpg"},
                "medium": {"url": "https://i.ytimg.com/m.jpg"},
            },
        },
        "statistics": {"viewCount": "3"},
    }
    mock_request.return_value = _resp({"items": [item]})
    provider = YouTubeProvider()

    snippets = provider.get_video_snippets("tok", [f"v{i}" for i in range(80)])
    assert mock_request.call_count == 1
    assert len(mock_request.call_args.kwargs["params"]["id"].split(",")) == 50
    assert mock_request.call_args.kwargs["params"]["part"] == "snippet"
    assert snippets == {"vid1": {"title": "Tom & Jerry", "thumbnail_url": "https://i.ytimg.com/m.jpg"}}
    assert provider.last_call_quota_units == 1

    meta: dict = {}
    metrics = provider.get_post_metrics_batch("tok", ["vid1"], video_meta=meta)
    assert mock_request.call_args.kwargs["params"]["part"] == "snippet,statistics"
    assert metrics["vid1"].video_views == 3
    assert meta["vid1"]["title"] == "Tom & Jerry"

    provider.get_post_metrics_batch("tok", ["vid1"])
    assert mock_request.call_args.kwargs["params"]["part"] == "statistics"


def test_mastodon_bodies_are_unescaped():
    provider = MastodonProvider({"instance_url": "https://masto.example"})
    provider._request = MagicMock(
        return_value=_resp(
            [
                {
                    "id": "n1",
                    "type": "mention",
                    "created_at": "2026-09-01T10:00:00.000Z",
                    "account": {"id": "a1", "display_name": "Ada", "acct": "ada"},
                    "status": {"id": "s1", "content": "<p>It&#39;s &lt;fine&gt;</p><p>ok</p>"},
                }
            ]
        )
    )
    (message,) = provider.get_messages("tok")
    assert message.text == "It's <fine>\n\nok"


def test_facebook_comment_rows_carry_the_post_caption_and_picture():
    provider = FacebookProvider({"client_id": "id", "client_secret": "secret", "page_id": "page-1"})
    created = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    provider._request = MagicMock(
        return_value=_resp(
            {
                "data": [
                    {
                        "id": "page-1_post-1",
                        "permalink_url": "https://facebook.example/post-1",
                        "message": "Our new launch",
                        "full_picture": "https://scontent.example/p.jpg",
                        "comments": {
                            "data": [
                                {
                                    "id": "c1",
                                    "message": "Nice",
                                    "created_time": created,
                                    "from": {"id": "u1", "name": "U"},
                                }
                            ]
                        },
                    }
                ]
            }
        )
    )
    (message,) = provider._fetch_post_comments("tok")
    fields = provider._request.call_args.kwargs["params"]["fields"]
    assert "message,full_picture" in fields
    assert message.extra["post_caption"] == "Our new launch"
    assert message.extra["post_picture_url"] == "https://scontent.example/p.jpg"


def test_instagram_comment_rows_carry_the_media_caption_and_thumbnail():
    stamp = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    request = MagicMock(
        return_value=_resp(
            {
                "data": [
                    {
                        "id": "m1",
                        "permalink": "https://instagram.example/p/m1",
                        "caption": "Reel caption",
                        "media_type": "VIDEO",
                        "media_url": "https://cdn.example/video.mp4",
                        "thumbnail_url": "https://cdn.example/thumb.jpg",
                        "comments": {
                            "data": [
                                {"id": "c1", "text": "Wow", "timestamp": stamp, "from": {"id": "u1", "username": "u"}}
                            ]
                        },
                    }
                ]
            }
        )
    )
    (message,) = fetch_instagram_comments(
        request,
        platform="instagram",
        host="https://graph.facebook.com",
        media_url="https://graph.facebook.com/v25.0/ig-1/media",
        access_token="tok",
        owner_id="ig-1",
    )
    assert "caption,media_type,media_url,thumbnail_url" in request.call_args.kwargs["params"]["fields"]
    assert message.extra["post_caption"] == "Reel caption"
    assert message.extra["post_picture_url"] == "https://cdn.example/thumb.jpg"
