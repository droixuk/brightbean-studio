"""Request building and error mapping of the Business Information API client.

Requests go through a real ``httpx.MockTransport`` so the assertions are on
what would actually be sent to Google.
"""

import json
from unittest.mock import patch

import httpx
import pytest

from providers.exceptions import APIError
from providers.google_business import GoogleBusinessProvider
from providers.google_business_profile import (
    BUSINESS_INFO_API,
    LOCATION_READ_MASK,
    BusinessProfileClient,
    BusinessProfileError,
    describe_google_error,
    normalize_mask,
)

_REAL_CLIENT = httpx.Client
LOCATION = "locations/123"


class Recorder:
    def __init__(self, responder):
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        return self.responder(request)


@pytest.fixture
def google():
    patchers = []

    def install(responder):
        recorder = Recorder(responder)

        def client(*args, **kwargs):
            return _REAL_CLIENT(*args, transport=httpx.MockTransport(recorder), **kwargs)

        p = patch("providers.base.httpx.Client", client)
        p.start()
        patchers.append(p)
        return recorder

    yield install
    for p in patchers:
        p.stop()


def _client():
    return BusinessProfileClient(GoogleBusinessProvider({"client_id": "id", "client_secret": "s"}), "tok", LOCATION)


def test_rejects_a_non_location_name():
    with pytest.raises(ValueError):
        BusinessProfileClient(GoogleBusinessProvider({}), "tok", "accounts/1")


def test_get_location_sends_read_mask_and_bearer(google):
    rec = google(lambda r: httpx.Response(200, json={"name": LOCATION, "title": "DROIX"}))

    assert _client().get_location()["title"] == "DROIX"

    req = rec.requests[0]
    assert req.method == "GET"
    assert str(req.url).split("?")[0] == f"{BUSINESS_INFO_API}/{LOCATION}"
    assert req.url.params["readMask"] == LOCATION_READ_MASK
    assert req.headers["Authorization"] == "Bearer tok"


def test_patch_location_builds_mask_and_body_and_validate_only(google):
    rec = google(lambda r: httpx.Response(200, json={"name": LOCATION}))
    fields = {"regularHours": {"periods": []}, "websiteUri": "https://droix.ai", "title": "ignored"}

    _client().patch_location(fields, ["regularHours", "websiteUri"], validate_only=True)

    req = rec.requests[0]
    assert req.method == "PATCH"
    assert req.url.params["updateMask"] == "regularHours,websiteUri"
    assert req.url.params["validateOnly"] == "true"
    assert json.loads(req.content) == {"regularHours": {"periods": []}, "websiteUri": "https://droix.ai"}


def test_patch_location_omits_cleared_fields_but_keeps_them_in_mask(google):
    rec = google(lambda r: httpx.Response(200, json={}))

    _client().patch_location({"websiteUri": None, "profile": {"description": "Hi"}}, ["websiteUri", "profile"])

    req = rec.requests[0]
    assert req.url.params["updateMask"] == "websiteUri,profile"
    assert req.url.params["validateOnly"] == "false"
    assert json.loads(req.content) == {"profile": {"description": "Hi"}}


def test_patch_location_refuses_read_only_fields_and_empty_masks(google):
    rec = google(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ValueError):
        _client().patch_location({"metadata": {}}, ["metadata"])
    with pytest.raises(ValueError):
        _client().patch_location({}, [])
    assert rec.requests == []


def test_get_google_updated_normalises_masks(google):
    rec = google(
        lambda r: httpx.Response(
            200,
            json={
                "location": {"title": "Google's"},
                "diffMask": "profile.description,phone_numbers.primary_phone",
                "pendingMask": "regularHours",
            },
        )
    )

    result = _client().get_google_updated()

    assert str(rec.requests[0].url).split("?")[0] == f"{BUSINESS_INFO_API}/{LOCATION}:getGoogleUpdated"
    assert result == {
        "location": {"title": "Google's"},
        "diff_mask": ["phoneNumbers", "profile"],
        "pending_mask": ["regularHours"],
    }


def test_normalize_mask_handles_empty_and_lists():
    assert normalize_mask(None) == []
    assert normalize_mask("") == []
    assert normalize_mask(["special_hours.special_hour_periods", "title"]) == ["specialHours", "title"]


