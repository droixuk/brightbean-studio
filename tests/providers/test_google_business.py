"""Tests for the Google Business Profile provider's location lookup and posting.

Requests go through a real ``httpx.MockTransport``, so what is asserted is the
request Brightbean actually sends to Google: the URL, the query string and the
body.
"""

import json
from unittest.mock import patch

import httpx
import pytest

from providers.exceptions import PublishError
from providers.google_business import (
    ACCOUNTS_API,
    BUSINESS_INFO_API,
    LOCATION_READ_MASK,
    POSTS_API,
    GoogleBusinessProvider,
)
from providers.types import PublishContent

TOKEN = "ya29.token"
_REAL_CLIENT = httpx.Client

PERSONAL = "accounts/111"
GROUP = "accounts/222"
LOCATION = {
    "name": "locations/456",
    "title": "DROIX",
    "storefrontAddress": {"addressLines": ["1 High Street", "London"]},
    "phoneNumbers": {"primaryPhone": "+44 20 0000 0000"},
}


class FakeGoogle:
    """Answers the Account Management, Business Information and v4 posts APIs."""

    def __init__(self, locations_by_account: dict[str, list[dict]], page_size: int | None = None):
        self.locations_by_account = locations_by_account
        # When set, accounts and locations are served this many per page with
        # a nextPageToken, the way Google pages any list larger than pageSize.
        self.page_size = page_size
        self.requests: list[httpx.Request] = []

    def _page(self, request: httpx.Request, key: str, items: list) -> httpx.Response:
        if not self.page_size:
            return httpx.Response(200, json={key: items} if items else {})
        start = int(request.url.params.get("pageToken") or 0)
        body: dict = {key: items[start : start + self.page_size]} if items else {}
        if start + self.page_size < len(items):
            body["nextPageToken"] = str(start + self.page_size)
        return httpx.Response(200, json=body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == f"{ACCOUNTS_API}/accounts":
            return self._page(request, "accounts", [{"name": a} for a in self.locations_by_account])
        for account, locations in self.locations_by_account.items():
            if url == f"{BUSINESS_INFO_API}/{account}/locations":
                # The real API refuses a list without a readMask.
                if not request.url.params.get("readMask"):
                    return httpx.Response(
                        400,
                        json={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "read_mask"}},
                    )
                return self._page(request, "locations", locations)
        for locations in self.locations_by_account.values():
            for location in locations:
                if url == f"{BUSINESS_INFO_API}/{location['name']}":
                    return httpx.Response(200, json=location)
        if url.startswith(f"{POSTS_API}/") and url.endswith("/localPosts"):
            parent = url[len(POSTS_API) + 1 : -len("/localPosts")]
            return httpx.Response(200, json={"name": f"{parent}/localPosts/789", "searchUrl": "https://g.co/x"})
        return httpx.Response(404, json={"error": {"code": 404, "message": url}})

    def urls(self) -> list[str]:
        return [str(r.url).split("?")[0] for r in self.requests]


@pytest.fixture
def google_with():
    def install(locations_by_account: dict[str, list[dict]], page_size: int | None = None) -> FakeGoogle:
        fake = FakeGoogle(locations_by_account, page_size)

        def client(*args, **kwargs):
            return _REAL_CLIENT(*args, transport=httpx.MockTransport(fake), **kwargs)

        patcher = patch("providers.base.httpx.Client", client)
        patcher.start()
        installed.append(patcher)
        return fake

    installed: list = []
    yield install
    for p in installed:
        p.stop()


def _provider(**credentials) -> GoogleBusinessProvider:
    return GoogleBusinessProvider({"client_id": "id", "client_secret": "secret", **credentials})


