"""The recurring sync tolerates failures and skips disconnected accounts."""

from unittest.mock import patch

import pytest

from apps.business_profiles import services, tasks
from apps.social_accounts.models import SocialAccount

from .conftest import make_location

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _no_pause():
    with patch.object(tasks, "SYNC_PAUSE_SECONDS", 0):
        yield


def test_one_failure_does_not_stop_the_rest(fake_google, make_account):
    fake_google.add(make_location("locations/1"))
    fake_google.add(make_location("locations/2"))
    fake_google.fail("GET", "locations/1", 500)
    broken = make_account("locations/1", name="Broken")
    healthy = make_account("locations/2", name="Healthy")

    counts = tasks.sync_all_locations()

    assert counts == {"synced": 1, "failed": 1}
    assert services.get_snapshot(healthy).last_synced_at is not None
    assert "having trouble" in services.get_snapshot(broken).sync_error


def test_unexpected_exceptions_are_contained(fake_google, make_account):
    fake_google.add(make_location("locations/1"))
    make_account("locations/1")

    with patch.object(tasks, "sync_location", side_effect=RuntimeError("boom")):
        assert tasks.sync_all_locations() == {"synced": 0, "failed": 1}


def test_skips_disconnected_and_non_location_accounts(fake_google, make_account):
    fake_google.add(make_location("locations/1"))
    make_account("locations/1", connection_status=SocialAccount.ConnectionStatus.DISCONNECTED)
    make_account("accounts/7", name="Account level")

    assert tasks.sync_all_locations() == {"synced": 0, "failed": 0}
    assert fake_google.requests == []


def test_task_is_registered_on_migrate():
    from background_task.models import Task

    Task.objects.filter(verbose_name="sync_all_business_profiles").delete()
    from django.apps import apps

    apps.get_app_config("business_profiles")._register_tasks(sender=None)

    task = Task.objects.get(verbose_name="sync_all_business_profiles")
    assert task.repeat == tasks.SYNC_INTERVAL_SECONDS
