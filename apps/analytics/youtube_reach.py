"""Impressions and impressions click-through rate from YouTube's bulk Reporting API (DROIX).

The YouTube Analytics API has no impressions. The Reporting API does, as two
daily reports per channel (https://developers.google.com/youtube/reporting/v1/reports/channel_reports):

- ``channel_reach_basic_a1``: per video per day, ``video_thumbnail_impressions``
  and ``video_thumbnail_impressions_ctr`` → :class:`YouTubeVideoReachDay`.
- ``channel_reach_combined_a1``: the same, split by traffic source type, traffic
  source detail, operating system and device type → :class:`YouTubeVideoReachBreakdown`,
  summed to traffic source type and to device type (detail and OS are dropped).

Only videos that are BrightBean posts are kept.

How it runs:

1. :func:`ensure_jobs`: one Reporting job per report type per channel.
   ``jobs.list`` first, and a job the channel already has for the type is
   adopted; ``jobs.create`` only when there is none (a 409 means one appeared
   meanwhile: list again and adopt). Idempotent; it calls YouTube only for a
   channel missing a job. Daily (``ensure_youtube_reporting_jobs``) and at the
   start of every sweep.
2. :func:`sweep` (every 6 h): per job, ``jobs.reports.list`` with
   ``createdAfter`` = the newest ``createTime`` seen (less an hour of overlap;
   the ledger drops repeats), each new report recorded in the ledger
   (:class:`YouTubeReportingReport`), then the pending ones downloaded (newest
   day first; for one day the newest ``createTime`` first), stream-parsed and
   the day's rows replaced. A report no newer than the one already applied for
   its ``startTime``/``endTime`` is marked superseded without a download.

Timing: YouTube's first report comes within about 48 hours of a job's creation,
with about 30 days of backfill; then one file per day, a day or two after the
day (days run midnight to midnight UTC-8). Files stay downloadable for 60 days.

Quota: the Reporting API's own, not the Data API's 10,000 units nor the
Analytics API's. A sweep costs one list per job (two per channel) plus one
download per new report (normally two a day per channel). A spent quota or a
429 trips the shared breaker under the "reporting" scope; 5xx and network
errors back off the job, or retry just the one report (failed after
``MAX_REPORT_ATTEMPTS``).

Scope: ``yt-analytics.readonly``, which BrightBean already requests when
YouTube analytics is on. Nothing here needs another.
"""

from __future__ import annotations

import csv
import logging
import zlib
from collections import defaultdict
from datetime import date, datetime, timedelta

import httpx
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from providers.exceptions import APIError, RateLimitError, TokenExpiredError
from providers.youtube import (
    REACH_BASIC_REPORT,
    REACH_COMBINED_REPORT,
    REACH_CTR_COLUMN,
    REACH_IMPRESSIONS_COLUMN,
    REACH_REPORT_TYPES,
    REPORTING_DEVICE_LABELS,
    REPORTING_TRAFFIC_SOURCE_LABELS,
    parse_report_date,
    parse_reporting_timestamp,
    reporting_day,
)

from .models import (
    YouTubeReportingJob,
    YouTubeReportingReport,
    YouTubeVideoReachBreakdown,
    YouTubeVideoReachDay,
)

logger = logging.getLogger(__name__)

REPORTING_SCOPE = "reporting"
SWEEP_INTERVAL_SECONDS = 6 * 3600
ENSURE_INTERVAL_SECONDS = 24 * 3600
FIRST_REPORT_WAIT = timedelta(hours=48)
CURSOR_OVERLAP = timedelta(hours=1)
# Enough for the ~30 days of backfill in one pass; the rest waits a sweep.
REPORTS_PER_JOB_PER_SWEEP = 40
MAX_REPORT_ATTEMPTS = 5
FAILURE_BACKOFF_BASE = timedelta(hours=6)
FAILURE_BACKOFF_MAX = timedelta(days=2)
# A throttle that names no Retry-After stands down this long.
THROTTLE_BACKOFF = timedelta(minutes=15)
# Ledger rows outlive the reports' 60-day availability by a margin, then go.
LEDGER_DAYS = 90
# A report covers one day; never treat a window as wider than this.
_MAX_WINDOW_DAYS = 31
JOB_NAME = "BrightBean {report_type_id}"
LATENCY_NOTE = (
    "Impressions and click-through rate come from YouTube's Reporting API: one file per day "
    "(midnight to midnight Pacific), which YouTube publishes a day or two later."
)
_DIMENSIONS = (
    (YouTubeVideoReachBreakdown.Dimension.TRAFFIC_SOURCE, "traffic_source_type", REPORTING_TRAFFIC_SOURCE_LABELS),
    (YouTubeVideoReachBreakdown.Dimension.DEVICE, "device_type", REPORTING_DEVICE_LABELS),
)


