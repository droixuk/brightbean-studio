"""YouTubeProvider read-back (DROIX): videos.list with every part, captions, per-video Analytics.

HTTP is mocked at ``_request``; nothing talks to YouTube.
"""

from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from providers.exceptions import APIError, QuotaExceededError
from providers.youtube import (
    ANALYTICS_BASE,
    API_BASE,
    VIDEO_PUBLIC_PARTS,
    VIDEO_READBACK_PARTS,
    YouTubeProvider,
    iso_duration_seconds,
    youtube_caption_readback,
    youtube_embed_html,
    youtube_video_readback,
)


def _response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.json = MagicMock(return_value=payload)
    return resp


FULL_ITEM = {
    "kind": "youtube#video",
    "etag": "e",
    "id": "vid1",
    "snippet": {
        "title": "GPD Win 5 &amp; more",
        "description": "Review",
        "tags": ["gpd"],
        "categoryId": "28",
        "defaultLanguage": "en-GB",
        "defaultAudioLanguage": "en",
        "publishedAt": "2026-12-01T10:00:00Z",
        "channelId": "UC1",
        "thumbnails": {"high": {"url": "https://i.ytimg.com/vi/vid1/hq.jpg", "width": 480, "height": 360}},
    },
    "status": {
        "uploadStatus": "processed",
        "privacyStatus": "private",
        "publishAt": "2026-12-05T18:00:00Z",
        "license": "youtube",
        "embeddable": True,
        "publicStatsViewable": True,
        "madeForKids": False,
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": False,
    },
    "contentDetails": {
        "duration": "PT15M33S",
        "dimension": "2d",
        "definition": "hd",
        "caption": "true",
        "licensedContent": True,
        "projection": "rectangular",
        "hasCustomThumbnail": True,
        "regionRestriction": {"blocked": ["DE"]},
        "contentRating": {"ytRating": "ytAgeRestricted"},
    },
    "statistics": {
        "viewCount": "1200",
        "likeCount": "80",
        "dislikeCount": "3",
        "favoriteCount": "0",
        "commentCount": "9",
    },
    "processingDetails": {
        "processingStatus": "processing",
        "processingProgress": {"partsTotal": "200", "partsProcessed": "50", "timeLeftMs": "90000"},
        "fileDetailsAvailability": "available",
        "processingIssuesAvailability": "available",
        "tagSuggestionsAvailability": "inProgress",
        "editorSuggestionsAvailability": "available",
        "thumbnailsAvailability": "available",
    },
    "fileDetails": {
        "fileName": "win5.mp4",
        "fileSize": "2147483648",
        "fileType": "video",
        "container": "mov",
        "videoStreams": [
            {
                "widthPixels": 3840,
                "heightPixels": 2160,
                "frameRateFps": 29.97,
                "codec": "h264",
                "bitrateBps": "40000000",
            }
        ],
        "audioStreams": [{"channelCount": 2, "codec": "aac", "bitrateBps": "320000"}],
        "durationMs": "933000",
        "bitrateBps": "40320000",
        "creationTime": "2026-11-30T09:00:00",
    },
    "suggestions": {
        "processingWarnings": ["inconsistentResolution"],
        "processingHints": ["nonStreamableMov"],
        "tagSuggestions": [{"tag": "handheld", "categoryRestricts": ["28"]}],
        "editorSuggestions": ["videoStabilize"],
    },
    "localizations": {"de": {"title": "Titel", "description": "Beschreibung"}},
    "topicDetails": {"topicCategories": ["https://en.wikipedia.org/wiki/Video_game_culture"]},
    "recordingDetails": {"recordingDate": "2026-11-30T00:00:00Z"},
    "player": {"embedHtml": '<iframe width="480" height="270" src="//www.youtube.com/embed/vid1"></iframe>'},
    "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
}


