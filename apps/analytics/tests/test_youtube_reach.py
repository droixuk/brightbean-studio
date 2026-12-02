"""Impressions and CTR from the YouTube Reporting API (DROIX): jobs, ingestion, replacement, state, UI, retention.

The provider is a fake that serves gzip CSV fixtures through the real
``report_csv_rows`` parser; nothing talks to YouTube.
"""

from __future__ import annotations

import gzip
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics import youtube_reach as reach
from apps.analytics.models import (
    ProviderQuotaBlock,
    YouTubeReportingJob,
    YouTubeReportingReport,
    YouTubeVideoReachBreakdown,
    YouTubeVideoReachDay,
)
from apps.common import quota
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace
from providers.exceptions import APIError, QuotaExceededError, RateLimitError
from providers.youtube import (
    REACH_BASIC_REPORT,
    REACH_COMBINED_REPORT,
    REPORTING_BASE,
    parse_reporting_timestamp,
    report_csv_rows,
)

# The jobs the owner created for the DROIX channel before this shipped.
BASIC_JOB_ID = "b65a6822-c2b1-4a3b-a5ec-614897b5f676"
COMBINED_JOB_ID = "a15f65bd-8253-4ab4-ab75-c77105314058"
JOBS_CREATED = "2026-12-02T15:56:00.123456Z"
EXISTING_JOBS = [
    {
        "id": BASIC_JOB_ID,
        "reportTypeId": REACH_BASIC_REPORT,
        "name": f"BrightBean DROIX {REACH_BASIC_REPORT}",
        "createTime": JOBS_CREATED,
    },
    {
        "id": COMBINED_JOB_ID,
        "reportTypeId": REACH_COMBINED_REPORT,
        "name": f"BrightBean DROIX {REACH_COMBINED_REPORT}",
        "createTime": JOBS_CREATED,
    },
]

BASIC_HEADER = "date,channel_id,video_id,video_thumbnail_impressions,video_thumbnail_impressions_ctr"
COMBINED_HEADER = (
    "date,channel_id,video_id,traffic_source_type,traffic_source_detail,operating_system,device_type,"
    "video_thumbnail_impressions,video_thumbnail_impressions_ctr"
)


def _gz(header: str, rows: list[str]) -> bytes:
    return gzip.compress(("\n".join([header, *rows]) + "\n").encode())