class ReportParseError(ValueError):
    """The file isn't a reach report BrightBean can read."""


def reporting_accounts():
    """YouTube channels whose reach reports BrightBean reads."""
    from apps.social_accounts.models import SocialAccount

    return SocialAccount.objects.filter(
        platform="youtube",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        analytics_needs_reconnect=False,
    )


def _backoff(failures: int) -> timedelta:
    return min(FAILURE_BACKOFF_BASE * (2 ** min(max(failures - 1, 0), 8)), FAILURE_BACKOFF_MAX)


def _same_grant(account) -> bool:
    """Inside a transaction: the account still exists under the grant this pass started with."""
    from apps.social_accounts.models import SocialAccount

    return (
        SocialAccount.objects.select_for_update()
        .filter(pk=account.pk, youtube_data_generation=account.youtube_data_generation)
        .exists()
    )


def _error_text(exc: Exception) -> str:
    from providers.google_errors import google_error_message

    message = google_error_message(getattr(exc, "raw_response", None) or {})
    return (message or str(exc))[:1000]


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


def _usable_job(job: dict, report_type_id: str, now: datetime) -> bool:
    if job.get("reportTypeId") != report_type_id or not job.get("id") or job.get("systemManaged"):
        return False
    expires = parse_reporting_timestamp(job.get("expireTime"))
    return expires is None or expires > now


def _pick_job(remote: list[dict], report_type_id: str, now: datetime) -> dict | None:
    """The channel's job for this type; the oldest when there are several (it has the most history)."""
    candidates = [job for job in remote if _usable_job(job, report_type_id, now)]
    candidates.sort(key=lambda job: (parse_reporting_timestamp(job.get("createTime")) or now, job["id"]))
    return candidates[0] if candidates else None


def _needs_job(row: YouTubeReportingJob | None, now: datetime) -> bool:
    return row is None or not row.job_id or (row.expire_time is not None and row.expire_time <= now)


def _missing_jobs(account, now: datetime) -> list[str]:
    rows = {row.report_type_id: row for row in YouTubeReportingJob.objects.filter(social_account=account)}
    return [report_type_id for report_type_id in REACH_REPORT_TYPES if _needs_job(rows.get(report_type_id), now)]


def _save_job(account, report_type_id: str, job: dict, origin: str, now: datetime) -> bool:
    with transaction.atomic():
        if not _same_grant(account):
            return False
        row, _ = YouTubeReportingJob.objects.select_for_update().get_or_create(
            social_account=account, report_type_id=report_type_id
        )
        if row.job_id != job["id"]:
            # Another job's reports are all new to us: list them from the start.
            row.last_report_created_at = None
        row.job_id = str(job["id"])[:64]
        row.job_name = str(job.get("name") or "")[:100]
        row.origin = origin
        row.job_created_at = parse_reporting_timestamp(job.get("createTime")) or now
        row.expire_time = parse_reporting_timestamp(job.get("expireTime"))
        row.error = ""
        row.failure_count = 0
        row.next_check_at = None
        row.save()
    logger.info("YouTube Reporting: %s %s job %s for account %s", origin, report_type_id, row.job_id, account.pk)
    return True


def _record_ensure_error(account, report_type_ids, exc: Exception, now: datetime) -> None:
    """Keep why a job couldn't be set up where the UI looks (a row with no job id)."""
    with transaction.atomic():
        if not _same_grant(account):
            return
        for report_type_id in report_type_ids:
            row, _ = YouTubeReportingJob.objects.select_for_update().get_or_create(
                social_account=account, report_type_id=report_type_id
            )
            row.failure_count += 1
            row.error = _error_text(exc)
            row.last_checked_at = now
            row.save(update_fields=["failure_count", "error", "last_checked_at", "updated_at"])


