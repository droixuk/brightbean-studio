"""Channel services: alerts, free slots, weekly goal, copy schedule, profile URL."""

import zoneinfo
from datetime import date, datetime, time, timedelta

import pytest
from django.utils import timezone

from apps.calendar.models import PostingSlot
from apps.channels import services
from apps.composer.models import PlatformPost

LONDON = zoneinfo.ZoneInfo("Europe/London")


def _keys(alerts):
    return [a["key"] for a in alerts]


@pytest.mark.django_db
class TestAlerts:
    def test_healthy_channel_with_posts_has_no_alerts(self, account):
        counts = {"failed": 0, "approval": 0}
        assert services.channel_alerts(account, counts=counts, scheduled_next_week=3) == []

    def test_empty_week(self, account):
        assert _keys(services.channel_alerts(account, counts={}, scheduled_next_week=0)) == ["empty_week"]

    def test_reconnect_beats_token_expiry_and_hides_empty_week(self, make_account):
        acct = make_account(connection_status="error", token_expires_at=timezone.now() + timedelta(days=1))
        keys = _keys(services.channel_alerts(acct, counts={}, scheduled_next_week=0))
        assert keys == ["reconnect"]

    def test_token_expiring(self, make_account):
        # No refresh token: nothing will renew it, so the user must reconnect.
        acct = make_account(token_expires_at=timezone.now() + timedelta(days=2))
        assert "token_expiring" in _keys(services.channel_alerts(acct, counts={}, scheduled_next_week=1))

    def test_short_lived_token_with_refresh_token_is_fine(self, make_account):
        # Google access tokens last an hour and are refreshed automatically
        # (seen live: a freshly connected Google listing showed this alert).
        acct = make_account(
            platform="google_business",
            token_expires_at=timezone.now() + timedelta(minutes=50),
            oauth_refresh_token="refresh",
        )
        assert "token_expiring" not in _keys(services.channel_alerts(acct, counts={}, scheduled_next_week=1))

    def test_failed_refresh_still_warns(self, make_account):
        acct = make_account(connection_status="token_expiring", oauth_refresh_token="refresh")
        assert "token_expiring" in _keys(services.channel_alerts(acct, counts={}, scheduled_next_week=1))

    def test_paused_failed_and_approval(self, make_account):
        acct = make_account(publishing_paused=True)
        alerts = services.channel_alerts(acct, counts={"failed": 2, "approval": 1}, scheduled_next_week=1)
        assert _keys(alerts) == ["paused", "failed", "approval"]
        assert alerts[1]["title"] == "2 posts failed to publish"
        assert alerts[2]["title"] == "1 post waiting for approval"

    def test_tiktok_audit_note_is_data_driven(self, make_account, make_pp):
        tiktok = make_account(platform="tiktok")
        assert "tiktok_audit" not in _keys(services.channel_alerts(tiktok, counts={}, scheduled_next_week=1))
        make_pp(
            tiktok,
            status=PlatformPost.Status.FAILED,
            publish_error="TikTok rejected the post: The TikTok app has not passed TikTok's content-posting audit yet.",
        )
        assert "tiktok_audit" in _keys(services.channel_alerts(tiktok, counts={}, scheduled_next_week=1))

    def test_status_counts(self, account, make_pp):
        make_pp(account, status=PlatformPost.Status.FAILED)
        make_pp(account, status=PlatformPost.Status.PENDING_CLIENT)
        make_pp(account, status=PlatformPost.Status.CHANGES_REQUESTED)
        make_pp(account, status=PlatformPost.Status.DRAFT)
        assert services.status_counts(account) == {"upcoming": 0, "approval": 2, "drafts": 1, "failed": 1}