def _report(job_id: str, report_id: str, day: date, created: str) -> dict:
    start = datetime(day.year, day.month, day.day, 8, 0, tzinfo=UTC)  # midnight UTC-8
    return {
        "id": report_id,
        "jobId": job_id,
        "startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endTime": (start + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "createTime": created,
        "downloadUrl": f"{REPORTING_BASE}/media/CHANNEL/UC123/jobs/{job_id}/reports/{report_id}?alt=media",
    }


class FakeReporting:
    """The Reporting half of YouTubeProvider, in memory."""

    credentials = {"client_id": "cid"}

    def __init__(self, jobs=None):
        self.jobs = [dict(job) for job in (jobs or [])]
        self.reports: dict[str, list[dict]] = {}
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.create_conflict = False
        self.errors: dict[str, Exception] = {}
        self.on_download = None

    def add(self, report: dict, body: bytes) -> dict:
        self.reports.setdefault(report["jobId"], []).append(report)
        self.files[report["downloadUrl"]] = body
        return report

    def list_reporting_jobs(self, access_token, *, include_system_managed=False):
        self.calls.append(("jobs.list",))
        if "jobs.list" in self.errors:
            raise self.errors["jobs.list"]
        return [dict(job) for job in self.jobs]

    def create_reporting_job(self, access_token, report_type_id, name):
        self.calls.append(("jobs.create", report_type_id, name))
        if "jobs.create" in self.errors:
            raise self.errors["jobs.create"]
        job = {
            "id": f"new-{report_type_id}",
            "reportTypeId": report_type_id,
            "name": name,
            "createTime": "2026-12-03T09:00:00Z",
        }
        self.jobs.append(job)
        if self.create_conflict:
            raise APIError("YouTube API error 409: already exists", status_code=409, platform="YouTube")
        return job

    def list_reports(self, access_token, job_id, *, created_after=None, start_time_at_or_after=None):
        self.calls.append(("reports.list", job_id, created_after))
        if f"reports.list:{job_id}" in self.errors:
            raise self.errors[f"reports.list:{job_id}"]
        items = self.reports.get(job_id, [])
        if created_after is not None:
            items = [r for r in items if parse_reporting_timestamp(r["createTime"]) > created_after]
        return [dict(item) for item in items]

    @contextmanager
    def open_report(self, access_token, download_url, **kwargs):
        self.calls.append(("download", download_url))
        if download_url in self.errors:
            raise self.errors[download_url]
        if self.on_download:
            self.on_download(download_url)
        yield report_csv_rows(iter([self.files[download_url]]))

    def downloads(self) -> list[str]:
        return [call[1].rsplit("/", 1)[-1].split("?")[0] for call in self.calls if call[0] == "download"]


class _Base(TestCase):
    def setUp(self):
        AnalyticsPlatformConfig.objects.update_or_create(platform="youtube", defaults={"is_enabled": True})
        self.user = User.objects.create_user(email="reach@example.com", password="pw", tos_accepted_at=timezone.now())
        self.org = Organization.objects.create(name="Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.account = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="youtube",
            account_platform_id="UC123",
            account_name="DROIX",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.pp = self._pp("vid1")
        self.pp2 = self._pp("vid2")

    def _pp(self, video_id):
        post = Post.objects.create(workspace=self.workspace, author=self.user, title=video_id, caption="R")
        return PlatformPost.objects.create(
            post=post,
            social_account=self.account,
            status=PlatformPost.Status.PUBLISHED,
            platform_post_id=video_id,
            published_at=timezone.now() - timedelta(days=10),
        )

    def _run(self, fake, fn=None, **kwargs):
        with patch("apps.analytics.tasks._analytics_provider_and_token", return_value=(fake, "tok")):
            return (fn or reach.sweep)(**kwargs)

    def _adopted(self, fake=None):
        fake = fake or FakeReporting(EXISTING_JOBS)
        self._run(fake, reach.ensure_all)
        return fake


# ---------------------------------------------------------------------------
# Jobs: adopt what's there, create only what's missing, never duplicate
# ---------------------------------------------------------------------------


class EnsureJobsTests(_Base):
    def test_adopts_the_jobs_the_channel_already_has(self):
        fake = FakeReporting(EXISTING_JOBS)
        assert self._run(fake, reach.ensure_all) == 2
        assert [call for call in fake.calls if call[0] == "jobs.create"] == []
        jobs = {job.report_type_id: job for job in YouTubeReportingJob.objects.filter(social_account=self.account)}
        assert jobs[REACH_BASIC_REPORT].job_id == BASIC_JOB_ID
        assert jobs[REACH_COMBINED_REPORT].job_id == COMBINED_JOB_ID
        for job in jobs.values():
            assert job.origin == YouTubeReportingJob.Origin.ADOPTED
            assert job.job_created_at == datetime(2026, 12, 2, 15, 56, 0, 123456, tzinfo=UTC)
            assert job.job_name.startswith("BrightBean DROIX")

    def test_idempotent_no_api_call_once_jobs_are_recorded(self):
        fake = self._adopted()
        fake.calls.clear()
        assert self._run(fake, reach.ensure_all) == 0
        assert fake.calls == []
        assert YouTubeReportingJob.objects.count() == 2

    def test_creates_only_what_is_missing(self):
        fake = FakeReporting(EXISTING_JOBS[:1])
        self._run(fake, reach.ensure_all)
        creates = [call for call in fake.calls if call[0] == "jobs.create"]
        assert creates == [("jobs.create", REACH_COMBINED_REPORT, f"BrightBean {REACH_COMBINED_REPORT}")]
        jobs = {job.report_type_id: job for job in YouTubeReportingJob.objects.all()}
        assert jobs[REACH_BASIC_REPORT].origin == "adopted" and jobs[REACH_BASIC_REPORT].job_id == BASIC_JOB_ID
        assert jobs[REACH_COMBINED_REPORT].origin == "created"
        assert jobs[REACH_COMBINED_REPORT].job_id == f"new-{REACH_COMBINED_REPORT}"

    def test_creates_both_on_a_channel_without_jobs(self):
        fake = FakeReporting()
        self._run(fake, reach.ensure_all)
        assert sorted(call[1] for call in fake.calls if call[0] == "jobs.create") == sorted(
            [REACH_BASIC_REPORT, REACH_COMBINED_REPORT]
        )
        assert set(YouTubeReportingJob.objects.values_list("origin", flat=True)) == {"created"}

    def test_a_409_on_create_adopts_instead(self):
        fake = FakeReporting(EXISTING_JOBS[:1])
        fake.create_conflict = True
        self._run(fake, reach.ensure_all)
        job = YouTubeReportingJob.objects.get(report_type_id=REACH_COMBINED_REPORT)
        assert job.origin == "adopted" and job.job_id == f"new-{REACH_COMBINED_REPORT}"
        assert [call[0] for call in fake.calls].count("jobs.create") == 1

    def test_ignores_system_managed_and_expired_and_picks_the_oldest(self):
        past = (timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake = FakeReporting(
            [
                {"id": "sys", "reportTypeId": REACH_BASIC_REPORT, "systemManaged": True, "createTime": JOBS_CREATED},
                {
                    "id": "old-expired",
                    "reportTypeId": REACH_BASIC_REPORT,
                    "createTime": "2025-01-01T00:00:00Z",
                    "expireTime": past,
                },
                {"id": "newer", "reportTypeId": REACH_BASIC_REPORT, "createTime": "2026-12-02T18:00:00Z"},
                {"id": "older", "reportTypeId": REACH_BASIC_REPORT, "createTime": JOBS_CREATED},
                EXISTING_JOBS[1],
            ]
        )
        self._run(fake, reach.ensure_all)
        assert YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT).job_id == "older"
        assert not [call for call in fake.calls if call[0] == "jobs.create"]

    def test_an_expired_recorded_job_is_replaced(self):
        fake = self._adopted()
        YouTubeReportingJob.objects.filter(report_type_id=REACH_BASIC_REPORT).update(
            expire_time=timezone.now() - timedelta(hours=1), last_report_created_at=timezone.now()
        )
        fake.jobs[0]["expireTime"] = (timezone.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fake.calls.clear()
        self._run(fake, reach.ensure_all)
        job = YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT)
        assert job.job_id == f"new-{REACH_BASIC_REPORT}" and job.origin == "created"
        assert job.expire_time is None and job.last_report_created_at is None

    def test_a_refusal_is_kept_for_the_ui_and_cleared_by_success(self):
        fake = FakeReporting(EXISTING_JOBS)
        fake.errors["jobs.list"] = APIError(
            "YouTube API error 403",
            status_code=403,
            platform="YouTube",
            raw_response={"error": {"code": 403, "message": "YouTube Reporting API has not been used in project 1"}},
        )
        self._run(fake, reach.ensure_all)
        rows = YouTubeReportingJob.objects.filter(social_account=self.account)
        assert rows.count() == 2 and set(rows.values_list("job_id", flat=True)) == {""}
        state = reach.channel_state(self.account)
        assert state["state"] == "unavailable" and "has not been used" in state["message"]
        del fake.errors["jobs.list"]
        self._run(fake, reach.ensure_all)
        assert set(rows.values_list("error", flat=True)) == {""}
        assert reach.channel_state(self.account)["state"] == "waiting"

    def test_skipped_when_analytics_is_off_or_the_channel_needs_reconnecting(self):
        fake = FakeReporting(EXISTING_JOBS)
        AnalyticsPlatformConfig.objects.filter(platform="youtube").update(is_enabled=False)
        self._run(fake, reach.ensure_all)
        assert fake.calls == []
        AnalyticsPlatformConfig.objects.filter(platform="youtube").update(is_enabled=True)
        SocialAccount.objects.filter(pk=self.account.pk).update(analytics_needs_reconnect=True)
        self._run(fake, reach.ensure_all)
        assert fake.calls == [] and not YouTubeReportingJob.objects.exists()

    def test_sweep_sets_jobs_up_too(self):
        fake = FakeReporting(EXISTING_JOBS)
        self._run(fake)
        assert YouTubeReportingJob.objects.filter(job_id__in=[BASIC_JOB_ID, COMBINED_JOB_ID]).count() == 2
        assert ("reports.list", BASIC_JOB_ID, None) in fake.calls


# ---------------------------------------------------------------------------
# Reports: first 48 h, ingestion, replacement, idempotency, failures
# ---------------------------------------------------------------------------


DAY = date(2026, 11, 28)


def _basic_file(rows=None):
    return _gz(
        BASIC_HEADER,
        rows
        or [
            "20261128,UC123,vid1,1000,0.05",
            "20261128,UC123,vid2,400,0.025",
            "20261128,UC123,someone-elses,999,0.5",
        ],
    )


def _combined_file():
    # vid1: search (5) on phone and computer, suggested (7) on phone, over two OSes.
    return _gz(
        COMBINED_HEADER,
        [
            "20261128,UC123,vid1,5,gpd win 5,4,104,300,0.1",
            "20261128,UC123,vid1,5,gpd win 5 review,5,104,100,0.02",
            "20261128,UC123,vid1,5,,2,101,200,0.05",
            "20261128,UC123,vid1,7,abc123,4,104,400,0.025",
            "20261128,UC123,unknown,7,abc123,4,104,50,0.1",
        ],
    )


class NoReportsYetTests(_Base):
    def test_waiting_for_the_first_report(self):
        fake = self._adopted()
        stats = self._run(fake, now=datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        assert stats["listed"] == 0
        job = YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT)
        assert job.last_success_at is not None and job.error == "" and job.last_report_created_at is None
        ctx = reach.reach_context(self.pp, now=datetime(2026, 12, 3, 10, 0, tzinfo=UTC))
        assert ctx["state"] == "waiting"
        assert ctx["message"].startswith("Waiting for YouTube's first report")
        assert ctx["expected_by"] == datetime(2026, 12, 4, 15, 56, 0, 123456, tzinfo=UTC)
        assert not ctx["overdue"] and ctx["impressions"] is None

    def test_overdue_says_so(self):
        self._adopted()
        ctx = reach.reach_context(self.pp, now=datetime(2026, 12, 6, tzinfo=UTC))
        assert ctx["state"] == "waiting" and ctx["overdue"] and "longer than the usual 48 hours" in ctx["message"]

    def test_not_set_up(self):
        ctx = reach.reach_context(self.pp)
        assert ctx["state"] == "not_set_up" and "next pass" in ctx["message"]

    def test_listed_but_not_yet_downloaded_is_still_waiting(self):
        fake = self._adopted()
        fake.add(_report(BASIC_JOB_ID, "r1", DAY, "2026-12-03T02:00:00Z"), _basic_file())
        fake.errors[fake.reports[BASIC_JOB_ID][0]["downloadUrl"]] = APIError("500", status_code=500, platform="YouTube")
        self._run(fake)
        assert reach.channel_state(self.account)["state"] == "waiting"


class IngestionTests(_Base):
    def setUp(self):
        super().setUp()
        self.fake = self._adopted()
        self.fake.add(_report(BASIC_JOB_ID, "b1", DAY, "2026-11-30T02:00:00.000001Z"), _basic_file())
        self.fake.add(_report(COMBINED_JOB_ID, "c1", DAY, "2026-11-30T02:30:00Z"), _combined_file())

    def test_basic_and_combined_reports_are_stored(self):
        stats = self._run(self.fake)
        assert stats["listed"] == 2 and stats["applied"] == 2
        days = {row.video_id: row for row in YouTubeVideoReachDay.objects.all()}
        assert set(days) == {"vid1", "vid2"}  # a video that isn't a BrightBean post isn't kept
        assert days["vid1"].impressions == 1000 and days["vid1"].impressions_ctr == 0.05
        assert days["vid1"].date == DAY and days["vid1"].platform_post_id == self.pp.pk
        assert days["vid2"].impressions_ctr == 0.025

        sources = {
            row.key: row
            for row in YouTubeVideoReachBreakdown.objects.filter(video_id="vid1", dimension="traffic_source")
        }
        assert sources["5"].impressions == 600  # summed over detail, OS and device
        assert abs(sources["5"].impressions_ctr - (300 * 0.1 + 100 * 0.02 + 200 * 0.05) / 600) < 1e-6
        assert sources["7"].impressions == 400 and sources["7"].impressions_ctr == 0.025
        devices = {row.key: row.impressions for row in YouTubeVideoReachBreakdown.objects.filter(dimension="device")}
        assert devices == {"104": 800, "101": 200}

        basic = YouTubeReportingReport.objects.get(report_id="b1")
        assert basic.status == "applied" and basic.rows_read == 3 and basic.rows_stored == 2
        assert basic.report_date == DAY
        job = YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT)
        assert job.last_report_created_at == datetime(2026, 11, 30, 2, 0, 0, 1, tzinfo=UTC)
        assert job.ctr_scale == "ratio"

    def test_rerun_is_idempotent(self):
        self._run(self.fake)
        before = list(YouTubeVideoReachDay.objects.values_list("video_id", "impressions", "impressions_ctr"))
        self.fake.calls.clear()
        # The cursor overlap makes YouTube list the same reports again; the ledger drops them.
        self.fake.reports[BASIC_JOB_ID][0]["createTime"] = "2026-11-30T02:00:00.000001Z"
        stats = self._run(self.fake)
        assert self.fake.downloads() == [] and stats["listed"] == 0
        assert list(YouTubeVideoReachDay.objects.values_list("video_id", "impressions", "impressions_ctr")) == before
        lists = [call for call in self.fake.calls if call[0] == "reports.list" and call[1] == BASIC_JOB_ID]
        assert lists[0][2] == datetime(2026, 11, 30, 2, 0, 0, 1, tzinfo=UTC) - reach.CURSOR_OVERLAP
        assert YouTubeReportingReport.objects.count() == 2

    def test_a_newer_report_for_the_day_replaces_the_old_data(self):
        self._run(self.fake)
        self.fake.add(
            _report(BASIC_JOB_ID, "b2", DAY, "2026-12-01T05:00:00Z"),
            _basic_file(["20261128,UC123,vid1,1500,0.04"]),  # vid2 no longer listed for the day
        )
        self._run(self.fake)
        rows = list(YouTubeVideoReachDay.objects.values_list("video_id", "impressions", "impressions_ctr"))
        assert rows == [("vid1", 1500, 0.04)]
        assert YouTubeReportingReport.objects.get(report_id="b1").status == "superseded"
        assert YouTubeReportingReport.objects.get(report_id="b2").status == "applied"
        assert YouTubeVideoReachDay.objects.get().report.report_id == "b2"

    def test_an_older_report_arriving_late_is_superseded_without_a_download(self):
        self._run(self.fake)
        self.fake.calls.clear()
        late = _report(BASIC_JOB_ID, "b0", DAY, "2026-11-29T23:00:00Z")
        self.fake.add(late, _basic_file(["20261128,UC123,vid1,1,0.9"]))
        YouTubeReportingJob.objects.filter(report_type_id=REACH_BASIC_REPORT).update(last_report_created_at=None)
        self._run(self.fake)
        assert "b0" not in self.fake.downloads()
        assert YouTubeReportingReport.objects.get(report_id="b0").status == "superseded"
        assert YouTubeVideoReachDay.objects.get(video_id="vid1").impressions == 1000

    def test_two_reports_for_one_day_in_one_listing_download_only_the_newest(self):
        self.fake.add(
            _report(BASIC_JOB_ID, "b2", DAY, "2026-12-01T05:00:00Z"), _basic_file(["20261128,UC123,vid1,1500,0.04"])
        )
        self._run(self.fake)
        assert "b1" not in self.fake.downloads() and "b2" in self.fake.downloads()
        assert YouTubeReportingReport.objects.get(report_id="b1").status == "superseded"
        assert YouTubeVideoReachDay.objects.get().impressions == 1500

    def test_each_day_is_replaced_on_its_own(self):
        other = date(2026, 11, 27)
        self.fake.add(
            _report(BASIC_JOB_ID, "b-27", other, "2026-11-29T02:00:00Z"),
            _basic_file(["20261127,UC123,vid1,700,0.03"]),
        )
        self._run(self.fake)
        assert dict(YouTubeVideoReachDay.objects.filter(video_id="vid1").values_list("date", "impressions")) == {
            other: 700,
            DAY: 1000,
        }

    def test_a_percent_scale_ctr_is_read_as_percent_from_then_on(self):
        self.fake.files[self.fake.reports[BASIC_JOB_ID][0]["downloadUrl"]] = _basic_file(
            ["20261128,UC123,vid1,1000,5.0", "20261128,UC123,vid2,400,0.5"]
        )
        self._run(self.fake)
        assert YouTubeVideoReachDay.objects.get(video_id="vid1").impressions_ctr == 0.05
        assert YouTubeVideoReachDay.objects.get(video_id="vid2").impressions_ctr == 0.005
        assert YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT).ctr_scale == "percent"
        # A quiet day where every CTR is below 1 is still a percent.
        self.fake.add(
            _report(BASIC_JOB_ID, "b-27", date(2026, 11, 27), "2026-12-01T02:00:00Z"),
            _basic_file(["20261127,UC123,vid1,10,0.8"]),
        )
        self._run(self.fake)
        assert YouTubeVideoReachDay.objects.get(video_id="vid1", date=date(2026, 11, 27)).impressions_ctr == 0.008

    def test_a_grant_change_mid_download_writes_nothing(self):
        def reconnect(url):
            SocialAccount.objects.filter(pk=self.account.pk).update(youtube_data_generation=99)

        self.fake.on_download = reconnect
        self._run(self.fake)
        assert not YouTubeVideoReachDay.objects.exists()
        assert YouTubeReportingReport.objects.filter(status="applied").count() == 0