def ensure_jobs(account, provider, access_token: str, *, now: datetime | None = None) -> int:
    """Adopt or create this channel's reach jobs. Returns how many rows changed.

    Never creates a job for a type the channel already has one for: ``jobs.list``
    is read first, and a 409 from ``jobs.create`` is answered by adopting.
    """
    now = now or timezone.now()
    missing = _missing_jobs(account, now)
    if not missing:
        return 0
    unresolved = list(missing)
    try:
        remote = provider.list_reporting_jobs(access_token)
        changed = 0
        for report_type_id in missing:
            job = _pick_job(remote, report_type_id, now)
            origin = YouTubeReportingJob.Origin.ADOPTED
            if job is None:
                try:
                    job = provider.create_reporting_job(
                        access_token, report_type_id, JOB_NAME.format(report_type_id=report_type_id)
                    )
                    origin = YouTubeReportingJob.Origin.CREATED
                except APIError as exc:
                    if exc.status_code != 409:
                        raise
                    remote = provider.list_reporting_jobs(access_token)
                    job = _pick_job(remote, report_type_id, now)
                    if job is None:
                        raise
            if not (job or {}).get("id"):
                raise APIError("YouTube returned a reporting job without an id", platform="YouTube")
            if _save_job(account, report_type_id, job, origin, now):
                changed += 1
            unresolved.remove(report_type_id)
        return changed
    except (APIError, httpx.HTTPError) as exc:
        _record_ensure_error(account, unresolved, exc, now)
        raise


# ---------------------------------------------------------------------------
# Listing reports
# ---------------------------------------------------------------------------


def _record_listed(job: YouTubeReportingJob, listed: list[dict]) -> int:
    """Ledger rows for reports not seen before; moves the ``createdAfter`` cursor. Returns how many were new."""
    account = job.social_account
    new = 0
    newest = job.last_report_created_at
    with transaction.atomic():
        if not _same_grant(account):
            return 0
        for item in listed:
            start = parse_reporting_timestamp(item.get("startTime"))
            end = parse_reporting_timestamp(item.get("endTime"))
            created = parse_reporting_timestamp(item.get("createTime"))
            report_id, url = str(item.get("id") or ""), str(item.get("downloadUrl") or "")
            if not (report_id and start and end and created and url):
                logger.warning("YouTube Reporting: skipping an incomplete report entry for job %s", job.job_id)
                continue
            newest = max(newest, created) if newest else created
            _, made = YouTubeReportingReport.objects.get_or_create(
                job=job,
                report_id=report_id[:64],
                defaults={
                    "start_time": start,
                    "end_time": end,
                    "create_time": created,
                    "report_date": reporting_day(start),
                    "download_url": url[:1000],
                },
            )
            new += int(made)
        if newest != job.last_report_created_at:
            job.last_report_created_at = newest
            YouTubeReportingJob.objects.filter(pk=job.pk).update(last_report_created_at=newest)
    return new


# ---------------------------------------------------------------------------
# Ingesting one report
# ---------------------------------------------------------------------------


def _window_dates(report: YouTubeReportingReport) -> list[date]:
    first = reporting_day(report.start_time)
    last = reporting_day(report.end_time - timedelta(microseconds=1))
    span = min(max((last - first).days, 0), _MAX_WINDOW_DAYS - 1)
    return [first + timedelta(days=offset) for offset in range(span + 1)]


def _posts_by_video(account) -> dict[str, list[int]]:
    from apps.composer.models import PlatformPost

    out: dict[str, list] = defaultdict(list)
    for pk, video_id in (
        PlatformPost.objects.filter(social_account=account)
        .exclude(platform_post_id="")
        .values_list("pk", "platform_post_id")
    ):
        out[video_id].append(pk)
    return out


