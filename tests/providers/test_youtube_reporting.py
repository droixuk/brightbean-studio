"""YouTubeProvider: the bulk Reporting API (DROIX) — jobs, report lists, streamed CSV downloads.

All HTTP goes through ``httpx.MockTransport``; nothing talks to YouTube.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, date, datetime
from unittest.mock import patch

import httpx
import pytest

from providers.exceptions import APIError, QuotaExceededError, RateLimitError, TokenExpiredError
from providers.youtube import (
    REACH_BASIC_REPORT,
    REPORTING_BASE,
    YouTubeProvider,
    _quota_scope_for,
    parse_report_date,
    parse_reporting_timestamp,
    report_csv_rows,
    reporting_day,
    reporting_timestamp,
)

DOWNLOAD_URL = f"{REPORTING_BASE}/media/CHANNEL/UC1/jobs/job1/reports/r1?alt=media"
BASIC_CSV = (
    "date,channel_id,video_id,video_thumbnail_impressions,video_thumbnail_impressions_ctr\n"
    "20261128,UC1,vid1,1200,0.0525\n"
    "20261128,UC1,vid2,300,0.01\n"
)

_RealClient = httpx.Client


@pytest.fixture
def http():
    """Route every httpx.Client the provider opens through a recording mock transport."""
    calls: list[httpx.Request] = []
    routes: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        key = (request.method, request.url.copy_with(query=None))
        response = routes.get(key)
        if response is None:
            return httpx.Response(404, json={"error": {"code": 404, "message": "no route"}})
        return response(request) if callable(response) else response

    def client(**kwargs):
        return _RealClient(transport=httpx.MockTransport(handler), **kwargs)

    with patch.object(httpx, "Client", client):
        yield routes, calls


def _route(routes, method, url, response):
    routes[(method, httpx.URL(url).copy_with(query=None))] = response


@pytest.fixture
def provider():
    return YouTubeProvider({"client_id": "cid", "client_secret": "s"})


class TestHelpers:
    def test_quota_scope_is_its_own(self):
        assert _quota_scope_for(f"{REPORTING_BASE}/jobs") == "reporting"
        assert _quota_scope_for(DOWNLOAD_URL) == "reporting"
        assert _quota_scope_for("https://youtubeanalytics.googleapis.com/v2/reports") == "analytics"

    def test_timestamps(self):
        assert parse_reporting_timestamp("2015-10-02T15:01:23.045678Z") == datetime(
            2015, 10, 2, 15, 1, 23, 45678, tzinfo=UTC
        )
        # Nanoseconds are cut to microseconds rather than refused.
        assert parse_reporting_timestamp("2026-12-02T15:56:00.123456789Z") == datetime(
            2026, 12, 2, 15, 56, 0, 123456, tzinfo=UTC
        )
        assert parse_reporting_timestamp("2026-12-02T15:56:00Z") == datetime(2026, 12, 2, 15, 56, tzinfo=UTC)
        assert parse_reporting_timestamp("") is None and parse_reporting_timestamp("nope") is None
        assert reporting_timestamp(datetime(2026, 12, 2, 15, 56, tzinfo=UTC)) == "2026-12-02T15:56:00.000000Z"

    def test_report_day_is_utc_minus_8_all_year(self):
        assert reporting_day(datetime(2026, 11, 28, 8, 0, tzinfo=UTC)) == date(2026, 11, 28)
        assert reporting_day(datetime(2026, 11, 28, 7, 59, tzinfo=UTC)) == date(2026, 11, 27)
        # Summer too: PST, not PDT.
        assert reporting_day(datetime(2026, 7, 1, 7, 30, tzinfo=UTC)) == date(2026, 6, 30)

    def test_csv_dates(self):
        assert parse_report_date("20261128") == date(2026, 11, 28)
        assert parse_report_date("2026-11-28") == date(2026, 11, 28)
        assert parse_report_date("2026-13-01") is None and parse_report_date("") is None

    def test_csv_rows_plain_gzip_and_bom(self):
        plain = list(report_csv_rows([BASIC_CSV.encode()]))
        assert plain[0]["video_id"] == "vid1" and plain[0]["video_thumbnail_impressions_ctr"] == "0.0525"
        assert list(report_csv_rows([gzip.compress(BASIC_CSV.encode())])) == plain
        assert list(report_csv_rows([b"\xef\xbb\xbf" + BASIC_CSV.encode()])) == plain
        # Split anywhere, even inside the gzip magic.
        packed = gzip.compress(BASIC_CSV.encode())
        assert list(report_csv_rows([packed[:1], packed[1:7], packed[7:]])) == plain

    def test_csv_rows_are_read_incrementally(self):
        import random

        rng = random.Random(7)
        count = 150_000
        lines = [BASIC_CSV.splitlines()[0]] + [
            f"20261128,UC1,v{rng.getrandbits(64):016x},{rng.randint(0, 10**6)},{rng.random():.6f}" for _ in range(count)
        ]
        packed = gzip.compress(("\n".join(lines) + "\n").encode())
        assert len(packed) > 2_000_000
        chunks = [packed[i : i + 16 * 1024] for i in range(0, len(packed), 16 * 1024)]
        consumed = []

        def body():
            for chunk in chunks:
                consumed.append(len(chunk))
                yield chunk

        rows = report_csv_rows(body())
        assert next(rows)["video_thumbnail_impressions"].isdigit()
        # One gzip read (128 KB) and a buffer, not the whole 2+ MB file.
        assert sum(consumed) <= 320 * 1024
        assert sum(1 for _ in rows) == count - 1


class TestJobs:
    def test_list_report_types_pages(self, http, provider):
        routes, calls = http
        pages = iter(
            [
                {"reportTypes": [{"id": REACH_BASIC_REPORT, "name": "Reach basic"}], "nextPageToken": "p2"},
                {"reportTypes": [{"id": "channel_reach_combined_a1", "name": "Reach combined"}]},
            ]
        )
        _route(routes, "GET", f"{REPORTING_BASE}/reportTypes", lambda request: httpx.Response(200, json=next(pages)))
        types = provider.list_report_types("tok")
        assert [t["id"] for t in types] == [REACH_BASIC_REPORT, "channel_reach_combined_a1"]
        assert calls[0].headers["Authorization"] == "Bearer tok"
        assert "pageToken" not in calls[0].url.params and calls[1].url.params["pageToken"] == "p2"

    def test_list_jobs_and_include_system_managed(self, http, provider):
        routes, calls = http
        job = {"id": "b65a6822", "reportTypeId": REACH_BASIC_REPORT, "createTime": "2026-12-02T15:56:00Z"}
        _route(routes, "GET", f"{REPORTING_BASE}/jobs", httpx.Response(200, json={"jobs": [job]}))
        assert provider.list_reporting_jobs("tok") == [job]
        assert "includeSystemManaged" not in calls[0].url.params
        provider.list_reporting_jobs("tok", include_system_managed=True)
        assert calls[1].url.params["includeSystemManaged"] == "true"
        _route(routes, "GET", f"{REPORTING_BASE}/jobs", httpx.Response(200, json={}))
        assert provider.list_reporting_jobs("tok") == []

    def test_create_job(self, http, provider):
        routes, calls = http
        made = {"id": "new", "reportTypeId": REACH_BASIC_REPORT, "name": "BrightBean x"}
        _route(routes, "POST", f"{REPORTING_BASE}/jobs", httpx.Response(200, json=made))
        assert provider.create_reporting_job("tok", REACH_BASIC_REPORT, "BrightBean x") == made
        assert json.loads(calls[0].content) == {"reportTypeId": REACH_BASIC_REPORT, "name": "BrightBean x"}

    def test_create_conflict_is_a_409_api_error(self, http, provider):
        routes, _ = http
        body = {"error": {"code": 409, "message": "Job already exists", "status": "ALREADY_EXISTS"}}
        _route(routes, "POST", f"{REPORTING_BASE}/jobs", httpx.Response(409, json=body))
        with pytest.raises(APIError) as caught:
            provider.create_reporting_job("tok", REACH_BASIC_REPORT, "x")
        assert caught.value.status_code == 409


class TestReports:
    def test_list_reports_with_cursor_and_paging(self, http, provider):
        routes, calls = http
        url = f"{REPORTING_BASE}/jobs/job1/reports"
        report = {
            "id": "r1",
            "jobId": "job1",
            "startTime": "2026-11-28T08:00:00Z",
            "endTime": "2026-11-29T08:00:00Z",
            "createTime": "2026-11-30T02:00:00.5Z",
            "downloadUrl": DOWNLOAD_URL,
        }
        pages = iter([{"reports": [report], "nextPageToken": "n"}, {"reports": [{**report, "id": "r2"}]}])
        _route(routes, "GET", url, lambda request: httpx.Response(200, json=next(pages)))
        got = provider.list_reports(
            "tok",
            "job1",
            created_after=datetime(2026, 11, 30, 1, 0, tzinfo=UTC),
            start_time_at_or_after=datetime(2026, 11, 1, 8, 0, tzinfo=UTC),
        )
        assert [r["id"] for r in got] == ["r1", "r2"]
        assert calls[0].url.params["createdAfter"] == "2026-11-30T01:00:00.000000Z"
        assert calls[0].url.params["startTimeAtOrAfter"] == "2026-11-01T08:00:00.000000Z"
        assert calls[1].url.params["pageToken"] == "n" and calls[1].url.params["createdAfter"]

    def test_no_reports_yet_is_an_empty_list(self, http, provider):
        routes, calls = http
        _route(routes, "GET", f"{REPORTING_BASE}/jobs/job1/reports", httpx.Response(200, json={}))
        assert provider.list_reports("tok", "job1") == []
        assert "createdAfter" not in calls[0].url.params

    def test_missing_job_is_404(self, http, provider):
        routes, _ = http
        body = {"error": {"code": 404, "message": "Requested entity was not found.", "status": "NOT_FOUND"}}
        _route(routes, "GET", f"{REPORTING_BASE}/jobs/gone/reports", httpx.Response(404, json=body))
        with pytest.raises(APIError) as caught:
            provider.list_reports("tok", "gone")
        assert caught.value.status_code == 404

    def test_quota_and_throttle_and_auth(self, http, provider):
        routes, _ = http
        url = f"{REPORTING_BASE}/jobs/job1/reports"
        quota = {"error": {"code": 403, "errors": [{"reason": "quotaExceeded", "domain": "youtube.quota"}]}}
        _route(routes, "GET", url, httpx.Response(403, json=quota))
        with pytest.raises(QuotaExceededError) as caught:
            provider.list_reports("tok", "job1")
        assert caught.value.quota_scope == "reporting"
        _route(routes, "GET", url, httpx.Response(429, headers={"Retry-After": "30"}, json={}))
        with pytest.raises(RateLimitError) as throttled:
            provider.list_reports("tok", "job1")
        assert throttled.value.retry_after == 30
        _route(routes, "GET", url, httpx.Response(401, json={"error": {"status": "UNAUTHENTICATED"}}))
        with pytest.raises(TokenExpiredError):
            provider.list_reports("tok", "job1")

    def test_server_error_is_an_api_error(self, http, provider):
        routes, _ = http
        _route(routes, "GET", f"{REPORTING_BASE}/jobs/job1/reports", httpx.Response(503, text="unavailable"))
        with pytest.raises(APIError) as caught:
            provider.list_reports("tok", "job1")
        assert caught.value.status_code == 503


class TestDownload:
    def test_streams_a_gzip_file(self, http, provider):
        routes, calls = http
        _route(routes, "GET", DOWNLOAD_URL, httpx.Response(200, content=gzip.compress(BASIC_CSV.encode())))
        with provider.open_report("tok", DOWNLOAD_URL) as rows:
            got = list(rows)
        assert [r["video_id"] for r in got] == ["vid1", "vid2"]
        assert calls[0].headers["Authorization"] == "Bearer tok"
        assert calls[0].headers["Accept-Encoding"] == "gzip"
        assert calls[0].url.params["alt"] == "media"

    def test_gzip_transfer_encoding_is_undone(self, http, provider):
        routes, _ = http
        _route(
            routes,
            "GET",
            DOWNLOAD_URL,
            httpx.Response(200, content=gzip.compress(BASIC_CSV.encode()), headers={"Content-Encoding": "gzip"}),
        )
        with provider.open_report("tok", DOWNLOAD_URL) as rows:
            assert [r["video_thumbnail_impressions"] for r in rows] == ["1200", "300"]

    def test_plain_csv(self, http, provider):
        routes, _ = http
        _route(routes, "GET", DOWNLOAD_URL, httpx.Response(200, content=BASIC_CSV.encode()))
        with provider.open_report("tok", DOWNLOAD_URL) as rows:
            assert len(list(rows)) == 2

    def test_a_redirect_is_followed_without_the_token(self, http, provider):
        routes, calls = http
        signed = "https://storage.googleapis.com/reports/r1.csv.gz?sig=x"
        _route(routes, "GET", DOWNLOAD_URL, httpx.Response(302, headers={"Location": signed}))
        _route(routes, "GET", signed, httpx.Response(200, content=gzip.compress(BASIC_CSV.encode())))
        with provider.open_report("tok", DOWNLOAD_URL) as rows:
            assert len(list(rows)) == 2
        assert calls[0].headers["Authorization"] == "Bearer tok"
        assert "Authorization" not in calls[1].headers

    def test_token_never_leaves_for_another_host(self, http, provider):
        _, calls = http
        for url in ("https://evil.example.com/v1/media/x", "http://youtubereporting.googleapis.com/v1/media/x", ""):
            with pytest.raises(APIError), provider.open_report("tok", url):
                pass
        assert calls == []

    def test_errors_map_like_every_other_call(self, http, provider):
        routes, _ = http
        quota = {"error": {"code": 403, "errors": [{"reason": "quotaExceeded"}]}}
        _route(routes, "GET", DOWNLOAD_URL, httpx.Response(403, json=quota))
        with pytest.raises(QuotaExceededError) as caught, provider.open_report("tok", DOWNLOAD_URL):
            pass
        assert caught.value.quota_scope == "reporting"
        _route(routes, "GET", DOWNLOAD_URL, httpx.Response(404, json={"error": {"code": 404}}))
        with pytest.raises(APIError) as gone, provider.open_report("tok", DOWNLOAD_URL):
            pass
        assert gone.value.status_code == 404