class TestVideosReadback:
    @patch.object(YouTubeProvider, "_request")
    def test_asks_for_every_part_50_ids_per_unit(self, mock_request):
        ids = [f"v{i}" for i in range(120)]
        mock_request.side_effect = lambda *a, **kw: _response(
            {"items": [{"id": v} for v in kw["params"]["id"].split(",")]}
        )
        provider = YouTubeProvider()

        out = provider.get_videos_readback("tok", ids + ["v0", ""])

        assert set(out) == set(ids)
        assert mock_request.call_count == 3
        assert provider.last_call_quota_units == 3
        for call in mock_request.call_args_list:
            assert call.args == ("GET", f"{API_BASE}/videos")
            assert call.kwargs["params"]["part"] == VIDEO_READBACK_PARTS
            assert len(call.kwargs["params"]["id"].split(",")) <= 50
        for part in (
            "snippet",
            "status",
            "contentDetails",
            "statistics",
            "processingDetails",
            "fileDetails",
            "suggestions",
            "localizations",
            "topicDetails",
            "recordingDetails",
            "player",
            "paidProductPlacementDetails",
        ):
            assert part in VIDEO_READBACK_PARTS.split(",")

    @patch.object(YouTubeProvider, "_request")
    def test_a_403_batch_is_bisected_and_a_lone_403_falls_back_to_public_parts(self, mock_request):
        def answer(*args, **kwargs):
            params = kwargs["params"]
            ids = params["id"].split(",")
            if "bad" in ids and params["part"] == VIDEO_READBACK_PARTS:
                raise APIError("forbidden", status_code=403, platform="YouTube")
            return _response({"items": [{"id": v, "part": params["part"]} for v in ids]})

        mock_request.side_effect = answer
        out = YouTubeProvider().get_videos_readback("tok", ["a", "bad", "c", "d"])

        assert set(out) == {"a", "bad", "c", "d"}
        assert out["bad"]["part"] == VIDEO_PUBLIC_PARTS
        assert out["a"]["part"] == VIDEO_READBACK_PARTS

    @patch.object(YouTubeProvider, "_request")
    def test_quota_refusal_is_raised_not_bisected(self, mock_request):
        mock_request.side_effect = QuotaExceededError("spent", status_code=403, quota_scope="data", platform="YouTube")
        with pytest.raises(QuotaExceededError):
            YouTubeProvider().get_videos_readback("tok", ["a", "b"])
        assert mock_request.call_count == 1

    def test_normalizes_every_part(self):
        out = youtube_video_readback(FULL_ITEM)

        assert out["video_id"] == "vid1"
        assert "kind" not in out["parts"] and "fileDetails" in out["parts"]
        assert out["snippet"]["title"] == "GPD Win 5 & more"
        assert out["snippet"]["thumbnail_url"].endswith("hq.jpg")
        assert out["status"]["privacy_status"] == "private"
        assert out["status"]["publish_at"] == "2026-12-05T18:00:00Z"
        assert out["content"]["duration_seconds"] == 933
        assert out["content"]["caption"] is True
        assert out["content"]["licensed_content"] is True
        assert out["content"]["age_restricted"] is True
        assert out["content"]["region_restriction"] == {"blocked": ["DE"]}
        assert out["statistics"] == {"views": 1200, "likes": 80, "dislikes": 3, "favorites": 0, "comments": 9}
        assert out["processing"]["percent"] == 25
        assert out["processing"]["time_left_ms"] == 90000
        assert out["file"]["video_streams"][0]["width"] == 3840
        assert out["file"]["audio_streams"][0]["channels"] == 2
        assert out["file"]["file_size"] == 2147483648
        assert out["suggestions"]["processing_warnings"] == ["inconsistentResolution"]
        assert out["suggestions"]["tag_suggestions"] == [{"tag": "handheld", "category_restricts": ["28"]}]
        assert out["suggestions"]["processing_errors"] == []
        assert out["localizations"] == {"de": {"title": "Titel", "description": "Beschreibung"}}
        assert out["topic_categories"] == ["https://en.wikipedia.org/wiki/Video_game_culture"]
        assert out["recording_date"] == "2026-11-30T00:00:00Z"
        assert out["player"]["embed_html"].startswith("<iframe")
        assert out["has_paid_product_placement"] is False

    def test_missing_parts_have_no_key(self):
        out = youtube_video_readback({"id": "v", "status": {"uploadStatus": "uploaded", "privacyStatus": "private"}})
        assert set(out) == {"video_id", "parts", "status"}

    def test_captions_flag_automatic_tracks_and_list_them_last(self):
        out = youtube_caption_readback(
            [
                {"id": "a", "snippet": {"language": "en", "trackKind": "ASR", "status": "serving"}},
                {"id": "b", "snippet": {"language": "de", "trackKind": "standard", "name": "DE", "isDraft": False}},
                {"id": "c", "snippet": {"language": "es", "status": "failed", "failureReason": "unknownFormat"}},
            ]
        )
        assert [t["id"] for t in out] == ["b", "c", "a"]
        assert out[-1]["automatic"] is True
        assert out[1]["failure_reason"] == "unknownFormat"

    def test_embed_html(self):
        assert youtube_embed_html("vid1", FULL_ITEM["player"]["embedHtml"]).startswith(
            '<iframe width="480" height="270" src="https://www.youtube.com/embed/vid1"'
        )
        standard = youtube_embed_html("vid1")
        assert 'src="https://www.youtube.com/embed/vid1"' in standard and "allowfullscreen" in standard
        assert youtube_embed_html("") == ""

    @pytest.mark.parametrize(
        ("value", "seconds"),
        [("PT15M33S", 933), ("PT1H2M3S", 3723), ("P1DT1S", 86401), ("PT0S", 0), ("", None), ("junk", None)],
    )
    def test_iso_duration(self, value, seconds):
        assert iso_duration_seconds(value) == seconds