class FailureTests(_Base):
    def setUp(self):
        super().setUp()
        self.fake = self._adopted()
        self.report = self.fake.add(_report(BASIC_JOB_ID, "b1", DAY, "2026-11-30T02:00:00Z"), _basic_file())

    def test_a_server_error_retries_then_fails(self):
        self.fake.errors[self.report["downloadUrl"]] = APIError("YouTube API error 503", status_code=503)
        self._run(self.fake)
        ledger = YouTubeReportingReport.objects.get(report_id="b1")
        assert ledger.status == "pending" and ledger.attempts == 1 and "503" in ledger.error
        for _ in range(reach.MAX_REPORT_ATTEMPTS):
            self._run(self.fake)
        ledger.refresh_from_db()
        assert ledger.status == "failed" and ledger.attempts == reach.MAX_REPORT_ATTEMPTS
        assert self.fake.downloads().count("b1") == reach.MAX_REPORT_ATTEMPTS

    def test_a_gone_report_fails_at_once_and_a_bad_file_too(self):
        self.fake.errors[self.report["downloadUrl"]] = APIError("gone", status_code=404)
        bad = self.fake.add(
            _report(BASIC_JOB_ID, "b-bad", date(2026, 11, 27), "2026-11-30T03:00:00Z"), _gz("a,b,c", ["1,2,3"])
        )
        truncated = self.fake.add(
            _report(BASIC_JOB_ID, "b-cut", date(2026, 11, 26), "2026-11-30T04:00:00Z"), _basic_file()[:-12]
        )
        self._run(self.fake)
        statuses = dict(YouTubeReportingReport.objects.values_list("report_id", "status"))
        assert statuses["b1"] == "failed" and statuses["b-bad"] == "failed"
        assert statuses["b-cut"] == "pending"  # a truncated download is retried
        assert "no" in YouTubeReportingReport.objects.get(report_id="b-bad").error
        assert bad and truncated

    def test_spent_quota_trips_the_reporting_breaker(self):
        self.fake.errors[f"reports.list:{BASIC_JOB_ID}"] = QuotaExceededError(
            "quota", resets_at=timezone.now() + timedelta(hours=5), quota_scope="reporting", platform="YouTube"
        )
        self._run(self.fake)
        block = ProviderQuotaBlock.objects.get(platform="youtube")
        assert block.quota_scope == "reporting"
        assert quota.quota_blocked_until("youtube", quota.credential_key({"client_id": "cid"}), "analytics") is None
        self.fake.calls.clear()
        self._run(self.fake)
        assert self.fake.calls == []

    def test_a_throttle_uses_retry_after(self):
        self.fake.errors[f"reports.list:{BASIC_JOB_ID}"] = RateLimitError("429", retry_after=120, platform="YouTube")
        self._run(self.fake)
        block = ProviderQuotaBlock.objects.get(platform="youtube", quota_scope="reporting")
        assert timezone.now() + timedelta(seconds=60) < block.blocked_until <= timezone.now() + timedelta(seconds=130)

    def test_a_server_error_on_the_list_backs_the_job_off(self):
        self.fake.errors[f"reports.list:{BASIC_JOB_ID}"] = APIError("YouTube API error 500", status_code=500)
        now = timezone.now()
        self._run(self.fake, now=now)
        job = YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT)
        assert job.failure_count == 1 and job.next_check_at == now + reach.FAILURE_BACKOFF_BASE and "500" in job.error
        # The combined job is unaffected.
        assert YouTubeReportingJob.objects.get(report_type_id=REACH_COMBINED_REPORT).failure_count == 0
        self.fake.calls.clear()
        self._run(self.fake, now=now + timedelta(hours=1))
        assert ("reports.list", BASIC_JOB_ID, None) not in self.fake.calls

    def test_a_job_youtube_no_longer_has_is_replaced(self):
        self.fake.errors[f"reports.list:{BASIC_JOB_ID}"] = APIError("not found", status_code=404)
        self.fake.jobs = [EXISTING_JOBS[1]]
        self._run(self.fake)
        job = YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT)
        assert job.job_id == "" and "no longer has" in job.error
        self._run(self.fake)
        job.refresh_from_db()
        assert job.job_id == f"new-{REACH_BASIC_REPORT}" and job.error == ""