class TestFreeSlots:
    def _slot(self, day, hh, mm=0, active=True):
        return PostingSlot(day_of_week=day, time=time(hh, mm), is_active=active)

    def test_future_untaken_active_slots(self):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=LONDON)  # a Tuesday
        dates = [date(2026, 12, 1), date(2026, 12, 2)]
        slots = [
            self._slot(1, 9),  # Tue 09:00 - past
            self._slot(1, 15),  # Tue 15:00 - free
            self._slot(1, 18),  # Tue 18:00 - taken
            self._slot(2, 10, active=False),  # Wed inactive
            self._slot(2, 11, 30),  # Wed 11:30 - free
        ]
        taken = [datetime(2026, 12, 1, 18, 0, 30, tzinfo=LONDON).astimezone(zoneinfo.ZoneInfo("UTC"))]
        out = services.free_slots(slots, taken, dates=dates, tz=LONDON, now=now)
        assert [(s["compose_date"], s["compose_time"]) for s in out] == [
            ("2026-12-01", "15:00"),
            ("2026-12-02", "11:30"),
        ]

    def test_workspace_timezone_is_used_for_dst(self):
        tz = zoneinfo.ZoneInfo("America/New_York")
        now = datetime(2026, 7, 1, 0, 0, tzinfo=zoneinfo.ZoneInfo("UTC"))
        out = services.free_slots([self._slot(2, 9)], [], dates=[date(2026, 7, 1)], tz=tz, now=now)
        assert out[0]["compose_time"] == "09:00"
        assert out[0]["at"].utcoffset() == timedelta(hours=-4)

    @pytest.mark.django_db
    def test_upcoming_days_mixes_posts_and_slots(self, account, make_pp):
        tz = services.workspace_tz(account)
        now = timezone.now()
        tomorrow = (now.astimezone(tz) + timedelta(days=1)).date()
        PostingSlot.objects.create(social_account=account, day_of_week=tomorrow.weekday(), time=time(9, 0))
        PostingSlot.objects.create(social_account=account, day_of_week=tomorrow.weekday(), time=time(17, 0))
        make_pp(account, scheduled_at=datetime.combine(tomorrow, time(17, 0), tzinfo=tz))
        days = services.upcoming_days(account, tz=tz, now=now)
        assert len(days) == 7
        day = next(d for d in days if d["date"] == tomorrow)
        assert [(i["kind"], i["at"].strftime("%H:%M")) for i in day["items"]] == [("slot", "09:00"), ("post", "17:00")]


@pytest.mark.django_db
class TestWeekProgress:
    def test_counts_published_and_scheduled_this_week(self, make_account, make_pp):
        acct = make_account(weekly_post_goal=3)
        tz = services.workspace_tz(acct)
        now = datetime(2026, 12, 2, 12, 0, tzinfo=tz)  # Wednesday
        published = make_pp(acct, status=PlatformPost.Status.PUBLISHED)
        published.published_at = datetime(2026, 11, 30, 9, 0, tzinfo=tz)  # Monday, this week
        published.save()
        old = make_pp(acct, status=PlatformPost.Status.PUBLISHED)
        old.published_at = datetime(2026, 11, 29, 23, 0, tzinfo=tz)  # last Sunday
        old.save()
        make_pp(acct, scheduled_at=datetime(2026, 12, 6, 20, 0, tzinfo=tz))  # Sunday, this week
        make_pp(acct, scheduled_at=datetime(2026, 12, 7, 9, 0, tzinfo=tz))  # next week

        week = services.week_progress(acct, tz=tz, now=now)
        assert (week["published"], week["scheduled"], week["total"], week["goal"]) == (1, 1, 2, 3)
        assert week["percent"] == 67
        assert week["met"] is False

    def test_no_goal(self, account):
        week = services.week_progress(account, tz=services.workspace_tz(account), now=timezone.now())
        assert week["goal"] == 0 and week["percent"] == 0 and week["met"] is False


