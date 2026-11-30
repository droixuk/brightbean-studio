"""Google Business Profile account insights: Performance API requests and parsing.

Requests go through a real ``httpx.MockTransport``, so the assertions are on the
URL and query string Brightbean actually sends.
"""

from datetime import UTC, date, datetime
from unittest.mock import patch

import httpx
import pytest

from providers.google_business import (
    PERFORMANCE_API,
    GoogleBusinessProvider,
    _location_resource,
    _parse_daily_metrics,
    _parse_search_keywords,
)

TOKEN = "ya29.token"
_REAL_CLIENT = httpx.Client


def _point(day: int, value=None) -> dict:
    point: dict = {"date": {"year": 2026, "month": 11, "day": day}}
    if value is not None:
        point["value"] = value
    return point


def _series(metric: str, points: list[dict]) -> dict:
    return {"dailyMetric": metric, "timeSeries": {"datedValues": points}}


DAILY_RESPONSE = {
    "multiDailyMetricTimeSeries": [
        {
            "dailyMetricTimeSeries": [
                _series("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", [_point(1, "3"), _point(2), _point(3)]),
                _series("BUSINESS_IMPRESSIONS_MOBILE_MAPS", [_point(1, "4"), _point(2, "1"), _point(3)]),
                _series("BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", [_point(1, "10"), _point(2), _point(3)]),
                _series("BUSINESS_IMPRESSIONS_MOBILE_SEARCH", [_point(1, "20"), _point(2), _point(3)]),
                _series("WEBSITE_CLICKS", [_point(1, "5"), _point(2), _point(3)]),
                _series("CALL_CLICKS", [_point(1, "2"), _point(2), _point(3)]),
                _series("BUSINESS_DIRECTION_REQUESTS", [_point(1, "1"), _point(2), _point(3)]),
                _series("BUSINESS_BOOKINGS", [_point(1), _point(2), _point(3)]),
            ]
        }
    ]
}


@pytest.fixture
def google():
    requests: list[httpx.Request] = []
    responses: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = str(request.url).split("?")[0]
        for suffix, body in responses.items():
            if path.endswith(suffix):
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": {"code": 404, "message": path}})

    def client(*args, **kwargs):
        return _REAL_CLIENT(*args, transport=httpx.MockTransport(handler), **kwargs)

    with patch("providers.base.httpx.Client", client):
        yield requests, responses


def _provider(**extra) -> GoogleBusinessProvider:
    return GoogleBusinessProvider({"client_id": "id", "client_secret": "secret", **extra})


class TestDailyMetricsRequest:
    def test_one_call_with_repeated_metrics_and_date_range(self, google):
        requests, responses = google
        responses[":fetchMultiDailyMetricsTimeSeries"] = DAILY_RESPONSE

        _provider().get_location_daily_metrics(TOKEN, "locations/456", date(2026, 9, 1), date(2026, 11, 3))

        assert len(requests) == 1
        request = requests[0]
        assert str(request.url).split("?")[0] == f"{PERFORMANCE_API}/locations/456:fetchMultiDailyMetricsTimeSeries"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        params = request.url.params
        assert params.get_list("dailyMetrics") == [
            "BUSINESS_IMPRESSIONS_DESKTOP_MAPS",
            "BUSINESS_IMPRESSIONS_MOBILE_MAPS",
            "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH",
            "BUSINESS_IMPRESSIONS_MOBILE_SEARCH",
            "WEBSITE_CLICKS",
            "CALL_CLICKS",
            "BUSINESS_DIRECTION_REQUESTS",
            "BUSINESS_BOOKINGS",
        ]
        assert "BUSINESS_CONVERSATIONS" not in params.get_list("dailyMetrics")
        assert (params["dailyRange.start_date.year"], params["dailyRange.start_date.month"]) == ("2026", "9")
        assert params["dailyRange.start_date.day"] == "1"
        assert (params["dailyRange.end_date.year"], params["dailyRange.end_date.month"]) == ("2026", "11")
        assert params["dailyRange.end_date.day"] == "3"

    @pytest.mark.parametrize(
        "given", ["locations/456", "456", "accounts/111/locations/456", "/locations/456/"], ids=str
    )
    def test_location_resource_normalised(self, given):
        assert _location_resource(given) == "locations/456"