def _number(value) -> float:
    try:
        number = float(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0.0
    return number if number == number and number >= 0 else 0.0  # drop NaN and negatives


def _parse(rows, *, combined: bool, videos: dict, window: list[date]) -> dict:
    """Stream the CSV into per-(video, day[, dimension, key]) sums of impressions and raw CTR × impressions."""
    single_day = window[0] if len(window) == 1 else None
    allowed = set(window)
    totals: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0])
    read = 0
    max_ctr = 0.0
    header_checked = False
    for row in rows:
        if not header_checked:
            missing = {"video_id", REACH_IMPRESSIONS_COLUMN, REACH_CTR_COLUMN} - set(row)
            if combined:
                missing |= {column for _, column, _ in _DIMENSIONS} - set(row)
            if missing:
                raise ReportParseError(f"The report has no {', '.join(sorted(missing))} column")
            header_checked = True
        read += 1
        impressions = _number(row.get(REACH_IMPRESSIONS_COLUMN))
        ctr = _number(row.get(REACH_CTR_COLUMN))
        if impressions > 0:
            # Every row counts towards telling the CTR's scale, kept or not.
            max_ctr = max(max_ctr, ctr)
        video_id = (row.get("video_id") or "").strip()
        if video_id not in videos:
            continue
        day = parse_report_date(row.get("date")) or single_day
        if day is None or day not in allowed:
            continue
        keys = (
            [(video_id, day, dimension, (row.get(column) or "").strip() or "?") for dimension, column, _ in _DIMENSIONS]
            if combined
            else [(video_id, day)]
        )
        for key in keys:
            totals[key][0] += impressions
            totals[key][1] += impressions * ctr
    return {"totals": totals, "rows_read": read, "max_ctr": max_ctr}


def _ctr_divisor(job: YouTubeReportingJob, max_ctr: float) -> tuple[float, str]:
    """``(divisor, scale)``: the Reporting docs call the CTR a percentage without saying 0–1 or 0–100.

    A value above 1 can only be a percent; once a channel's files have shown
    that, every file is read that way (a quiet day can be all below 1%).
    """
    # Only "percent" is ever proven; "ratio" is the reading until it is.
    percent_seen = (
        job.ctr_scale == "percent"
        or YouTubeReportingJob.objects.filter(social_account_id=job.social_account_id, ctr_scale="percent").exists()
    )
    if max_ctr > 1.0 or percent_seen:
        return 100.0, "percent"
    return 1.0, job.ctr_scale or ("ratio" if max_ctr > 0 else "")


def _rows_to_store(job, report, parsed: dict, videos: dict, divisor: float, now: datetime) -> list:
    combined = job.report_type_id == REACH_COMBINED_REPORT
    out = []
    for key, (impressions, weighted) in parsed["totals"].items():
        ctr = min(max((weighted / impressions) / divisor, 0.0), 1.0) if impressions else 0.0
        fields = {
            "social_account_id": job.social_account_id,
            "video_id": key[0],
            "date": key[1],
            "impressions": round(impressions),
            "impressions_ctr": round(ctr, 6),
            "report": report,
            "fetched_at": now,
        }
        for platform_post_id in videos[key[0]]:
            if combined:
                out.append(
                    YouTubeVideoReachBreakdown(
                        platform_post_id=platform_post_id, dimension=key[2], key=key[3][:16], **fields
                    )
                )
            else:
                out.append(YouTubeVideoReachDay(platform_post_id=platform_post_id, **fields))
    return out


def _superseded(report: YouTubeReportingReport) -> bool:
    """A report for the same window, at least as new, is already applied."""
    return (
        YouTubeReportingReport.objects.filter(
            job_id=report.job_id,
            status=YouTubeReportingReport.Status.APPLIED,
            start_time=report.start_time,
            end_time=report.end_time,
            create_time__gte=report.create_time,
        )
        .exclude(pk=report.pk)
        .exists()
    )


def _mark(report: YouTubeReportingReport, status: str, now: datetime, error: str = "") -> None:
    report.status = status
    report.processed_at = now
    report.error = error[:1000]
    report.save(update_fields=["status", "processed_at", "error"])