@pytest.mark.django_db
class TestRecentPosts:
    def _published(self, make_pp, account, hours_ago, reach):
        from apps.analytics.models import PostInsightsSnapshot

        pp = make_pp(account, status=PlatformPost.Status.PUBLISHED)
        pp.published_at = timezone.now() - timedelta(hours=hours_ago)
        pp.save()
        if reach is not None:
            PostInsightsSnapshot.objects.create(
                platform_post=pp, metric_key="reach", date=timezone.now().date(), value=reach
            )
        return pp

    def test_newest_first_with_best_starred(self, account, make_pp):
        older = self._published(make_pp, account, 5, 900)
        newer = self._published(make_pp, account, 1, 100)
        recent = services.recent_posts(account, with_metrics=True)
        assert [r["pp"].id for r in recent["rows"]] == [newer.id, older.id]
        assert [r["is_best"] for r in recent["rows"]] == [False, True]
        assert recent["rows"][1]["stats"][0] == {"label": "Reach", "value": 900}

    def test_no_metrics_without_permission(self, account, make_pp):
        self._published(make_pp, account, 1, 100)
        recent = services.recent_posts(account, with_metrics=False)
        assert recent["rows"][0]["stats"] == [] and recent["rows"][0]["is_best"] is False


@pytest.mark.django_db
class TestGbpSummary:
    def test_reads_snapshot_without_creating_one(self, make_account):
        from apps.business_profiles.models import LocationSnapshot

        gbp = make_account(platform="google_business", account_platform_id="locations/1")
        tz = services.workspace_tz(gbp)
        assert services.gbp_summary(gbp, tz=tz, now=timezone.now()) == {"synced": False}
        assert not LocationSnapshot.objects.exists()

        days = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
        LocationSnapshot.objects.create(
            workspace_id=gbp.workspace_id,
            social_account=gbp,
            location={
                "title": "DROIX Store",
                "regularHours": {
                    "periods": [
                        {"openDay": d, "openTime": {"hours": 9}, "closeDay": d, "closeTime": {"hours": 17}}
                        for d in days
                    ]
                },
                "openInfo": {"status": "OPEN"},
            },
        )
        noon = datetime(2026, 12, 2, 12, 0, tzinfo=tz)
        summary = services.gbp_summary(gbp, tz=tz, now=noon)
        assert summary["open_now"] is True
        assert summary["today"] == "09:00-17:00"
        late = services.gbp_summary(gbp, tz=tz, now=datetime(2026, 12, 2, 20, 0, tzinfo=tz))
        assert late["open_now"] is False

    def test_not_a_location(self, account):
        assert services.gbp_summary(account, tz=LONDON, now=timezone.now()) is None


@pytest.mark.django_db
class TestCopySchedule:
    def test_refuses_same_or_other_workspace(self, make_account, other_workspace):
        a = make_account()
        with pytest.raises(ValueError):
            services.copy_schedule(a, a)
        with pytest.raises(ValueError):
            services.copy_schedule(make_account(ws=other_workspace), a)


class TestProfileUrl:
    @pytest.mark.parametrize(
        ("platform", "handle", "native", "expected"),
        [
            ("instagram", "@droix", "1", "https://www.instagram.com/droix/"),
            ("tiktok", "droix", "1", "https://www.tiktok.com/@droix"),
            ("youtube", "", "UC123", "https://www.youtube.com/channel/UC123"),
            ("youtube", "@droix", "UC123", "https://www.youtube.com/@droix"),
            ("facebook", "", "998", "https://www.facebook.com/998"),
            ("linkedin_company", "", "urn:li:organization:5", ""),
            ("google_business", "", "locations/1", ""),
            ("reddit", "r/DroiX", "t5_1", "https://www.reddit.com/r/DroiX/"),
            ("reddit", "", "t5_1", ""),
        ],
    )
    def test_derived(self, platform, handle, native, expected):
        from apps.social_accounts.models import SocialAccount

        acct = SocialAccount(platform=platform, account_handle=handle, account_platform_id=native)
        assert services.profile_url(acct) == expected

    def test_insight_wins(self):
        from apps.social_accounts.models import SocialAccount

        acct = SocialAccount(platform="instagram", account_handle="x")
        assert services.profile_url(acct, {"profile_url": "https://example.com/x"}) == "https://example.com/x"