def test_update_attributes_sends_mask_and_only_masked_attributes(google):
    rec = google(lambda r: httpx.Response(200, json={"attributes": []}))
    attrs = [
        {"name": "attributes/has_wifi", "valueType": "BOOL", "values": [True]},
        {"name": "attributes/other", "valueType": "BOOL", "values": [False]},
    ]

    _client().update_attributes(attrs, ["attributes/has_wifi", "attributes/url_menu"])

    req = rec.requests[0]
    assert req.method == "PATCH"
    assert str(req.url).split("?")[0] == f"{BUSINESS_INFO_API}/{LOCATION}/attributes"
    assert req.url.params["attributeMask"] == "attributes/has_wifi,attributes/url_menu"
    body = json.loads(req.content)
    assert body["name"] == f"{LOCATION}/attributes"
    # url_menu is in the mask without a value: Google deletes it.
    assert body["attributes"] == [attrs[0]]


def test_list_available_attributes_follows_pages(google):
    def respond(request):
        if request.url.params.get("pageToken") == "p2":
            return httpx.Response(200, json={"attributeMetadata": [{"parent": "attributes/b"}]})
        return httpx.Response(200, json={"attributeMetadata": [{"parent": "attributes/a"}], "nextPageToken": "p2"})

    rec = google(respond)

    result = _client().list_available_attributes()

    assert [m["parent"] for m in result] == ["attributes/a", "attributes/b"]
    first = rec.requests[0]
    assert first.url.params["parent"] == LOCATION
    # Google rejects these alongside parent (seen live).
    assert "regionCode" not in first.url.params
    assert "languageCode" not in first.url.params
    assert rec.requests[1].url.params["pageToken"] == "p2"


def test_search_categories_filters_by_display_name(google):
    rec = google(lambda r: httpx.Response(200, json={"categories": [{"name": "categories/gcid:cafe"}]}))

    assert _client().search_categories(" cafe ") == [{"name": "categories/gcid:cafe"}]

    params = rec.requests[0].url.params
    assert params["filter"] == "displayName=cafe"
    assert params["view"] == "BASIC"
    assert params["regionCode"] == "GB"


def test_search_categories_skips_blank_queries(google):
    rec = google(lambda r: httpx.Response(200, json={}))
    assert _client().search_categories("  ") == []
    assert rec.requests == []


def test_more_hours_types_batch_gets_full_view_and_dedupes(google):
    rec = google(
        lambda r: httpx.Response(
            200,
            json={
                "categories": [
                    {"moreHoursTypes": [{"hoursTypeId": "DELIVERY", "localizedDisplayName": "Delivery"}]},
                    {
                        "moreHoursTypes": [
                            {"hoursTypeId": "DELIVERY", "displayName": "Delivery"},
                            {"hoursTypeId": "BRUNCH", "displayName": "Brunch"},
                        ]
                    },
                ]
            },
        )
    )

    types = _client().more_hours_types(["categories/gcid:a", "categories/gcid:b", "categories/gcid:a"])

    assert types == [
        {"hoursTypeId": "BRUNCH", "displayName": "Brunch"},
        {"hoursTypeId": "DELIVERY", "displayName": "Delivery"},
    ]
    req = rec.requests[0]
    assert str(req.url).split("?")[0] == f"{BUSINESS_INFO_API}/categories:batchGet"
    assert req.url.params.get_list("names") == ["categories/gcid:a", "categories/gcid:b"]
    assert req.url.params["view"] == "FULL"


def test_field_violations_become_a_readable_message(google):
    google(
        lambda r: httpx.Response(
            400,
            json={
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": "Request contains an invalid argument.",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.BadRequest",
                            "fieldViolations": [{"field": "profile.description", "description": "Too long"}],
                        }
                    ],
                }
            },
        )
    )

    with pytest.raises(BusinessProfileError) as caught:
        _client().patch_location({"profile": {"description": "x"}}, ["profile"])

    err = caught.value
    assert isinstance(err, APIError)
    assert err.status_code == 400
    assert "profile.description: Too long" in str(err)
    assert err.field_violations == [{"field": "profile.description", "description": "Too long"}]


@pytest.mark.parametrize(
    ("status", "body", "expected", "auth", "limited"),
    [
        (401, {"error": {"status": "UNAUTHENTICATED"}}, "Reconnect", True, False),
        (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}, "10 edits per minute", False, True),
        (403, {"error": {"status": "PERMISSION_DENIED"}}, "cannot manage this location", False, False),
        (404, {"error": {"status": "NOT_FOUND"}}, "could not find this location", False, False),
        (503, {}, "having trouble", False, False),
    ],
)
def test_error_mapping(google, status, body, expected, auth, limited):
    google(lambda r: httpx.Response(status, json=body))

    with pytest.raises(BusinessProfileError) as caught:
        _client().get_location()

    assert expected in str(caught.value)
    assert caught.value.is_auth is auth
    assert caught.value.is_rate_limited is limited


def test_describe_google_error_quota_on_403():
    err = describe_google_error(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})
    assert err.is_rate_limited
