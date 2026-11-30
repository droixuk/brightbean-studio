"""Google Business Profile: local post payloads per type, and listing photos.

HTTP goes through a real ``httpx.MockTransport``, so the assertions are on the
requests Brightbean actually sends to Google.
"""

import json
from unittest.mock import patch

import httpx
import pytest

from providers.exceptions import PublishError
from providers.google_business import (
    MEDIA_UPLOAD_API,
    POSTS_API,
    GoogleBusinessProvider,
    build_local_post_body,
    normalize_photo_category,
)
from providers.types import PublishContent

TOKEN = "ya29.token"
PARENT = "accounts/222/locations/456"
_REAL_CLIENT = httpx.Client

EVENT_KEYS = {
    "event_title": "Summer sale",
    "event_start_date": "2026-12-05",
    "event_start_time": "09:30",
    "event_end_date": "2026-12-07",
    "event_end_time": "18:00",
}


def _provider() -> GoogleBusinessProvider:
    # A configured account + location skips the location lookup entirely.
    return GoogleBusinessProvider(
        {"client_id": "id", "client_secret": "secret", "account_id": "accounts/222", "location_id": "locations/456"}
    )


class FakeGoogle:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.media_pages: list[dict] = [{"mediaItems": []}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url.endswith("/localPosts"):
            return httpx.Response(200, json={"name": f"{PARENT}/localPosts/1"})
        if url == f"{POSTS_API}/{PARENT}/media:startUpload":
            return httpx.Response(200, json={"resourceName": "upload-ref-1"})
        if url == f"{MEDIA_UPLOAD_API}/upload-ref-1":
            return httpx.Response(200, json={})
        if url == f"{POSTS_API}/{PARENT}/media" and request.method == "GET":
            token = request.url.params.get("pageToken")
            return httpx.Response(200, json=self.media_pages[int(token) if token else 0])
        if url == f"{POSTS_API}/{PARENT}/media" and request.method == "POST":
            return httpx.Response(200, json={"name": f"{PARENT}/media/m1", **json.loads(request.content)})
        if url.startswith(f"{POSTS_API}/{PARENT}/media/") and request.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": {"code": 404, "message": url}})


@pytest.fixture
def google():
    fake = FakeGoogle()

    def client(*args, **kwargs):
        return _REAL_CLIENT(*args, transport=httpx.MockTransport(fake), **kwargs)

    with patch("providers.base.httpx.Client", client):
        yield fake


def _sent_body(google: FakeGoogle) -> dict:
    return json.loads(google.requests[-1].content)


class TestLocalPostBody:
    def test_standard_without_a_button(self):
        body = build_local_post_body("Hello", {})

        assert body == {"languageCode": "en", "summary": "Hello", "topicType": "STANDARD"}

    def test_standard_with_a_button(self):
        body = build_local_post_body("Hi", {"cta_type": "LEARN_MORE", "cta_url": "https://droix.ai"})

        assert body["callToAction"] == {"actionType": "LEARN_MORE", "url": "https://droix.ai"}

    def test_call_button_sends_no_url(self):
        body = build_local_post_body("Hi", {"cta_type": "CALL", "cta_url": "https://ignored.example"})

        assert body["callToAction"] == {"actionType": "CALL"}

    def test_deprecated_get_offer_button_is_dropped(self):
        body = build_local_post_body("Hi", {"cta_type": "GET_OFFER", "cta_url": "https://droix.ai"})

        assert "callToAction" not in body

    def test_button_without_a_url_is_dropped(self):
        assert "callToAction" not in build_local_post_body("Hi", {"cta_type": "BOOK"})

    def test_event_gets_the_full_schedule(self):
        body = build_local_post_body(
            "Come along", {"topic_type": "EVENT", **EVENT_KEYS, "cta_type": "BOOK", "cta_url": "https://x.example"}
        )

        assert body["topicType"] == "EVENT"
        assert body["event"] == {
            "title": "Summer sale",
            "schedule": {
                "startDate": {"year": 2026, "month": 12, "day": 5},
                "startTime": {"hours": 9, "minutes": 30},
                "endDate": {"year": 2026, "month": 12, "day": 7},
                "endTime": {"hours": 18, "minutes": 0},
            },
        }
        assert body["callToAction"] == {"actionType": "BOOK", "url": "https://x.example"}
        assert "offer" not in body

    def test_event_without_times_spans_whole_days(self):
        keys = {k: v for k, v in EVENT_KEYS.items() if not k.endswith("_time")}

        body = build_local_post_body("", {"topic_type": "EVENT", **keys})

        assert body["event"]["schedule"]["startTime"] == {"hours": 0, "minutes": 0}
        assert body["event"]["schedule"]["endTime"] == {"hours": 23, "minutes": 59}

    def test_offer_has_details_and_never_a_button(self):
        body = build_local_post_body(
            "10% off",
            {
                "topic_type": "OFFER",
                **EVENT_KEYS,
                "offer_coupon_code": "DROIX10",
                "offer_redeem_url": "https://droix.ai/offer",
                "offer_terms": "One per customer",
                "cta_type": "LEARN_MORE",
                "cta_url": "https://droix.ai",
            },
        )

        assert body["topicType"] == "OFFER"
        assert body["event"]["title"] == "Summer sale"
        assert body["offer"] == {
            "couponCode": "DROIX10",
            "redeemOnlineUrl": "https://droix.ai/offer",
            "termsConditions": "One per customer",
        }
        assert "callToAction" not in body

    def test_offer_without_details_has_no_offer_object(self):
        body = build_local_post_body("", {"topic_type": "OFFER", **EVENT_KEYS})

        assert "offer" not in body

    def test_event_without_schedule_fails_permanently(self):
        with pytest.raises(PublishError) as excinfo:
            build_local_post_body("", {"topic_type": "EVENT", "event_title": "No dates"})

        assert excinfo.value.retryable is False

    def test_legacy_event_and_offer_dicts_still_pass_through(self):
        event = {"title": "Old", "schedule": {"startDate": {"year": 2026, "month": 1, "day": 1}}}

        body = build_local_post_body("", {"topic_type": "OFFER", "event": event, "offer": {"couponCode": "X"}})

        assert body["event"] == event
        assert body["offer"] == {"couponCode": "X"}

    def test_alert_and_unknown_types_fall_back_to_standard(self):
        assert build_local_post_body("", {"topic_type": "ALERT"})["topicType"] == "STANDARD"

    def test_photos_are_attached(self):
        body = build_local_post_body("", {}, ["https://cdn.example/a.jpg"])

        assert body["media"] == [{"mediaFormat": "PHOTO", "sourceUrl": "https://cdn.example/a.jpg"}]


class TestPublishPost:
    def test_sends_the_built_offer_body(self, google):
        _provider().publish_post(TOKEN, PublishContent(text="Deal", extra={"topic_type": "OFFER", **EVENT_KEYS}))

        assert str(google.requests[-1].url) == f"{POSTS_API}/{PARENT}/localPosts"
        body = _sent_body(google)
        assert body["topicType"] == "OFFER"
        assert body["event"]["title"] == "Summer sale"

    def test_invalid_event_fails_before_any_request(self, google):
        with pytest.raises(PublishError):
            _provider().publish_post(TOKEN, PublishContent(text="x", extra={"topic_type": "EVENT"}))

        assert google.requests == []


class TestListingPhotos:
    def test_upload_bytes_uses_start_upload_then_data_ref(self, google):
        item = _provider().upload_location_photo(TOKEN, "cover", data=b"\xff\xd8jpeg", content_type="image/jpeg")

        start, upload, create = google.requests
        assert str(start.url) == f"{POSTS_API}/{PARENT}/media:startUpload"
        assert start.method == "POST"
        assert str(upload.url).split("?")[0] == f"{MEDIA_UPLOAD_API}/upload-ref-1"
        assert upload.url.params["upload_type"] == "media"
        assert upload.content == b"\xff\xd8jpeg"
        assert upload.headers["Content-Type"] == "image/jpeg"
        assert upload.headers["Authorization"] == f"Bearer {TOKEN}"
        assert str(create.url) == f"{POSTS_API}/{PARENT}/media"
        assert json.loads(create.content) == {
            "mediaFormat": "PHOTO",
            "locationAssociation": {"category": "COVER"},
            "dataRef": {"resourceName": "upload-ref-1"},
        }
        assert item["name"] == f"{PARENT}/media/m1"

    def test_upload_from_a_public_url_skips_start_upload(self, google):
        _provider().upload_location_photo(TOKEN, "EXTERIOR", source_url="https://cdn.example/shop.jpg")

        assert len(google.requests) == 1
        assert _sent_body(google) == {
            "mediaFormat": "PHOTO",
            "locationAssociation": {"category": "EXTERIOR"},
            "sourceUrl": "https://cdn.example/shop.jpg",
        }

    def test_logo_maps_to_profile_and_unknown_categories_are_refused(self):
        assert normalize_photo_category("logo") == "PROFILE"
        with pytest.raises(ValueError):
            normalize_photo_category("SELFIE")

    def test_upload_needs_exactly_one_source(self, google):
        with pytest.raises(ValueError):
            _provider().upload_location_photo(TOKEN, "COVER")
        assert google.requests == []

    def test_list_follows_pages(self, google):
        google.media_pages = [
            {"mediaItems": [{"name": f"{PARENT}/media/a"}], "nextPageToken": "1"},
            {"mediaItems": [{"name": f"{PARENT}/media/b"}]},
        ]

        items = _provider().list_location_media(TOKEN)

        assert [i["name"] for i in items] == [f"{PARENT}/media/a", f"{PARENT}/media/b"]
        assert google.requests[1].url.params["pageToken"] == "1"

    @pytest.mark.parametrize("name", [f"{PARENT}/media/abc", "abc"])
    def test_delete_by_full_name_or_id(self, google, name):
        _provider().delete_location_media(TOKEN, name)

        assert google.requests[-1].method == "DELETE"
        assert str(google.requests[-1].url) == f"{POSTS_API}/{PARENT}/media/abc"

    @pytest.mark.parametrize("name", ["accounts/9/locations/9/media/abc", "", "../x"])
    def test_delete_refuses_media_of_another_listing(self, google, name):
        with pytest.raises(ValueError):
            _provider().delete_location_media(TOKEN, name)

        assert google.requests == []