# ---------------------------------------------------------------------------
# What people see
# ---------------------------------------------------------------------------


class ContextAndUiTests(_Base):
    def setUp(self):
        super().setUp()
        self.fake = self._adopted()
        for day, created, rows in (
            (date(2026, 11, 26), "2026-11-28T02:00:00Z", ["20261126,UC123,vid1,500,0.04"]),
            (date(2026, 11, 27), "2026-11-29T02:00:00Z", ["20261127,UC123,vid2,10,0.1"]),  # vid1: 0 that day
            (DAY, "2026-11-30T02:00:00Z", ["20261128,UC123,vid1,1500,0.06"]),
        ):
            self.fake.add(_report(BASIC_JOB_ID, f"b{day.day}", day, created), _basic_file(rows))
        self.fake.add(_report(COMBINED_JOB_ID, "c1", DAY, "2026-11-30T02:30:00Z"), _combined_file())
        self._run(self.fake)

    def test_totals_daily_and_breakdowns(self):
        ctx = reach.reach_context(self.pp)
        assert ctx["state"] == "ready"
        assert ctx["impressions"] == 2000
        assert abs(ctx["impressions_ctr"] - (500 * 0.04 + 1500 * 0.06) / 2000) < 1e-9
        assert ctx["first_date"] == date(2026, 11, 26) and ctx["last_date"] == DAY and ctx["data_through"] == DAY
        assert [row["impressions"] for row in ctx["daily"]] == [500, 0, 1500]
        assert ctx["daily"][1]["impressions_ctr"] is None
        assert [row["label"] for row in ctx["traffic_sources"]] == ["YouTube search", "Suggested videos"]
        assert ctx["traffic_sources"][0]["share"] == 60.0
        assert [row["label"] for row in ctx["devices"]] == ["Phone", "Computer"]

    def test_a_video_the_reports_dont_mention(self):
        ctx = reach.reach_context(self._pp("vid3"))
        assert ctx["state"] == "no_data" and "28 Nov 2026" in ctx["message"]

    def test_api_shape(self):
        body = reach.reach_api(self.pp)
        assert body["state"] == "ready" and body["impressions"] == 2000
        assert body["daily"][0] == {"date": "2026-11-26", "impressions": 500, "impressions_ctr": 0.04}
        assert body["data_through"] == "2026-11-28" and body["traffic_sources"][0]["key"] == "5"

    def test_drawer_shows_impressions_and_ctr(self):
        self.client.force_login(self.user)
        url = reverse("analytics:post_detail", kwargs={"workspace_id": self.workspace.id, "post_id": self.pp.id})
        body = self.client.get(url, HTTP_HX_REQUEST="true").content.decode()
        assert 'data-yt-reach-state="ready"' in body
        assert "Impressions click-through rate" in body and "2,000" in body and "5.5%" in body
        assert "Daily impressions" in body and "Impressions by traffic source" in body and "YouTube search" in body
        assert "a day or two later" in body
        # Shown even before the Analytics API report has been read.
        assert "Not read yet" in body

    def test_drawer_waiting_state(self):
        YouTubeReportingReport.objects.all().delete()
        YouTubeVideoReachDay.objects.all().delete()
        self.client.force_login(self.user)
        url = reverse("analytics:post_detail", kwargs={"workspace_id": self.workspace.id, "post_id": self.pp.id})
        body = self.client.get(url, HTTP_HX_REQUEST="true").content.decode()
        assert 'data-yt-reach-state="waiting"' in body and "Waiting for YouTube&#x27;s first report" in body

    def test_composer_panel_summary(self):
        from apps.publisher.youtube_video import panel_context

        panel = panel_context(self.pp)
        assert panel["reach"]["impressions"] == 2000
        html = render_to_string(
            "composer/partials/youtube_video_live.html",
            {"live": None, "snapshot": None, "yt": {"state": "public"}, "reach": panel["reach"]},
        )
        assert 'data-yt-reach-state="ready"' in html and "2,000" in html and "5.5%" in html
        assert "a day or two after each day" in html
        waiting = render_to_string(
            "composer/partials/youtube_video_live.html",
            {"live": None, "snapshot": None, "yt": {"state": "public"}, "reach": reach.reach_context(self._pp("x"))},
        )
        assert "Impressions and CTR:" in waiting