def ingest_report(job: YouTubeReportingJob, report: YouTubeReportingReport, provider, access_token: str, *, now) -> str:
    """Download one report and replace its day's rows. Returns the report's new status."""
    if _superseded(report):
        _mark(report, YouTubeReportingReport.Status.SUPERSEDED, now)
        return report.status
    account = job.social_account
    combined = job.report_type_id == REACH_COMBINED_REPORT
    videos = _posts_by_video(account)
    window = _window_dates(report)
    with provider.open_report(access_token, report.download_url) as rows:
        parsed = _parse(rows, combined=combined, videos=videos, window=window)
    divisor, scale = _ctr_divisor(job, parsed["max_ctr"])
    model = YouTubeVideoReachBreakdown if combined else YouTubeVideoReachDay

    with transaction.atomic():
        if not _same_grant(account):
            return report.status
        locked_job = YouTubeReportingJob.objects.select_for_update().get(pk=job.pk)
        current = YouTubeReportingReport.objects.select_for_update().get(pk=report.pk)
        if current.status != YouTubeReportingReport.Status.PENDING:
            return current.status
        if _superseded(current):
            _mark(current, YouTubeReportingReport.Status.SUPERSEDED, now)
            return current.status
        objects = _rows_to_store(locked_job, current, parsed, videos, divisor, now)
        # The newest report for a day is the whole truth for that day: drop
        # what an older one said (including videos it no longer lists).
        model.objects.filter(social_account=account, date__in=window).delete()
        model.objects.bulk_create(objects, batch_size=1000)
        YouTubeReportingReport.objects.filter(
            job_id=locked_job.pk,
            status=YouTubeReportingReport.Status.APPLIED,
            start_time=current.start_time,
            end_time=current.end_time,
        ).exclude(pk=current.pk).update(status=YouTubeReportingReport.Status.SUPERSEDED)
        current.rows_read = parsed["rows_read"]
        current.rows_stored = len(objects)
        current.attempts += 1
        current.status = YouTubeReportingReport.Status.APPLIED
        current.processed_at = now
        current.error = ""
        current.save(update_fields=["rows_read", "rows_stored", "attempts", "status", "processed_at", "error"])
        if scale and locked_job.ctr_scale != scale and locked_job.ctr_scale != "percent":
            locked_job.ctr_scale = scale
            locked_job.save(update_fields=["ctr_scale", "updated_at"])
            job.ctr_scale = scale
    report.status = current.status
    return current.status


def _report_failed(report: YouTubeReportingReport, exc: Exception, now: datetime) -> str:
    gone = isinstance(exc, APIError) and exc.status_code in (404, 410)
    report.attempts += 1
    report.error = _error_text(exc)
    if gone or isinstance(exc, ReportParseError) or report.attempts >= MAX_REPORT_ATTEMPTS:
        report.status = YouTubeReportingReport.Status.FAILED
        report.processed_at = now
    report.save(update_fields=["attempts", "error", "status", "processed_at"])
    logger.warning("YouTube Reporting: report %s (%s) failed: %s", report.report_id, report.report_date, report.error)
    return report.status


def sync_job(job: YouTubeReportingJob, provider, access_token: str, *, now: datetime, stats: dict) -> None:
    """List this job's new reports and apply the pending ones.

    Raises quota, throttle and token errors (they stop the account); records
    everything else on the job or the report.
    """
    created_after = job.last_report_created_at - CURSOR_OVERLAP if job.last_report_created_at else None
    try:
        listed = provider.list_reports(access_token, job.job_id, created_after=created_after)
    except APIError as exc:
        if exc.status_code == 404:
            YouTubeReportingJob.objects.filter(pk=job.pk).update(
                job_id="",
                error="YouTube no longer has this reporting job; BrightBean sets up a new one on its next pass.",
                last_checked_at=now,
            )
            return
        raise
    stats["listed"] += _record_listed(job, listed)
    pending = list(
        YouTubeReportingReport.objects.filter(job=job, status=YouTubeReportingReport.Status.PENDING).order_by(
            "-report_date", "-create_time"
        )[:REPORTS_PER_JOB_PER_SWEEP]
    )
    for report in pending:
        try:
            status = ingest_report(job, report, provider, access_token, now=now)
        except (RateLimitError, TokenExpiredError):
            raise
        except (
            APIError,
            httpx.HTTPError,
            csv.Error,
            OSError,
            EOFError,
            zlib.error,
            UnicodeDecodeError,
            ValueError,
        ) as exc:
            status = _report_failed(report, exc, now)
        stats[status] = stats.get(status, 0) + 1
    YouTubeReportingJob.objects.filter(pk=job.pk).update(
        last_checked_at=now, last_success_at=now, error="", failure_count=0, next_check_at=None
    )


