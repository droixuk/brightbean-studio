"""YouTubeProvider captions and playlists methods (DROIX). HTTP is mocked at ``_request``."""

import json
from unittest.mock import MagicMock, patch

import pytest

from providers.exceptions import QuotaExceededError
from providers.youtube import API_BASE, UPLOAD_BASE, YouTubeProvider

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"


def _response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.json = MagicMock(return_value=payload)
    return resp


def _multipart(kwargs) -> tuple[dict, bytes, str]:
    """(metadata, media bytes, media content type) from a captured multipart request."""
    content_type = kwargs["headers"]["Content-Type"]
    assert content_type.startswith("multipart/related; boundary=")
    boundary = content_type.split("boundary=", 1)[1].encode()
    body = kwargs["data"]
    assert kwargs["headers"]["Content-Length"] == str(len(body))
    assert body.endswith(b"--" + boundary + b"--\r\n")
    parts = body.split(b"--" + boundary)
    # ['', metadata part, media part, '--\r\n']
    assert len(parts) == 4
    meta_headers, meta_body = parts[1].split(b"\r\n\r\n", 1)
    media_headers, media_body = parts[2].split(b"\r\n\r\n", 1)
    assert b"application/json" in meta_headers
    return json.loads(meta_body.strip()), media_body[: -len(b"\r\n")], media_headers.decode().split(": ", 1)[1]


class TestCaptionUpload:
    @patch.object(YouTubeProvider, "_request")
    def test_insert_is_one_multipart_post_with_snippet_and_file(self, mock_request):
        mock_request.return_value = _response({"id": "cap-1", "snippet": {"language": "de"}})
        provider = YouTubeProvider()

        result = provider.upload_caption("tok", "vid-1", language="de", name="", content=SRT, filename="de.srt")

        assert result["id"] == "cap-1"
        args, kwargs = mock_request.call_args
        assert args == ("POST", f"{UPLOAD_BASE}/captions")
        assert kwargs["access_token"] == "tok"
        assert kwargs["params"] == {"uploadType": "multipart", "part": "snippet"}
        metadata, media, media_type = _multipart(kwargs)
        assert metadata == {"snippet": {"videoId": "vid-1", "language": "de", "name": "", "isDraft": False}}
        assert media == SRT
        assert media_type == "application/octet-stream"
        assert provider.last_call_quota_units == 400

    @patch.object(YouTubeProvider, "_request")
    def test_vtt_goes_as_text_vtt(self, mock_request):
        mock_request.return_value = _response({"id": "cap-1"})
        vtt = b"WEBVTT\n\n00:01.000 --> 00:02.000\nHi\n"

        YouTubeProvider().upload_caption("tok", "vid", language="en", name="CC", content=vtt, filename="x/en.vtt")

        metadata, media, media_type = _multipart(mock_request.call_args.kwargs)
        assert media == vtt
        assert media_type == "text/vtt"
        assert metadata["snippet"]["name"] == "CC"

    @patch.object(YouTubeProvider, "_request")
    def test_boundary_never_appears_in_the_file(self, mock_request):
        mock_request.return_value = _response({"id": "cap-1"})
        with patch("providers.youtube.os.urandom", side_effect=[b"\x00" * 12, b"\x01" * 12]):
            hostile = SRT + f"--bb-caption-{'00' * 12}\n".encode()
            YouTubeProvider().upload_caption("tok", "vid", language="en", name="", content=hostile)

        boundary = mock_request.call_args.kwargs["headers"]["Content-Type"].split("boundary=")[1]
        assert boundary == f"bb-caption-{'01' * 12}"
        _metadata, media, _ = _multipart(mock_request.call_args.kwargs)
        assert media == hostile

    @patch.object(YouTubeProvider, "_request")
    def test_update_is_a_put_carrying_the_caption_id(self, mock_request):
        mock_request.return_value = _response({"id": "cap-1"})
        provider = YouTubeProvider()

        provider.update_caption("tok", "cap-1", content=SRT, filename="de.srt")

        args, kwargs = mock_request.call_args
        assert args == ("PUT", f"{UPLOAD_BASE}/captions")
        assert kwargs["params"] == {"uploadType": "multipart", "part": "snippet"}
        metadata, media, _ = _multipart(kwargs)
        assert metadata == {"id": "cap-1", "snippet": {"isDraft": False}}
        assert media == SRT
        assert provider.last_call_quota_units == 450

    @patch.object(YouTubeProvider, "_request")
    def test_list_and_delete(self, mock_request):
        mock_request.return_value = _response({"items": [{"id": "cap-1"}, {"id": "cap-asr"}]})
        provider = YouTubeProvider()

        assert [c["id"] for c in provider.list_captions("tok", "vid-1")] == ["cap-1", "cap-asr"]
        args, kwargs = mock_request.call_args
        assert args == ("GET", f"{API_BASE}/captions")
        assert kwargs["params"] == {"part": "snippet", "videoId": "vid-1"}

        provider.delete_caption("tok", "cap-1")
        args, kwargs = mock_request.call_args
        assert args == ("DELETE", f"{API_BASE}/captions")
        assert kwargs["params"] == {"id": "cap-1"}
        assert provider.last_call_quota_units == 100

    def test_caption_quota_refusal_is_filed_under_the_regular_pool(self):
        """captions.insert lives on the upload host but spends the regular 10,000-unit pool."""
        resp = MagicMock()
        resp.status_code = 403
        resp.url = f"{UPLOAD_BASE}/captions?uploadType=multipart&part=snippet"
        resp.headers = {}
        body = {"error": {"code": 403, "errors": [{"reason": "quotaExceeded", "domain": "youtube.quota"}]}}
        resp.text = json.dumps(body)
        resp.json = MagicMock(return_value=body)

        exc = YouTubeProvider()._error_for_response(resp)

        assert isinstance(exc, QuotaExceededError)
        assert exc.quota_scope == "data"


