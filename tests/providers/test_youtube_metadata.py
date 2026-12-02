"""YouTube metadata (DROIX): the videos.insert body, edits after upload, and the text limits.

All HTTP is mocked at ``YouTubeProvider._request``.
"""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from providers.exceptions import APIError, PublishError, QuotaExceededError
from providers.types import PostType, PublishContent
from providers.youtube import (
    API_BASE,
    UPLOAD_BASE,
    YouTubeProvider,
    build_video_resource,
    fit_youtube_tags,
    strip_angle_brackets,
    thumbnail_error_message,
    truncate_utf8,
    youtube_description,
    youtube_localizations,
    youtube_recording_date,
    youtube_tags_length,
    youtube_title,
)


def _response(payload: dict | None = None, headers: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.json = MagicMock(return_value=payload or {})
    resp.headers = headers or {}
    resp.status_code = 200
    return resp


# ---------------------------------------------------------------------------
# Text limits
# ---------------------------------------------------------------------------


class TestTextLimits:
    def test_angle_brackets_are_stripped_from_titles_and_descriptions(self):
        assert strip_angle_brackets("I <3 <b>handhelds</b>") == "I 3 bhandhelds/b"
        assert youtube_title("<Review> of the GPD Win 5") == "Review of the GPD Win 5"
        assert youtube_description("a -> b") == "a - b"

    def test_title_is_cut_to_100_characters(self):
        assert len(youtube_title("x" * 150)) == 100

    def test_description_is_cut_to_5000_bytes_not_characters(self):
        japanese = "日本語" * 2000  # 6,000 characters, 18,000 bytes
        cut = youtube_description(japanese)
        assert len(cut.encode("utf-8")) <= 5000
        # Never mid-character: 5000 // 3 whole characters survive.
        assert cut == japanese[: 5000 // 3]

    def test_truncate_utf8_leaves_short_text_alone(self):
        assert truncate_utf8("héllo", 5000) == "héllo"
        assert truncate_utf8("", 10) == ""

    def test_tag_with_a_space_costs_two_extra_characters(self):
        assert youtube_tags_length(["gpd", "win 5"]) == 3 + 1 + 5 + 2
        assert youtube_tags_length([]) == 0

    def test_fit_counts_quotes_and_commas(self):
        # 10 tags of 48 chars with a space = 50 each + 9 commas = 509 > 500.
        tags = [f"{'a' * 24} {i:02d}{'b' * 21}" for i in range(10)]
        fitted = fit_youtube_tags(tags)
        assert len(fitted) == 9
        assert youtube_tags_length(fitted) <= 500

    def test_fit_dedupes_strips_and_drops_angle_brackets(self):
        assert fit_youtube_tags([" a ", "a", "", "<b>", "c"]) == ["a", "b", "c"]

    def test_recording_date(self):
        assert youtube_recording_date("2026-11-30") == "2026-11-30T00:00:00Z"
        assert youtube_recording_date("2026-02-30") == ""
        assert youtube_recording_date("") == ""
        assert youtube_recording_date("yesterday") == ""

    def test_localizations_drop_the_default_language_and_untitled_rows(self):
        locs = youtube_localizations(
            {
                "de": {"title": "<Titel>", "description": "Ä" * 3000},
                "en-GB": {"title": "same as default"},
                "fr": {"title": "  ", "description": "no title"},
                "it": "not a dict",
            },
            default_language="en-GB",
        )
        assert list(locs) == ["de"]
        assert locs["de"]["title"] == "Titel"
        assert len(locs["de"]["description"].encode("utf-8")) <= 5000

    def test_thumbnail_error_messages_carry_no_response_body(self):
        assert "quota" in thumbnail_error_message(QuotaExceededError("x", platform="YouTube"))
        forbidden = APIError("body with secrets", status_code=403, platform="YouTube")
        assert "verified" in thumbnail_error_message(forbidden)
        assert "secrets" not in thumbnail_error_message(forbidden)
        assert "JPEG or PNG" in thumbnail_error_message(APIError("x", status_code=400, platform="YouTube"))
        assert "HTTP 500" in thumbnail_error_message(APIError("x", status_code=500, platform="YouTube"))
        assert "read" in thumbnail_error_message(FileNotFoundError("gone"))


# ---------------------------------------------------------------------------
# videos.insert body
# ---------------------------------------------------------------------------


class TestBuildVideoResource:
    def test_defaults_send_only_the_basics(self):
        metadata, parts, params = build_video_resource({}, title="T", description="D")
        assert parts == ["snippet", "status"]
        assert params == {}
        assert metadata == {
            "snippet": {"title": "T", "description": "D", "tags": [], "categoryId": "22"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        }

    def test_every_setting(self):
        extra = {
            "privacy_status": "unlisted",
            "self_declared_made_for_kids": False,
            "tags": ["gpd", "win 5"],
            "category_id": "28",
            "contains_synthetic_media": True,
            "has_paid_product_placement": False,
            "notify_subscribers": False,
            "license": "creativeCommon",
            "embeddable": False,
            "public_stats_viewable": True,
            "recording_date": "2026-11-30",
            "default_language": "en-GB",
            "default_audio_language": "en-GB",
            "localizations": {"de": {"title": "Titel", "description": "B"}},
        }
        metadata, parts, params = build_video_resource(extra, title="T", description="D")
        assert parts == ["snippet", "status", "localizations", "paidProductPlacementDetails", "recordingDetails"]
        assert params == {"notifySubscribers": "false"}
        assert metadata["snippet"] == {
            "title": "T",
            "description": "D",
            "tags": ["gpd", "win 5"],
            "categoryId": "28",
            "defaultLanguage": "en-GB",
            "defaultAudioLanguage": "en-GB",
        }
        assert metadata["status"] == {
            "privacyStatus": "unlisted",
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": True,
            "license": "creativeCommon",
            "embeddable": False,
            "publicStatsViewable": True,
        }
        assert metadata["paidProductPlacementDetails"] == {"hasPaidProductPlacement": False}
        assert metadata["recordingDetails"] == {"recordingDate": "2026-11-30T00:00:00Z"}
        assert metadata["localizations"] == {"de": {"title": "Titel", "description": "B"}}

    def test_paid_promotion_is_sent_only_when_declared(self):
        metadata, parts, _ = build_video_resource({"has_paid_product_placement": None}, title="T", description="")
        assert "paidProductPlacementDetails" not in metadata
        assert "paidProductPlacementDetails" not in parts
        metadata, parts, _ = build_video_resource({"has_paid_product_placement": True}, title="T", description="")
        assert metadata["paidProductPlacementDetails"] == {"hasPaidProductPlacement": True}

    def test_notify_subscribers_true_or_unset_sends_no_parameter(self):
        for value in (True, None):
            _, _, params = build_video_resource({"notify_subscribers": value}, title="T", description="")
            assert params == {}

    def test_invalid_values_fall_back(self):
        metadata, _, _ = build_video_resource(
            {"privacy_status": "secret", "license": "gpl", "recording_date": "soon"}, title="T", description=""
        )
        assert metadata["status"]["privacyStatus"] == "public"
        assert "license" not in metadata["status"]
        assert "recordingDetails" not in metadata

    def test_publish_at_forces_private(self):
        metadata, _, _ = build_video_resource(
            {"privacy_status": "public"}, title="T", description="", publish_at="2026-12-03T17:00:00Z"
        )
        assert metadata["status"]["privacyStatus"] == "private"
        assert metadata["status"]["publishAt"] == "2026-12-03T17:00:00Z"

    def test_text_limits_apply(self):
        metadata, _, _ = build_video_resource(
            {"tags": ["x" * 300, "y" * 300]}, title="<T>" + "t" * 200, description="é" * 4000
        )
        assert metadata["snippet"]["title"] == "T" + "t" * 99
        assert len(metadata["snippet"]["description"].encode("utf-8")) <= 5000
        assert metadata["snippet"]["tags"] == ["x" * 300]


class TestPublishPost:
    def _publish(self, tmp_path, extra, *, post_type=PostType.VIDEO, thumb_side_effect=None):
        video = tmp_path / "v.mp4"
        video.write_bytes(b"\x00" * 16)
        thumb = tmp_path / "t.jpg"
        thumb.write_bytes(b"\xff\xd8\xff")
        extra = {"thumbnail_file": str(thumb), **extra}
        responses = [_response(headers={"Location": "https://upload.example/s"}), _response({"id": "vid123"})]
        if thumb_side_effect is not None:
            responses.append(thumb_side_effect)
        else:
            responses.append(_response())
        with patch.object(YouTubeProvider, "_request", side_effect=responses) as req:
            result = YouTubeProvider().publish_post(
                "token",
                PublishContent(title="T", description="D", post_type=post_type, media_files=[str(video)], extra=extra),
            )
        return result, req

    def test_query_carries_parts_and_notify_subscribers(self, tmp_path):
        _, req = self._publish(tmp_path, {"notify_subscribers": False, "has_paid_product_placement": True})
        params = req.call_args_list[0].kwargs["params"]
        assert params["part"] == "snippet,status,paidProductPlacementDetails"
        assert params["notifySubscribers"] == "false"
        assert params["uploadType"] == "resumable"

    def test_thumbnail_set_is_reported(self, tmp_path):
        result, req = self._publish(tmp_path, {})
        assert result.extra == {"youtube_thumbnail": {"status": "set"}}
        thumb_call = req.call_args_list[2]
        assert thumb_call.args == ("POST", f"{UPLOAD_BASE}/thumbnails/set")
        assert thumb_call.kwargs["params"]["videoId"] == "vid123"

    def test_thumbnail_failure_is_reported_not_swallowed(self, tmp_path):
        result, _ = self._publish(
            tmp_path, {}, thumb_side_effect=APIError("refused", status_code=403, platform="YouTube")
        )
        assert result.platform_post_id == "vid123"
        assert result.extra["youtube_thumbnail"]["status"] == "failed"
        assert "verified" in result.extra["youtube_thumbnail"]["error"]

    def test_short_thumbnail_is_deferred(self, tmp_path):
        result, req = self._publish(tmp_path, {"defer_thumbnail": True})
        assert result.extra == {"youtube_thumbnail": {"status": "pending"}}
        assert req.call_count == 2  # no thumbnails.set yet

    def test_short_post_type_also_defers(self, tmp_path):
        result, _ = self._publish(tmp_path, {}, post_type=PostType.SHORT)
        assert result.extra["youtube_thumbnail"]["status"] == "pending"

    def test_no_thumbnail_no_extra(self, tmp_path):
        video = tmp_path / "v.mp4"
        video.write_bytes(b"\x00")
        responses = [_response(headers={"Location": "https://upload.example/s"}), _response({"id": "vid1"})]
        with patch.object(YouTubeProvider, "_request", side_effect=responses):
            result = YouTubeProvider().publish_post(
                "token", PublishContent(title="T", post_type=PostType.VIDEO, media_files=[str(video)], extra={})
            )
        assert result.extra == {}


# ---------------------------------------------------------------------------
# videos.update (edits after upload)
# ---------------------------------------------------------------------------


CURRENT = {
    "snippet": {
        "title": "Old title",
        "description": "Old description",
        "tags": ["old"],
        "categoryId": "22",
        "defaultLanguage": "en-GB",
        "defaultAudioLanguage": "en-GB",
        "channelId": "UC123",
        "publishedAt": "2026-12-01T10:00:00Z",
    },
    "status": {
        "uploadStatus": "processed",
        "privacyStatus": "public",
        "license": "youtube",
        "embeddable": True,
        "publicStatsViewable": True,
        "madeForKids": False,
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": False,
    },
    "localizations": {"fr": {"title": "Titre", "description": "Studio-added"}},
    "recordingDetails": {},
    "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
}


class TestUpdateVideo:
    def _update(self, desired, *, current=None, dry_run=False):
        item = {"id": "vid123", **(current if current is not None else CURRENT)}
        with patch.object(
            YouTubeProvider, "_request", side_effect=[_response({"items": [item]}), _response({})]
        ) as req:
            outcome = YouTubeProvider().update_video("token", "vid123", desired, dry_run=dry_run)
        return outcome, req

    def test_reads_every_editable_part_first(self):
        _, req = self._update({})
        get_call = req.call_args_list[0]
        assert get_call.args == ("GET", f"{API_BASE}/videos")
        assert get_call.kwargs["params"] == {
            "part": "snippet,status,localizations,recordingDetails,paidProductPlacementDetails",
            "id": "vid123",
        }

    def test_nothing_differs_nothing_is_written(self):
        outcome, req = self._update(
            {
                "snippet": {"title": "Old title", "description": "Old description", "tags": ["old"]},
                "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
            }
        )
        assert outcome == {"changed": [], "not_updatable": []}
        assert req.call_count == 1

    def test_snippet_change_sends_the_whole_snippet_with_category(self):
        outcome, req = self._update({"snippet": {"title": "New title", "tags": ["new", "tags"]}})
        assert outcome["changed"] == ["title", "tags"]
        put = req.call_args_list[1]
        assert put.args == ("PUT", f"{API_BASE}/videos")
        assert put.kwargs["params"] == {"part": "snippet"}
        assert put.kwargs["json"] == {
            "id": "vid123",
            "snippet": {
                "title": "New title",
                "description": "Old description",
                "tags": ["new", "tags"],
                "categoryId": "22",
                "defaultLanguage": "en-GB",
                "defaultAudioLanguage": "en-GB",
            },
        }

    def test_category_change(self):
        outcome, req = self._update({"snippet": {"categoryId": "28"}})
        assert outcome["changed"] == ["category_id"]
        assert req.call_args_list[1].kwargs["json"]["snippet"]["categoryId"] == "28"

    def test_default_language_is_never_cleared(self):
        outcome, req = self._update({"snippet": {"defaultLanguage": ""}})
        assert outcome["changed"] == []
        assert req.call_count == 1

    def test_audio_language_difference_is_reported_not_sent(self):
        outcome, req = self._update({"snippet": {"defaultAudioLanguage": "de"}})
        assert outcome == {"changed": [], "not_updatable": ["default_audio_language"]}
        assert req.call_count == 1

    def test_status_change_keeps_the_other_status_fields(self):
        outcome, req = self._update({"status": {"privacyStatus": "unlisted", "containsSyntheticMedia": True}})
        assert outcome["changed"] == ["privacy_status", "contains_synthetic_media"]
        put = req.call_args_list[1].kwargs
        assert put["params"] == {"part": "status"}
        assert put["json"]["status"] == {
            "privacyStatus": "unlisted",
            "license": "youtube",
            "embeddable": True,
            "publicStatsViewable": True,
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": True,
        }

    def test_going_public_drops_publish_at(self):
        current = {**CURRENT, "status": {"privacyStatus": "private", "publishAt": "2026-12-05T09:00:00Z"}}
        _, req = self._update({"status": {"privacyStatus": "public"}}, current=current)
        assert req.call_args_list[1].kwargs["json"]["status"] == {"privacyStatus": "public"}

    def test_a_scheduled_video_keeps_publish_at_when_privacy_is_not_sent(self):
        current = {**CURRENT, "status": {"privacyStatus": "private", "publishAt": "2026-12-05T09:00:00Z"}}
        _, req = self._update({"status": {"embeddable": False}}, current=current)
        assert req.call_args_list[1].kwargs["json"]["status"] == {
            "privacyStatus": "private",
            "publishAt": "2026-12-05T09:00:00Z",
            "embeddable": False,
        }

    def test_absent_false_flags_are_not_a_change(self):
        current = {**CURRENT, "status": {"privacyStatus": "public"}}
        outcome, req = self._update(
            {"status": {"selfDeclaredMadeForKids": False, "containsSyntheticMedia": False}}, current=current
        )
        assert outcome["changed"] == []
        assert req.call_count == 1

    def test_translations_are_merged_never_replaced(self):
        outcome, req = self._update({"localizations": {"de": {"title": "Titel", "description": "B"}}})
        assert outcome["changed"] == ["localizations.de"]
        put = req.call_args_list[1].kwargs
        assert put["params"] == {"part": "localizations"}
        assert put["json"]["localizations"] == {
            "fr": {"title": "Titre", "description": "Studio-added"},
            "de": {"title": "Titel", "description": "B"},
        }

    def test_translations_need_a_video_language(self):
        current = {**CURRENT, "snippet": {"title": "T", "categoryId": "22"}}
        outcome, req = self._update({"localizations": {"de": {"title": "Titel"}}}, current=current)
        assert outcome == {"changed": [], "not_updatable": ["localizations"]}
        assert req.call_count == 1

    def test_translation_sent_with_a_new_video_language(self):
        current = {**CURRENT, "snippet": {"title": "T", "categoryId": "22"}, "localizations": {}}
        outcome, req = self._update(
            {"snippet": {"defaultLanguage": "en-GB"}, "localizations": {"de": {"title": "Titel"}}}, current=current
        )
        assert outcome["changed"] == ["default_language", "localizations.de"]
        assert req.call_args_list[1].kwargs["params"] == {"part": "snippet,localizations"}

    def test_recording_date_and_paid_placement(self):
        outcome, req = self._update({"recordingDate": "2026-11-30T00:00:00Z", "hasPaidProductPlacement": True})
        assert outcome["changed"] == ["recording_date", "has_paid_product_placement"]
        put = req.call_args_list[1].kwargs
        assert put["params"] == {"part": "recordingDetails,paidProductPlacementDetails"}
        assert put["json"]["recordingDetails"] == {"recordingDate": "2026-11-30T00:00:00Z"}
        assert put["json"]["paidProductPlacementDetails"] == {"hasPaidProductPlacement": True}

    def test_same_recording_date_is_no_change(self):
        current = {**CURRENT, "recordingDetails": {"recordingDate": "2026-11-30T00:00:00Z"}}
        outcome, _ = self._update({"recordingDate": "2026-11-30T00:00:00Z"}, current=current)
        assert outcome["changed"] == []

    def test_dry_run_reads_but_never_writes(self):
        outcome, req = self._update({"snippet": {"title": "New"}}, dry_run=True)
        assert outcome["changed"] == ["title"]
        assert req.call_count == 1

    def test_missing_video_raises(self):
        with (
            patch.object(YouTubeProvider, "_request", return_value=_response({"items": []})),
            pytest.raises(PublishError),
        ):
            YouTubeProvider().update_video("token", "gone", {"snippet": {"title": "x"}})


class TestDeleteAndOptions:
    def test_delete_video(self):
        with patch.object(YouTubeProvider, "_request", return_value=_response()) as req:
            YouTubeProvider().delete_video("token", "vid123")
        assert req.call_args.args == ("DELETE", f"{API_BASE}/videos")
        assert req.call_args.kwargs["params"] == {"id": "vid123"}

    def test_delete_of_a_video_already_gone_is_fine(self):
        with patch.object(
            YouTubeProvider, "_request", side_effect=APIError("not found", status_code=404, platform="YouTube")
        ):
            YouTubeProvider().delete_video("token", "vid123")

    def test_delete_other_errors_raise(self):
        with (
            patch.object(
                YouTubeProvider, "_request", side_effect=APIError("forbidden", status_code=403, platform="YouTube")
            ),
            pytest.raises(APIError),
        ):
            YouTubeProvider().delete_video("token", "vid123")

    def test_categories_keep_only_assignable(self):
        body = {
            "items": [
                {"id": "28", "snippet": {"title": "Science &amp; Technology", "assignable": True}},
                {"id": "18", "snippet": {"title": "Short Movies", "assignable": False}},
            ]
        }
        with patch.object(YouTubeProvider, "_request", return_value=_response(body)) as req:
            rows = YouTubeProvider().list_video_categories("token", region_code="GB")
        assert rows == [{"id": "28", "title": "Science & Technology"}]
        assert req.call_args.kwargs["params"]["regionCode"] == "GB"

    def test_languages(self):
        body = {"items": [{"id": "en-GB", "snippet": {"hl": "en-GB", "name": "English (UK)"}}]}
        with patch.object(YouTubeProvider, "_request", return_value=_response(body)):
            assert YouTubeProvider().list_i18n_languages("token") == [{"id": "en-GB", "name": "English (UK)"}]

    def test_channel_country(self):
        body = {"items": [{"id": "UC1", "snippet": {"country": "gb"}}]}
        with patch.object(YouTubeProvider, "_request", return_value=_response(body)) as req:
            assert YouTubeProvider().get_channel_country("token", "UC1") == "GB"
        assert req.call_args.kwargs["params"] == {"part": "snippet", "id": "UC1"}
        with patch.object(YouTubeProvider, "_request", return_value=_response({"items": [{"snippet": {}}]})):
            assert YouTubeProvider().get_channel_country("token", "UC1") == ""

    @pytest.mark.parametrize(
        ("item", "expected"),
        [
            ({"processingDetails": {"processingStatus": "succeeded"}}, "succeeded"),
            ({"status": {"uploadStatus": "processed"}}, "succeeded"),
            ({"processingDetails": {"processingStatus": "processing"}}, "processing"),
            ({"processingDetails": {"processingStatus": "failed"}}, "failed"),
            ({"status": {"uploadStatus": "rejected"}}, "failed"),
        ],
    )
    def test_video_processed(self, item, expected):
        with patch.object(YouTubeProvider, "_request", return_value=_response({"items": [item]})):
            assert YouTubeProvider().video_processed("token", "vid123") == expected


def test_delete_404_classification_from_a_real_response():
    """A real 404 response becomes the APIError delete_video tolerates."""
    response = httpx.Response(
        404,
        json={"error": {"errors": [{"reason": "videoNotFound"}]}},
        request=httpx.Request("DELETE", f"{API_BASE}/videos?id=vid123"),
    )
    error = YouTubeProvider()._error_for_response(response)
    assert isinstance(error, APIError)
    assert error.status_code == 404