def _job_failed(job: YouTubeReportingJob, exc: Exception, now: datetime) -> None:
    failures = job.failure_count + 1
    YouTubeReportingJob.objects.filter(pk=job.pk).update(
        failure_count=failures, error=_error_text(exc), last_checked_at=now, next_check_at=now + _backoff(failures)
    )
    logger.warning("YouTube Reporting: job %s failed (%s): %s", job.job_id, type(exc).__name__, _error_text(exc))


# ---------------------------------------------------------------------------
# The passes
# ---------------------------------------------------------------------------


def _trip(key: str, exc: Exception) -> None:
    from apps.common import quota

    retry_after = getattr(exc, "retry_after", None)
    quota.trip_from_exception(
        "youtube",
        key,
        exc,
        default_scope=REPORTING_SCOPE,
        fallback_backoff=timedelta(seconds=retry_after) if retry_after else THROTTLE_BACKOFF,
    )


def _accounts_with_access(now: datetime, *, only_missing_jobs: bool = False):
    """Yield ``(account, provider, access_token, credential_key)`` for every channel that can be read now.

    ``only_missing_jobs`` skips, before any token refresh, channels whose jobs are all recorded.
    """
    from apps.common import quota

    from . import services
    from .tasks import _analytics_provider_and_token

    if services.analytics_availability("youtube") is not None:
        return
    for account in list(reporting_accounts()):
        if only_missing_jobs and not _missing_jobs(account, now):
            continue
        try:
            provider, access_token = _analytics_provider_and_token(account)
        except Exception:
            logger.exception("YouTube Reporting: no provider for account %s", account.pk)
            continue
        key = quota.credential_key(getattr(provider, "credentials", None))
        if quota.quota_blocked_until("youtube", key, REPORTING_SCOPE):
            continue
        yield account, provider, access_token, key


def ensure_all(now: datetime | None = None) -> int:
    """Adopt or create the reach jobs for every eligible channel. Returns how many job rows changed."""
    now = now or timezone.now()
    changed = 0
    for account, provider, access_token, key in _accounts_with_access(now, only_missing_jobs=True):
        try:
            changed += ensure_jobs(account, provider, access_token, now=now)
        except RateLimitError as exc:
            _trip(key, exc)
        except TokenExpiredError:
            logger.warning("YouTube Reporting: token rejected for account %s", account.pk)
        except (APIError, httpx.HTTPError) as exc:
            logger.warning("YouTube Reporting: jobs not set up for account %s: %s", account.pk, _error_text(exc))
    return changed


def sweep(now: datetime | None = None) -> dict:
    """Ensure jobs, list new reports, download and apply them, for every eligible channel."""
    now = now or timezone.now()
    stats: dict = {"accounts": 0, "listed": 0}
    for account, provider, access_token, key in _accounts_with_access(now):
        stats["accounts"] += 1
        try:
            ensure_jobs(account, provider, access_token, now=now)
        except RateLimitError as exc:
            _trip(key, exc)
            continue
        except TokenExpiredError:
            logger.warning("YouTube Reporting: token rejected for account %s", account.pk)
            continue
        except (APIError, httpx.HTTPError):
            pass  # recorded on the job rows; any job that does exist is still read below
        jobs = (
            YouTubeReportingJob.objects.filter(social_account=account)
            .exclude(job_id="")
            .select_related("social_account")
        )
        for job in jobs:
            if job.next_check_at and job.next_check_at > now:
                continue
            try:
                sync_job(job, provider, access_token, now=now, stats=stats)
            except RateLimitError as exc:
                _trip(key, exc)
                break
            except TokenExpiredError as exc:
                _job_failed(job, exc, now)
                break
            except (APIError, httpx.HTTPError) as exc:
                _job_failed(job, exc, now)
    return stats


# ---------------------------------------------------------------------------
# What the UI and the API show
# ---------------------------------------------------------------------------