class TestGetProfile:
    def test_lists_locations_with_a_read_mask(self, google_with):
        google = google_with({PERSONAL: [LOCATION]})

        profile = _provider().get_profile(TOKEN)

        assert profile.platform_id == "locations/456"
        assert profile.name == "DROIX"
        assert profile.extra["address"] == "1 High Street, London"
        assert profile.extra["phone"] == "+44 20 0000 0000"
        listing = next(r for r in google.requests if r.url.path.endswith("/locations"))
        assert listing.url.params["readMask"] == LOCATION_READ_MASK

    def test_finds_the_location_under_a_business_account_listed_second(self, google_with):
        # Google lists the personal account first; the business sits in a group.
        google_with({PERSONAL: [], GROUP: [LOCATION]})

        profile = _provider().get_profile(TOKEN)

        assert profile.platform_id == "locations/456"
        assert profile.extra["account_id"] == GROUP

    def test_no_location_anywhere_falls_back_to_the_account(self, google_with):
        google_with({PERSONAL: []})

        profile = _provider().get_profile(TOKEN)

        assert profile.platform_id == PERSONAL

    def test_no_account_is_an_error(self, google_with):
        google_with({})

        with pytest.raises(PublishError, match="No Google Business accounts"):
            _provider().get_profile(TOKEN)


class TestPublish:
    def test_posts_under_the_account_that_owns_the_connected_location(self, google_with):
        other = {"name": "locations/999", "title": "Other"}
        google = google_with({PERSONAL: [other], GROUP: [LOCATION]})

        result = _provider(location_id="locations/456").publish_post(TOKEN, PublishContent(text="Hello"))

        assert google.urls()[-1] == f"{POSTS_API}/{GROUP}/locations/456/localPosts"
        assert json.loads(google.requests[-1].content)["summary"] == "Hello"
        assert result.platform_post_id == f"{GROUP}/locations/456/localPosts/789"

    def test_without_a_connected_location_uses_the_first_found(self, google_with):
        google = google_with({PERSONAL: [], GROUP: [LOCATION]})

        _provider().publish_post(TOKEN, PublishContent(text="Hello"))

        assert google.urls()[-1] == f"{POSTS_API}/{GROUP}/locations/456/localPosts"

    def test_configured_account_and_location_skip_the_lookup(self, google_with):
        google = google_with({})

        _provider(account_id=GROUP, location_id="locations/456").publish_post(TOKEN, PublishContent(text="Hi"))

        assert google.urls() == [f"{POSTS_API}/{GROUP}/locations/456/localPosts"]

    def test_a_full_v4_location_name_is_used_as_is(self, google_with):
        google = google_with({})

        _provider(location_id=f"{GROUP}/locations/456").publish_post(TOKEN, PublishContent(text="Hi"))

        assert google.urls() == [f"{POSTS_API}/{GROUP}/locations/456/localPosts"]

    def test_a_connected_location_that_is_gone_fails_permanently(self, google_with):
        google = google_with({PERSONAL: [LOCATION]})

        with pytest.raises(PublishError, match="No locations found") as excinfo:
            _provider(location_id="locations/000").publish_post(TOKEN, PublishContent(text="Hi"))

        assert excinfo.value.retryable is False
        assert not any(u.endswith("/localPosts") for u in google.urls())

    def test_finding_the_location_reads_past_the_first_page(self, google_with):
        google_with({PERSONAL: [_location(n) for n in range(1, 5)] + [LOCATION]}, page_size=2)

        result = _provider(location_id="locations/456").publish_post(TOKEN, PublishContent(text="Hi"))

        assert result.platform_post_id == f"{PERSONAL}/locations/456/localPosts/789"


def _location(n: int, **fields) -> dict:
    return {"name": f"locations/{n}", "title": f"Shop {n}", **fields}