class TestPlaylists:
    @patch.object(YouTubeProvider, "_request")
    def test_list_playlists_pages_and_flattens(self, mock_request):
        mock_request.side_effect = [
            _response(
                {
                    "items": [
                        {
                            "id": "PL1",
                            "snippet": {"title": "Reviews"},
                            "status": {"privacyStatus": "public"},
                            "contentDetails": {"itemCount": 12},
                        }
                    ],
                    "nextPageToken": "p2",
                }
            ),
            _response({"items": [{"id": "PL2", "snippet": {"title": "Shorts"}}, {"snippet": {"title": "no id"}}]}),
        ]
        provider = YouTubeProvider()

        playlists = provider.list_playlists("tok")

        assert playlists == [
            {"id": "PL1", "title": "Reviews", "privacy_status": "public", "item_count": 12},
            {"id": "PL2", "title": "Shorts", "privacy_status": "", "item_count": None},
        ]
        first, second = mock_request.call_args_list
        assert first.args == ("GET", f"{API_BASE}/playlists")
        assert first.kwargs["params"]["mine"] == "true"
        assert first.kwargs["params"]["maxResults"] == 50
        assert "pageToken" not in first.kwargs["params"]
        assert second.kwargs["params"]["pageToken"] == "p2"
        assert provider.last_call_quota_units == 2

    @patch.object(YouTubeProvider, "_request")
    def test_list_playlists_stops_at_the_page_cap(self, mock_request):
        mock_request.return_value = _response({"items": [], "nextPageToken": "more"})

        YouTubeProvider().list_playlists("tok", max_pages=3)

        assert mock_request.call_count == 3

    @pytest.mark.parametrize(("items", "expected"), [([{"id": "PLI-1"}], "PLI-1"), ([], None)])
    @patch.object(YouTubeProvider, "_request")
    def test_find_playlist_item(self, mock_request, items, expected):
        mock_request.return_value = _response({"items": items})

        assert YouTubeProvider().find_playlist_item("tok", "PL1", "vid-1") == expected
        args, kwargs = mock_request.call_args
        assert args == ("GET", f"{API_BASE}/playlistItems")
        assert kwargs["params"]["playlistId"] == "PL1"
        assert kwargs["params"]["videoId"] == "vid-1"

    @patch.object(YouTubeProvider, "_request")
    def test_add_to_playlist(self, mock_request):
        mock_request.return_value = _response({"id": "PLI-9"})
        provider = YouTubeProvider()

        assert provider.add_to_playlist("tok", "PL1", "vid-1") == "PLI-9"
        args, kwargs = mock_request.call_args
        assert args == ("POST", f"{API_BASE}/playlistItems")
        assert kwargs["params"] == {"part": "snippet"}
        assert kwargs["json"] == {
            "snippet": {"playlistId": "PL1", "resourceId": {"kind": "youtube#video", "videoId": "vid-1"}}
        }
        assert provider.last_call_quota_units == 50
