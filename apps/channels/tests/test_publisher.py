"""Publisher changes for the channel page: paused channels and permalinks."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.publisher.engine import PublishEngine

pytestmark = pytest.mark.django_db


def _due_ids():
    return {pp.id for pp in PublishEngine()._get_due_platform_posts()}


class TestPausedChannels:
    def test_paused_channel_posts_are_not_due(self, make_account, make_pp):
        past = timezone.now() - timedelta(minutes=5)
        live, paused = make_account(), make_account(publishing_paused=True)
        live_pp = make_pp(live, scheduled_at=past)
        paused_pp = make_pp(paused, scheduled_at=past)

        assert _due_ids() == {live_pp.id}

        paused_pp.refresh_from_db()
        assert paused_pp.status == PlatformPost.Status.SCHEDULED
        assert paused_pp.retry_count == 0

    def test_resumed_channel_posts_become_due(self, make_account, make_pp):
        acct = make_account(publishing_paused=True)
        pp = make_pp(acct, scheduled_at=timezone.now() - timedelta(minutes=1))
        assert pp.id not in _due_ids()
        acct.publishing_paused = False
        acct.save()
        assert pp.id in _due_ids()

    def test_retries_skip_paused_channels(self, make_account, make_pp):
        acct = make_account(publishing_paused=True)
        pp = make_pp(
            acct,
            scheduled_at=timezone.now() - timedelta(minutes=10),
            retry_count=1,
            next_retry_at=timezone.now() - timedelta(seconds=1),
        )
        with patch.object(PublishEngine, "_publish_platform_post") as publish:
            PublishEngine()._process_retries()
        publish.assert_not_called()
        pp.refresh_from_db()
        assert pp.status == PlatformPost.Status.SCHEDULED

    def test_skip_is_logged(self, make_account, make_pp, caplog):
        import apps.publisher.engine as engine

        engine._last_paused_skip_count = 0
        acct = make_account(publishing_paused=True)
        make_pp(acct, scheduled_at=timezone.now() - timedelta(minutes=1))
        with caplog.at_level("INFO", logger="apps.publisher.engine"):
            _due_ids()
        assert "Holding 1 due post(s) on paused channels" in caplog.text
        engine._last_paused_skip_count = 0


class TestPermalink:
    def test_publish_result_url_is_saved(self, make_account, make_pp):
        acct = make_account()
        pp = make_pp(acct, status=PlatformPost.Status.PUBLISHING, scheduled_at=timezone.now())
        result = {
            "success": True,
            "platform_post_id": "123",
            "url": "https://www.instagram.com/p/xyz/",
            "response": {},
            "async_publish": False,
        }
        with patch.object(PublishEngine, "_dispatch_to_provider", return_value=result):
            PublishEngine()._publish_platform_post(pp)
        pp.refresh_from_db()
        assert pp.status == PlatformPost.Status.PUBLISHED
        assert pp.permalink == "https://www.instagram.com/p/xyz/"

    def test_missing_url_keeps_permalink_blank(self, make_account, make_pp):
        acct = make_account()
        pp = make_pp(acct, status=PlatformPost.Status.PUBLISHING, scheduled_at=timezone.now())
        result = {"success": True, "platform_post_id": "123", "url": None, "response": {}, "async_publish": False}
        with patch.object(PublishEngine, "_dispatch_to_provider", return_value=result):
            PublishEngine()._publish_platform_post(pp)
        pp.refresh_from_db()
        assert pp.permalink == ""
