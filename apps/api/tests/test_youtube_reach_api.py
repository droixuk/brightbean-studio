"""REST + MCP: impressions and CTR on the per-video analytics, and refresh without a body (DROIX).

No HTTP leaves the test: the providers are mocked.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from django.utils import timezone

from apps.analytics.models import (
    YouTubeReportingJob,
    YouTubeReportingReport,
    YouTubeVideoReachBreakdown,
    YouTubeVideoReachDay,
)
from apps.api.tests import test_youtube_readback_api as readback
from providers.youtube import REACH_BASIC_REPORT, REACH_COMBINED_REPORT

# The read-back API tests' fixtures: an org, a YouTube channel, a published post, a key.
_clean = readback._clean
setup = readback.setup
provider = readback.provider
_mcp = readback._mcp


def _job(account, report_type_id, job_id, *, created=None):
    return YouTubeReportingJob.objects.create(
        social_account=account,
        report_type_id=report_type_id,
        job_id=job_id,
        origin=YouTubeReportingJob.Origin.ADOPTED,
        job_created_at=created or timezone.now() - timedelta(hours=3),
    )


def _applied(job, day: date, report_id: str):
    start = datetime(day.year, day.month, day.day, 8, tzinfo=UTC)
    return YouTubeReportingReport.objects.create(
        job=job,
        report_id=report_id,
        start_time=start,
        end_time=start + timedelta(days=1),
        create_time=start + timedelta(days=2),
        report_date=day,
        download_url=f"https://youtubereporting.googleapis.com/v1/media/x/{report_id}",
        status=YouTubeReportingReport.Status.APPLIED,
    )


@pytest.fixture
def reach_data(setup):
    account, pp = setup["youtube"], setup["pp"]
    basic = _job(account, REACH_BASIC_REPORT, "b65a6822")
    combined = _job(account, REACH_COMBINED_REPORT, "a15f65bd")
    now = timezone.now()
    for day, impressions, ctr in ((date(2026, 11, 27), 800, 0.05), (date(2026, 11, 28), 1200, 0.04)):
        report = _applied(basic, day, f"b{day.day}")
        YouTubeVideoReachDay.objects.create(
            social_account=account,
            platform_post=pp,
            video_id="vid1",
            date=day,
            impressions=impressions,
            impressions_ctr=ctr,
            report=report,
            fetched_at=now,
        )
    report = _applied(combined, date(2026, 11, 28), "c28")
    for dimension, key, impressions, ctr in (("traffic_source", "7", 900, 0.03), ("device", "104", 1200, 0.04)):
        YouTubeVideoReachBreakdown.objects.create(
            social_account=account,
            platform_post=pp,
            video_id="vid1",
            date=date(2026, 11, 28),
            dimension=dimension,
            key=key,
            impressions=impressions,
            impressions_ctr=ctr,
            report=report,
            fetched_at=now,
        )
    return setup


@pytest.mark.django_db
class TestAnalyticsReach:
    def test_reach_in_the_analytics_endpoint(self, reach_data, provider):
        c = reach_data["client"]()
        body = c.get(f"/api/v1/posts/{reach_data['post'].id}/youtube/analytics").json()
        reach = body["reach"]
        assert reach["state"] == "ready"
        assert reach["impressions"] == 2000
        assert reach["impressions_ctr"] == pytest.approx((800 * 0.05 + 1200 * 0.04) / 2000)
        assert reach["first_date"] == "2026-11-27" and reach["last_date"] == "2026-11-28"
        assert reach["data_through"] == "2026-11-28"
        assert reach["daily"] == [
            {"date": "2026-11-27", "impressions": 800, "impressions_ctr": 0.05},
            {"date": "2026-11-28", "impressions": 1200, "impressions_ctr": 0.04},
        ]
        assert reach["traffic_sources"] == [
            {"key": "7", "label": "Suggested videos", "impressions": 900, "impressions_ctr": 0.03, "share": 100.0}
        ]
        assert reach["devices"][0]["label"] == "Phone"
        assert "a day or two later" in reach["latency_note"]
        # The Analytics API part is unchanged (not read yet here).
        assert body["data"] == {} and body["captured_at"] is None

    def test_waiting_for_the_first_report(self, setup, provider):
        _job(setup["youtube"], REACH_BASIC_REPORT, "b65a6822")
        c = setup["client"]()
        reach = c.get(f"/api/v1/posts/{setup['post'].id}/youtube/analytics").json()["reach"]
        assert reach["state"] == "waiting" and reach["impressions"] is None
        assert reach["message"].startswith("Waiting for YouTube's first report")
        assert reach["waiting_since"] and reach["expected_by"] and reach["daily"] == []

    def test_not_set_up(self, setup, provider):
        c = setup["client"]()
        reach = c.get(f"/api/v1/posts/{setup['post'].id}/youtube/analytics").json()["reach"]
        assert reach["state"] == "not_set_up"

    def test_mcp_tool_has_reach(self, reach_data, provider):
        c = reach_data["client"]()
        result, error = _mcp(c, "get_youtube_video_analytics", {"post_id": str(reach_data["post"].id)})
        assert error is None
        assert result["reach"]["impressions"] == 2000 and result["reach"]["state"] == "ready"
        assert result["reach"]["daily"][1]["impressions_ctr"] == 0.04

    def test_mcp_tool_description_mentions_impressions(self, setup, provider):
        from apps.mcp.tools import get_tool

        description = get_tool("get_youtube_video_analytics").description
        assert "impressions click-through rate" in description and "not in this API" not in description

    def test_openapi_documents_reach(self, setup, provider):
        schema = setup["client"]().get("/api/v1/openapi.json").json()
        assert "YouTubeReachOut" in schema["components"]["schemas"]
        assert "impressions_ctr" in schema["components"]["schemas"]["YouTubeReachOut"]["properties"]


@pytest.mark.django_db
class TestRefreshWithoutBody:
    def test_empty_json_body(self, setup, provider):
        c = setup["client"]()
        r = c.post(f"/api/v1/posts/{setup['post'].id}/youtube/refresh", data="", content_type="application/json")
        assert r.status_code == 200, r.content
        assert r.json()["video_id"] == "vid1"
        assert provider.list_captions.called  # the default: captions=true
        assert not provider.get_video_analytics.called  # the default: analytics=false

    def test_no_body_and_no_content_type(self, setup, provider):
        c = setup["client"]()
        r = c.generic("POST", f"/api/v1/posts/{setup['post'].id}/youtube/refresh")
        assert r.status_code == 200, r.content

    def test_a_body_still_works(self, setup, provider):
        c = setup["client"]()
        r = c.post(
            f"/api/v1/posts/{setup['post'].id}/youtube/refresh",
            data='{"captions": false, "analytics": true}',
            content_type="application/json",
        )
        assert r.status_code == 200
        assert not provider.list_captions.called and provider.get_video_analytics.called