def _report(columns, rows):
    return _response({"columnHeaders": [{"name": c} for c in columns], "rows": rows})


class TestVideoAnalytics:
    def _answer(self, calls, *, fail_kind=None):
        def answer(method, url, **kwargs):
            assert url == f"{ANALYTICS_BASE}/reports"
            params = kwargs["params"]
            calls.append(params)
            dims = params.get("dimensions", "")
            if fail_kind and fail_kind(params):
                raise APIError(
                    "bad request",
                    status_code=400,
                    platform="YouTube",
                    raw_response={"error": {"message": "Unknown identifier (engagedViews)"}},
                )
            if not dims and "views" in params["metrics"].split(","):
                return _report(params["metrics"].split(","), [[1000, 5000, 300, 45.5, 50, 2, 9, 4, 20, 1, 3, 0]])
            if not dims:
                return _report(params["metrics"].split(","), [[900, 100, 5, 0.05, 40, 2, 0.05]])
            if dims == "day":
                return _report(["day", *params["metrics"].split(",")], [["2026-12-01", 600, 3000, 30, 12, 1]])
            if dims == "elapsedVideoTimeRatio":
                return _report(
                    ["elapsedVideoTimeRatio", *params["metrics"].split(",")],
                    [[0.01, 1.0, 0.6, 10, 2], [0.5, 0.45, 0.55, 0, 5], [1.0, 0.2, 0.5, 0, 9]],
                )
            if dims == "insightTrafficSourceType":
                return _report(
                    ["insightTrafficSourceType", "views", "estimatedMinutesWatched"],
                    [["YT_SEARCH", 500, 2000], ["EXT_URL", 0, 0], ["RELATED_VIDEO", 300, 1500]],
                )
            if dims == "insightTrafficSourceDetail":
                return _report(
                    ["insightTrafficSourceDetail", "views", "estimatedMinutesWatched"], [["gpd win 5", 120, 600]]
                )
            if dims == "insightPlaybackLocationType":
                return _report(
                    ["insightPlaybackLocationType", "views", "estimatedMinutesWatched"], [["WATCH", 800, 4000]]
                )
            if dims == "deviceType,operatingSystem":
                return _report(
                    ["deviceType", "operatingSystem", "views", "estimatedMinutesWatched"],
                    [["MOBILE", "ANDROID", 300, 900], ["MOBILE", "IOS", 200, 700], ["DESKTOP", "WINDOWS", 500, 3400]],
                )
            if dims == "country":
                return _report(
                    ["country", "views", "estimatedMinutesWatched", "averageViewDuration"], [["GB", 400, 2000, 300]]
                )
            if dims == "ageGroup,gender":
                return _report(
                    ["ageGroup", "gender", "viewerPercentage"],
                    [["age25-34", "male", 60.0], ["age25-34", "female", 10.0]],
                )
            raise AssertionError(f"unexpected query {params}")

        return answer

    @patch.object(YouTubeProvider, "_request")
    def test_every_report_for_one_video(self, mock_request):
        calls = []
        mock_request.side_effect = self._answer(calls)

        out = YouTubeProvider().get_video_analytics("tok", "vid1", date(2026, 12, 1), date(2026, 12, 2))

        assert all(p["ids"] == "channel==MINE" and p["startDate"] == "2026-12-01" for p in calls)
        assert all(p["filters"].startswith("video==vid1") for p in calls)
        assert out["totals"]["views"] == 1000 and out["totals"]["averageViewDuration"] == 300
        assert out["totals"]["dislikes"] == 2 and out["totals"]["subscribersLost"] == 1
        assert out["engagement"]["cardClicks"] == 5
        assert out["daily"] == [
            {
                "date": "2026-12-01",
                "views": 600,
                "estimatedMinutesWatched": 3000,
                "likes": 30,
                "subscribersGained": 12,
                "subscribersLost": 1,
            }
        ]
        retention = next(p for p in calls if p.get("dimensions") == "elapsedVideoTimeRatio")
        assert retention["filters"] == "video==vid1"  # exactly one video, as the report requires
        assert out["retention"][1] == {
            "ratio": 0.5,
            "watch_ratio": 0.45,
            "relative": 0.55,
            "started": 0.0,
            "stopped": 5.0,
        }
        assert [r["key"] for r in out["traffic_sources"]] == ["YT_SEARCH", "RELATED_VIDEO", "EXT_URL"]
        assert out["traffic_sources"][0]["label"] == "YouTube search"
        details = [p for p in calls if p.get("dimensions") == "insightTrafficSourceDetail"]
        # Only the source types that brought views; sorted and capped as the report requires.
        assert sorted(p["filters"] for p in details) == [
            "video==vid1;insightTrafficSourceType==RELATED_VIDEO",
            "video==vid1;insightTrafficSourceType==YT_SEARCH",
        ]
        assert all(p["maxResults"] == 25 and p["sort"] == "-views" for p in details)
        assert out["traffic_details"]["YT_SEARCH"][0]["label"] == "gpd win 5"
        assert out["playback_locations"][0]["label"] == "Watch page"
        assert {r["key"]: r["views"] for r in out["devices"]} == {"DESKTOP": 500, "MOBILE": 500}
        assert out["operating_systems"][0]["key"] == "WINDOWS"
        assert out["countries"] == [
            {
                "key": "GB",
                "label": "GB",
                "views": 400,
                "watch_minutes": 2000,
                "share": 100.0,
                "average_view_duration": 300.0,
            }
        ]
        assert out["demographics"]["age"] == [{"key": "age25-34", "label": "25-34", "value": 70.0}]
        assert out["errors"] == {}

    @patch.object(YouTubeProvider, "_request")
    def test_a_refused_kind_is_recorded_and_the_rest_kept(self, mock_request):
        calls = []
        mock_request.side_effect = self._answer(calls, fail_kind=lambda p: "engagedViews" in p.get("metrics", ""))

        out = YouTubeProvider().get_video_analytics("tok", "vid1", date(2026, 12, 1), date(2026, 12, 2))

        assert "engagement" not in out
        assert out["errors"] == {"engagement": "Unknown identifier (engagedViews)"}
        assert out["totals"]["views"] == 1000

    @patch.object(YouTubeProvider, "_request")
    def test_spent_analytics_quota_raises(self, mock_request):
        mock_request.side_effect = QuotaExceededError(
            "spent", status_code=403, quota_scope="analytics", platform="YouTube"
        )
        with pytest.raises(QuotaExceededError):
            YouTubeProvider().get_video_analytics("tok", "vid1", date(2026, 12, 1), date(2026, 12, 2))