def channel_state(account, *, now: datetime | None = None) -> dict:
    """Where this channel's reach data stands.

    ``state``: ``ready`` (reports applied; ``data_through`` is the newest day),
    ``waiting`` (jobs exist, YouTube hasn't delivered the first report yet),
    ``not_set_up`` (no job yet) or ``unavailable`` (analytics off or the job
    couldn't be set up; ``message`` says why).
    """
    from .youtube_video_reports import _gate

    now = now or timezone.now()
    jobs = {job.report_type_id: job for job in YouTubeReportingJob.objects.filter(social_account=account)}
    basic = jobs.get(REACH_BASIC_REPORT)
    out = {
        "state": "",
        "message": "",
        "data_through": None,
        "waiting_since": None,
        "expected_by": None,
        "overdue": False,
        "error": "",
    }
    out["error"] = next((job.error for job in jobs.values() if job.error), "")
    latest = (
        YouTubeReportingReport.objects.filter(job=basic, status=YouTubeReportingReport.Status.APPLIED).aggregate(
            latest=Max("report_date")
        )["latest"]
        if basic
        else None
    )
    out["data_through"] = latest
    gate = _gate(account)
    if latest:
        out["state"] = "ready"
        if gate:
            out["message"] = gate
    elif gate:
        out.update(state="unavailable", message=gate)
    elif basic is None or not basic.job_id:
        if out["error"]:
            out.update(state="unavailable", message=f"YouTube's Reporting API refused: {out['error']}")
        else:
            out.update(
                state="not_set_up",
                message="BrightBean asks YouTube for this channel's daily reach report on its next pass (within a day).",
            )
    else:
        since = basic.job_created_at or basic.created_at
        expected = since + FIRST_REPORT_WAIT
        out.update(state="waiting", waiting_since=since, expected_by=expected, overdue=now >= expected)
        if now < expected:
            out["message"] = (
                "Waiting for YouTube's first report. YouTube sends the first one within about 48 hours "
                "of the reporting job's creation, with about 30 days of history."
            )
        else:
            out["message"] = (
                "Waiting for YouTube's first report, which is taking longer than the usual 48 hours. "
                "BrightBean checks every 6 hours."
            )
    return out


def _day_label(value: date) -> str:
    return f"{value.day} {value:%b %Y}"


def _weighted(rows) -> tuple[int, float | None]:
    impressions = sum(row["impressions"] for row in rows)
    clicks = sum(row["impressions"] * row["impressions_ctr"] for row in rows)
    return impressions, (clicks / impressions if impressions else None)


def reach_context(pp, *, now: datetime | None = None) -> dict:
    """Impressions and CTR for one post's video: totals, daily series, traffic sources and devices.

    ``impressions_ctr`` values are ratios (0–1). ``state`` is the channel's
    (see :func:`channel_state`), or ``no_data`` when the channel has reports
    but none mention this video yet.
    """
    account = pp.social_account
    channel = channel_state(account, now=now)
    days = list(pp.youtube_reach_days.order_by("date").values("date", "impressions", "impressions_ctr"))
    out = {
        **channel,
        "video_id": pp.platform_post_id or "",
        "impressions": None,
        "impressions_ctr": None,
        "first_date": None,
        "last_date": None,
        "daily": [],
        "traffic_sources": [],
        "devices": [],
        "latency_note": LATENCY_NOTE,
    }
    if channel["state"] == "ready" and not days:
        out["state"] = "no_data"
        out["message"] = (
            "No impressions for this video in YouTube's reports yet. A day's numbers arrive a day or two later"
            + (f"; the newest report is for {_day_label(channel['data_through'])}." if channel["data_through"] else ".")
        )
    if not days:
        return out
    if out["state"] != "ready":
        out["state"] = "ready"
    impressions, ctr = _weighted(days)
    out.update(impressions=impressions, impressions_ctr=ctr, first_date=days[0]["date"], last_date=days[-1]["date"])

    # Every day from the first impression to the newest report: a day the
    # channel's report covers without this video is a 0, a day no applied
    # report covers is a gap (None).
    covered = set(
        YouTubeReportingReport.objects.filter(
            job__social_account=account,
            job__report_type_id=REACH_BASIC_REPORT,
            status=YouTubeReportingReport.Status.APPLIED,
            report_date__gte=days[0]["date"],
        ).values_list("report_date", flat=True)
    )
    by_day = {row["date"]: row for row in days}
    end = max(channel["data_through"] or days[-1]["date"], days[-1]["date"])
    day = days[0]["date"]
    while day <= end and len(out["daily"]) < 400:
        row = by_day.get(day)
        if row is not None:
            out["daily"].append(
                {"date": day, "impressions": row["impressions"], "impressions_ctr": row["impressions_ctr"]}
            )
        elif day in covered:
            out["daily"].append({"date": day, "impressions": 0, "impressions_ctr": None})
        else:
            out["daily"].append({"date": day, "impressions": None, "impressions_ctr": None})
        day += timedelta(days=1)

    breakdown: dict[tuple, list] = defaultdict(list)
    for row in pp.youtube_reach_breakdowns.values("dimension", "key", "impressions", "impressions_ctr"):
        breakdown[(row["dimension"], row["key"])].append(row)
    for dimension, _, labels in _DIMENSIONS:
        rows = []
        for (dim, key), values in breakdown.items():
            if dim != dimension:
                continue
            total, rate = _weighted(values)
            rows.append(
                {"key": key, "label": labels.get(key, f"Other ({key})"), "impressions": total, "impressions_ctr": rate}
            )
        grand = sum(row["impressions"] for row in rows)
        for row in rows:
            row["share"] = round(row["impressions"] * 100.0 / grand, 1) if grand else 0.0
        rows.sort(key=lambda row: -row["impressions"])
        out["traffic_sources" if dimension == YouTubeVideoReachBreakdown.Dimension.TRAFFIC_SOURCE else "devices"] = rows
    return out