class TestDailyMetricsParsing:
    def test_sums_impressions_and_maps_actions(self):
        days = _parse_daily_metrics(DAILY_RESPONSE)

        assert [d.day for d in days] == [date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)]
        first = days[0].metrics
        assert first == {
            "profile_views": 37,
            "search_views": 30,
            "maps_views": 7,
            "website_clicks": 5,
            "calls": 2,
            "directions": 1,
            "bookings": 0,
        }

    def test_missing_values_are_zero_and_flag_unreported_days(self):
        days = _parse_daily_metrics(DAILY_RESPONSE)

        # Day 2 has a single value (mobile maps); everything else absent = 0.
        assert days[1].metrics["profile_views"] == 1
        assert days[1].metrics["website_clicks"] == 0
        assert days[1].reported is True
        # Day 3 has no value anywhere: still listed, all zeros, not reported.
        assert set(days[2].metrics.values()) == {0}
        assert days[2].reported is False

    def test_empty_and_unknown_metrics(self):
        assert _parse_daily_metrics({}) == []
        data = {
            "multiDailyMetricTimeSeries": [
                {"dailyMetricTimeSeries": [_series("BUSINESS_FOOD_ORDERS", [_point(1, "9")])]}
            ]
        }
        assert _parse_daily_metrics(data) == []

    def test_account_metrics_totals_the_range(self, google):
        requests, responses = google
        responses[":fetchMultiDailyMetricsTimeSeries"] = DAILY_RESPONSE
        provider = _provider(location_id="locations/456")

        metrics = provider.get_account_metrics(
            TOKEN, (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 3, 23, 59, tzinfo=UTC))
        )

        assert provider.account_metrics_supports_date_range is True
        assert metrics.impressions == 38
        assert metrics.followers is None
        assert metrics.extra["website_clicks"] == 5
        assert metrics.extra["maps_views"] == 8
        assert requests[0].url.params["dailyRange.end_date.day"] == "3"


class TestSearchKeywords:
    def test_request_and_threshold_parsing(self, google):
        requests, responses = google
        responses["/searchkeywords/impressions/monthly"] = {
            "searchKeywordsCounts": [
                {"searchKeyword": "droix tablet", "insightsValue": {"threshold": "15"}},
                {"searchKeyword": "handheld pc", "insightsValue": {"value": "120"}},
                {"searchKeyword": "droix", "insightsValue": {"value": "450"}},
                {"searchKeyword": "gpd win", "insightsValue": {"threshold": "30"}},
                {"searchKeyword": "", "insightsValue": {"value": "9"}},
            ],
            "nextPageToken": "abc",
        }

        keywords = _provider().get_search_keywords(TOKEN, "locations/456", date(2026, 10, 1), date(2026, 10, 1))

        url = requests[0].url
        assert str(url).split("?")[0] == f"{PERFORMANCE_API}/locations/456/searchkeywords/impressions/monthly"
        assert url.params["monthlyRange.start_month.year"] == "2026"
        assert url.params["monthlyRange.start_month.month"] == "10"
        assert url.params["monthlyRange.end_month.year"] == "2026"
        assert url.params["monthlyRange.end_month.month"] == "10"
        assert url.params["pageSize"] == "100"
        assert [(k.keyword, k.value, k.threshold) for k in keywords] == [
            ("droix", 450, None),
            ("handheld pc", 120, None),
            ("gpd win", None, 30),
            ("droix tablet", None, 15),
        ]

    def test_empty_response(self):
        assert _parse_search_keywords({}) == []