class TestListLocations:
    def test_follows_next_page_tokens_across_every_account(self, google_with):
        google = google_with(
            {PERSONAL: [_location(n) for n in range(1, 6)], GROUP: [_location(n) for n in range(6, 9)]},
            page_size=2,
        )

        locations = _provider().list_locations(TOKEN)

        assert [loc.name for loc in locations] == [f"locations/{n}" for n in range(1, 9)]
        assert {loc.account_name for loc in locations[:5]} == {PERSONAL}
        assert {loc.account_name for loc in locations[5:]} == {GROUP}
        listings = [r for r in google.requests if r.url.path.endswith("/locations")]
        # 5 locations at 2 per page is 3 pages; 3 locations is 2 pages.
        assert len(listings) == 5
        assert [r.url.params.get("pageToken") for r in listings[:3]] == [None, "2", "4"]
        assert all(r.url.params["readMask"] == LOCATION_READ_MASK for r in listings)

    def test_pages_through_the_account_list(self, google_with):
        accounts = {f"accounts/{n}": [_location(n)] for n in range(1, 4)}
        google_with(accounts, page_size=1)

        locations = _provider().list_locations(TOKEN)

        assert [loc.account_name for loc in locations] == list(accounts)

    def test_maps_every_listing_field(self, google_with):
        google_with(
            {
                PERSONAL: [
                    {
                        "name": "locations/1",
                        "title": "DROIX",
                        "storefrontAddress": {
                            "addressLines": ["Unit 1", "2 Long Lane"],
                            "locality": "London",
                            "postalCode": "E1 1AA",
                        },
                        "websiteUri": "https://droix.example/",
                        "phoneNumbers": {"primaryPhone": "020 0000 0000"},
                        "metadata": {"hasVoiceOfMerchant": True},
                        "openInfo": {"status": "OPEN"},
                    },
                    {"name": "locations/2", "title": "Entertainment Gadgets Ltd"},
                ]
            }
        )

        droix, gadgets = _provider().list_locations(TOKEN)

        assert droix.name == "locations/1"
        assert droix.account_name == PERSONAL
        assert droix.title == "DROIX"
        assert droix.address == "Unit 1, 2 Long Lane, London, E1 1AA"
        assert droix.website == "https://droix.example/"
        assert droix.phone == "020 0000 0000"
        assert droix.verified is True
        assert droix.open_status == "OPEN"
        assert gadgets.verified is None
        assert gadgets.metadata() == {
            "title": "Entertainment Gadgets Ltd",
            "address": "",
            "website": "",
            "phone": "",
            "verified": None,
            "open_status": "",
        }

    def test_a_location_seen_under_two_accounts_is_listed_once(self, google_with):
        google_with({PERSONAL: [LOCATION], GROUP: [LOCATION, _location(9)]})

        locations = _provider().list_locations(TOKEN)

        assert [(loc.name, loc.account_name) for loc in locations] == [
            ("locations/456", PERSONAL),
            ("locations/9", GROUP),
        ]

    def test_a_configured_account_is_the_only_one_searched(self, google_with):
        google = google_with({PERSONAL: [_location(1)], GROUP: [LOCATION]})

        locations = _provider(account_id=GROUP).list_locations(TOKEN)

        assert [loc.name for loc in locations] == ["locations/456"]
        assert f"{ACCOUNTS_API}/accounts" not in google.urls()

    def test_no_account_is_an_error(self, google_with):
        google_with({})

        with pytest.raises(PublishError, match="No Google Business accounts"):
            _provider().list_locations(TOKEN)


class TestGetProfileForAConnectedLocation:
    def test_reads_the_connected_location_not_the_first_one(self, google_with):
        # The health check passes the connected location: a sibling listed
        # first must never overwrite this account's name.
        google = google_with({PERSONAL: [_location(1), LOCATION]})

        profile = _provider(location_id="locations/456", account_id=PERSONAL).get_profile(TOKEN)

        assert profile.platform_id == "locations/456"
        assert profile.name == "DROIX"
        assert profile.extra["account_id"] == PERSONAL
        assert profile.extra["location"]["address"] == "1 High Street, London"
        assert google.urls() == [f"{BUSINESS_INFO_API}/locations/456"]
        assert google.requests[0].url.params["readMask"] == LOCATION_READ_MASK