def _iso_date(value) -> str | None:
    return value.isoformat() if value else None


def _iso_time(value) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def reach_api(pp, *, now: datetime | None = None) -> dict:
    """:func:`reach_context` with ISO dates, for the REST API and MCP."""
    ctx = reach_context(pp, now=now)
    return {
        "state": ctx["state"],
        "message": ctx["message"],
        "error": ctx["error"],
        "impressions": ctx["impressions"],
        "impressions_ctr": ctx["impressions_ctr"],
        "first_date": _iso_date(ctx["first_date"]),
        "last_date": _iso_date(ctx["last_date"]),
        "data_through": _iso_date(ctx["data_through"]),
        "waiting_since": _iso_time(ctx["waiting_since"]),
        "expected_by": _iso_time(ctx["expected_by"]),
        "daily": [{**row, "date": row["date"].isoformat()} for row in ctx["daily"]],
        "traffic_sources": ctx["traffic_sources"],
        "devices": ctx["devices"],
        "latency_note": ctx["latency_note"],
    }


def drawer_reach(pp, *, now: datetime | None = None) -> dict:
    """:func:`reach_context` plus the sparkline series the templates draw."""
    ctx = reach_context(pp, now=now)
    daily = ctx["daily"]
    ctx["daily_impressions"] = [row["impressions"] for row in daily]
    ctx["daily_ctr_percent"] = [
        None if row["impressions_ctr"] is None else row["impressions_ctr"] * 100.0 for row in daily
    ]
    ctx["daily_first"] = daily[0]["date"] if daily else None
    ctx["daily_last"] = daily[-1]["date"] if daily else None
    ctx["daily_peak"] = max((row["impressions"] or 0 for row in daily), default=0)
    return ctx


# ---------------------------------------------------------------------------
# Retention (called from apps.social_accounts.youtube_compliance)
# ---------------------------------------------------------------------------


def delete_expired(account, *, now: datetime, cutoff: datetime, history_start: date) -> None:
    """Drop reach copies the YouTube data policy no longer lets us keep.

    - Dated history older than ``history_start`` (the same 180 days as the
      other per-day statistics).
    - Everything a job hasn't refreshed by ``cutoff`` (29 days): a channel
      whose reach sync has stopped working loses its copies, like a read-back
      snapshot that is no longer refreshed.
    - Ledger rows well past the reports' 60-day availability.

    Rows also go with their post (deleted or missing video) and with the
    account (FK cascades).
    """
    YouTubeVideoReachDay.objects.filter(social_account=account, date__lt=history_start).delete()
    YouTubeVideoReachBreakdown.objects.filter(social_account=account, date__lt=history_start).delete()
    for job in YouTubeReportingJob.objects.filter(social_account=account):
        if (job.last_success_at or job.created_at) <= cutoff:
            model = YouTubeVideoReachBreakdown if job.report_type_id == REACH_COMBINED_REPORT else YouTubeVideoReachDay
            model.objects.filter(social_account=account).delete()
    YouTubeReportingReport.objects.filter(
        job__social_account=account, create_time__lt=now - timedelta(days=LEDGER_DAYS)
    ).delete()