# ---------------------------------------------------------------------------
# Retention, cascade, task registration
# ---------------------------------------------------------------------------


class RetentionTests(_Base):
    def setUp(self):
        super().setUp()
        self.fake = self._adopted()
        self.fake.add(_report(BASIC_JOB_ID, "b1", DAY, "2026-11-30T02:00:00Z"), _basic_file())
        self.fake.add(_report(COMBINED_JOB_ID, "c1", DAY, "2026-11-30T02:30:00Z"), _combined_file())
        self._run(self.fake)

    def test_history_window_and_stale_jobs(self):
        now = timezone.now()
        cutoff = now - timedelta(days=29)
        reach.delete_expired(self.account, now=now, cutoff=cutoff, history_start=DAY)
        assert YouTubeVideoReachDay.objects.count() == 2  # DAY is inside the window
        reach.delete_expired(self.account, now=now, cutoff=cutoff, history_start=DAY + timedelta(days=1))
        assert not YouTubeVideoReachDay.objects.exists() and not YouTubeVideoReachBreakdown.objects.exists()

    def test_a_sync_that_stopped_refreshing_loses_its_copies(self):
        now = timezone.now()
        YouTubeReportingJob.objects.filter(report_type_id=REACH_COMBINED_REPORT).update(
            last_success_at=now - timedelta(days=30)
        )
        reach.delete_expired(
            now=now, account=self.account, cutoff=now - timedelta(days=29), history_start=date(2026, 1, 1)
        )
        assert YouTubeVideoReachDay.objects.count() == 2 and not YouTubeVideoReachBreakdown.objects.exists()

    def test_old_ledger_rows_go(self):
        now = datetime(2027, 3, 1, tzinfo=UTC)
        reach.delete_expired(self.account, now=now, cutoff=now - timedelta(days=29), history_start=date(2026, 1, 1))
        assert not YouTubeReportingReport.objects.exists()

    def test_compliance_pass_calls_it(self):
        from apps.social_accounts import youtube_compliance

        with patch.object(reach, "delete_expired") as delete:
            youtube_compliance._delete_expired(self.account, timezone.now())
        assert delete.call_count == 1 and delete.call_args.kwargs["history_start"]

    def test_deleting_the_post_or_the_account_cascades(self):
        self.pp.delete()
        assert set(YouTubeVideoReachDay.objects.values_list("video_id", flat=True)) == {"vid2"}
        assert not YouTubeVideoReachBreakdown.objects.filter(video_id="vid1").exists()
        self.account.delete()
        assert not YouTubeReportingJob.objects.exists() and not YouTubeReportingReport.objects.exists()
        assert not YouTubeVideoReachDay.objects.exists()


