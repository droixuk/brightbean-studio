"""Migration ``analytics.0008_youtube_reach_reports`` (DROIX): applies over existing data and rolls back."""

from __future__ import annotations

import functools

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

APP = "analytics"
BEFORE = "0007_youtube_readback"
TABLES = {
    "analytics_youtube_reporting_job",
    "analytics_youtube_reporting_report",
    "analytics_youtube_video_reach_day",
    "analytics_youtube_video_reach_breakdown",
}


@functools.cache
def _head() -> str:
    return MigrationExecutor(connection).loader.graph.leaf_nodes(APP)[0][1]


def _migrate(target: str) -> None:
    MigrationExecutor(connection).migrate([(APP, target)])


def _tables() -> set[str]:
    return set(connection.introspection.table_names())


@pytest.fixture
def restore_migrations():
    yield
    _migrate(_head())


@pytest.mark.django_db(transaction=True)
def test_applies_over_existing_reports_and_rolls_back(restore_migrations):
    from apps.accounts.models import User
    from apps.analytics.models import YouTubeReportingJob, YouTubeVideoReport
    from apps.composer.models import PlatformPost, Post
    from apps.organizations.models import Organization
    from apps.social_accounts.models import SocialAccount
    from apps.workspaces.models import Workspace

    assert _head() == "0008_youtube_reach_reports"
    user = User.objects.create_user(email="mig@example.com", password="pw", tos_accepted_at=timezone.now())
    workspace = Workspace.objects.create(organization=Organization.objects.create(name="Org"), name="WS")
    account = SocialAccount.objects.create(
        workspace=workspace, platform="youtube", account_platform_id="UC1", connection_status="connected"
    )
    pp = PlatformPost.objects.create(
        post=Post.objects.create(workspace=workspace, author=user, caption="c"),
        social_account=account,
        status=PlatformPost.Status.PUBLISHED,
        platform_post_id="vid1",
    )
    YouTubeVideoReport.objects.create(platform_post=pp, video_id="vid1", data={"totals": {"views": 1.0}})

    _migrate(BEFORE)
    assert not (TABLES & _tables())
    assert YouTubeVideoReport.objects.count() == 1

    _migrate(_head())
    assert _tables() >= TABLES
    assert YouTubeVideoReport.objects.count() == 1
    YouTubeReportingJob.objects.create(social_account=account, report_type_id="channel_reach_basic_a1", job_id="j1")
    # One job per channel per report type, enforced by the database.
    with pytest.raises(IntegrityError), transaction.atomic():
        YouTubeReportingJob.objects.create(social_account=account, report_type_id="channel_reach_basic_a1", job_id="j2")

    # Rolling back with rows present drops the new tables cleanly.
    _migrate(BEFORE)
    assert not (TABLES & _tables())