class TaskRegistrationTests(TestCase):
    def test_registered_at_migrate_once(self):
        from background_task.models import Task

        from apps.analytics.apps import AnalyticsConfig

        Task.objects.filter(verbose_name__in=["ensure_youtube_reporting_jobs", "sync_youtube_reach_reports"]).delete()
        AnalyticsConfig._register_youtube_reach_tasks(sender=None)
        AnalyticsConfig._register_youtube_reach_tasks(sender=None)
        tasks = {task.verbose_name: task for task in Task.objects.filter(verbose_name__contains="youtube_re")}
        assert tasks["ensure_youtube_reporting_jobs"].repeat == reach.ENSURE_INTERVAL_SECONDS
        assert tasks["sync_youtube_reach_reports"].repeat == reach.SWEEP_INTERVAL_SECONDS
        assert Task.objects.filter(verbose_name="sync_youtube_reach_reports").count() == 1

    def test_tasks_run_the_passes(self):
        from apps.analytics import tasks

        with patch.object(reach, "sweep", return_value={"listed": 1, "applied": 1}) as sweep:
            tasks.sync_youtube_reach_reports.task_function()
        with patch.object(reach, "ensure_all", return_value=2) as ensure:
            tasks.ensure_youtube_reporting_jobs.task_function()
        assert sweep.called and ensure.called


class EnsurePassCostTests(_Base):
    def test_no_token_refresh_for_a_channel_whose_jobs_are_recorded(self):
        self._adopted()
        with patch("apps.analytics.tasks._analytics_provider_and_token") as token:
            reach.ensure_all()
        assert not token.called

    def test_percent_seen_on_the_other_job_wins(self):
        fake = self._adopted()
        YouTubeReportingJob.objects.filter(report_type_id=REACH_COMBINED_REPORT).update(ctr_scale="percent")
        YouTubeReportingJob.objects.filter(report_type_id=REACH_BASIC_REPORT).update(ctr_scale="ratio")
        fake.add(_report(BASIC_JOB_ID, "b1", DAY, "2026-11-30T02:00:00Z"), _basic_file(["20261128,UC123,vid1,100,0.9"]))
        self._run(fake)
        assert YouTubeVideoReachDay.objects.get().impressions_ctr == 0.009
        assert YouTubeReportingJob.objects.get(report_type_id=REACH_BASIC_REPORT).ctr_scale == "percent"

    def test_scale_is_told_by_rows_that_are_not_kept_too(self):
        fake = self._adopted()
        fake.add(
            _report(BASIC_JOB_ID, "b1", DAY, "2026-11-30T02:00:00Z"),
            _basic_file(["20261128,UC123,vid1,100,0.9", "20261128,UC123,not-ours,5,40.0"]),
        )
        self._run(fake)
        assert YouTubeVideoReachDay.objects.get().impressions_ctr == 0.009
