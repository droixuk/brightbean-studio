"""Composer settings for Google Business Profile posts (type, button, event, offer)."""

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.google_business import (
    google_business_summary,
    merge_google_business_extra,
    parse_google_business_extra,
)
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

ACC = "acc-1"


def _form(**fields):
    return {f"gbp_{name}_{ACC}": value for name, value in fields.items()}


EVENT_FIELDS = {
    "event_title": "Launch party",
    "start_date": "2026-12-05",
    "start_time": "18:00",
    "end_date": "2026-12-05",
    "end_time": "21:00",
}


class ParseTests(SimpleTestCase):
    def test_update_defaults_and_keeps_only_its_keys(self):
        extra, errors = parse_google_business_extra(_form(event_title="ignored", start_date="2026-01-01"), ACC)

        self.assertEqual(errors, [])
        self.assertEqual(extra, {"topic_type": "STANDARD"})

    def test_update_with_button(self):
        extra, errors = parse_google_business_extra(
            _form(topic_type="STANDARD", cta_type="ORDER", cta_url="https://droix.ai/shop"), ACC
        )

        self.assertEqual(errors, [])
        self.assertEqual(extra, {"topic_type": "STANDARD", "cta_type": "ORDER", "cta_url": "https://droix.ai/shop"})

    def test_call_button_needs_no_url_and_stores_none(self):
        extra, errors = parse_google_business_extra(_form(cta_type="CALL", cta_url="https://x.example"), ACC)

        self.assertEqual(errors, [])
        self.assertEqual(extra, {"topic_type": "STANDARD", "cta_type": "CALL"})

    def test_button_url_is_required_and_must_be_http(self):
        _, missing = parse_google_business_extra(_form(cta_type="BOOK"), ACC)
        _, bad = parse_google_business_extra(_form(cta_type="BOOK", cta_url="javascript:alert(1)"), ACC)

        self.assertTrue(missing)
        self.assertTrue(bad)

    def test_unknown_values_are_refused(self):
        _, bad_type = parse_google_business_extra(_form(topic_type="ALERT"), ACC)
        _, bad_cta = parse_google_business_extra(_form(cta_type="GET_OFFER", cta_url="https://x.example"), ACC)

        self.assertTrue(bad_type)
        self.assertTrue(bad_cta)

    def test_event(self):
        extra, errors = parse_google_business_extra(_form(topic_type="EVENT", **EVENT_FIELDS), ACC)

        self.assertEqual(errors, [])
        self.assertEqual(
            extra,
            {
                "topic_type": "EVENT",
                "event_title": "Launch party",
                "event_start_date": "2026-12-05",
                "event_start_time": "18:00",
                "event_end_date": "2026-12-05",
                "event_end_time": "21:00",
            },
        )

    def test_event_needs_title_and_dates(self):
        _, errors = parse_google_business_extra(_form(topic_type="EVENT"), ACC)

        self.assertEqual(len(errors), 2)

    def test_event_must_end_after_it_starts(self):
        fields = {**EVENT_FIELDS, "end_time": "17:00"}

        extra, errors = parse_google_business_extra(_form(topic_type="EVENT", **fields), ACC)

        self.assertEqual(len(errors), 1)
        self.assertIn("end after", errors[0])
        self.assertNotIn("event_start_date", extra)

    def test_same_day_without_times_is_valid(self):
        _, errors = parse_google_business_extra(
            _form(topic_type="OFFER", event_title="Deal", start_date="2026-12-05", end_date="2026-12-05"), ACC
        )

        self.assertEqual(errors, [])

    def test_malformed_dates_and_times(self):
        _, errors = parse_google_business_extra(
            _form(topic_type="EVENT", event_title="X", start_date="05/12/2026", end_date="2026-12-06", end_time="9pm"),
            ACC,
        )

        self.assertTrue(any("YYYY-MM-DD" in e for e in errors))
        self.assertTrue(any("HH:MM" in e for e in errors))

    def test_offer_drops_the_button_and_validates_its_link(self):
        extra, errors = parse_google_business_extra(
            _form(
                topic_type="OFFER",
                **EVENT_FIELDS,
                offer_coupon_code="DROIX10",
                offer_redeem_url="https://droix.ai/offer",
                offer_terms="One per customer",
                cta_type="BOOK",
                cta_url="https://x.example",
            ),
            ACC,
        )

        self.assertEqual(errors, [])
        self.assertNotIn("cta_type", extra)
        self.assertEqual(extra["offer_coupon_code"], "DROIX10")
        self.assertEqual(extra["offer_redeem_url"], "https://droix.ai/offer")
        self.assertEqual(extra["offer_terms"], "One per customer")

        _, bad = parse_google_business_extra(_form(topic_type="OFFER", **EVENT_FIELDS, offer_redeem_url="nope"), ACC)
        self.assertTrue(bad)

    def test_title_length_limit(self):
        _, errors = parse_google_business_extra(
            _form(topic_type="EVENT", **{**EVENT_FIELDS, "event_title": "x" * 59}), ACC
        )

        self.assertTrue(errors)

    def test_merge_replaces_owned_keys_and_keeps_others(self):
        merged = merge_google_business_extra(
            {"language_code": "de", "cta_type": "BOOK", "event": {"title": "old"}}, {"topic_type": "STANDARD"}
        )

        self.assertEqual(merged, {"language_code": "de", "topic_type": "STANDARD"})

    def test_summary(self):
        self.assertEqual(google_business_summary({"topic_type": "STANDARD"}), "")
        self.assertEqual(
            google_business_summary(
                {"topic_type": "EVENT", "event_start_date": "2026-12-05", "event_end_date": "2026-12-07"}
            ),
            "Event · 5 Dec – 7 Dec",
        )
        self.assertEqual(google_business_summary({"topic_type": "OFFER"}), "Offer")


class ComposerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com", password="testpass123", tos_accepted_at=timezone.now()
        )
        self.org = Organization.objects.create(name="Test Org")
        self.workspace = Workspace.objects.create(organization=self.org, name="WS")
        OrgMembership.objects.create(user=self.user, organization=self.org, org_role=OrgMembership.OrgRole.OWNER)
        WorkspaceMembership.objects.create(
            user=self.user, workspace=self.workspace, workspace_role=WorkspaceMembership.WorkspaceRole.OWNER
        )
        self.client.force_login(self.user)
        self.gbp = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="google_business",
            account_platform_id="locations/456",
            account_name="DROIX Shop",
            connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        )
        self.post = Post.objects.create(workspace=self.workspace, author=self.user, caption="hello")
        self.pp = PlatformPost.objects.create(post=self.post, social_account=self.gbp, status=PlatformPost.Status.DRAFT)
        self.save_url = reverse(
            "composer:save_post_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id}
        )

    def _payload(self, with_panel=True, **fields):
        acc = str(self.gbp.id)
        payload = {
            "action": "save_draft",
            "title": "",
            "caption": "hello",
            "tags": "",
            "selected_accounts": acc,
        }
        if with_panel:
            payload[f"gbp_panel_{acc}"] = "1"
        payload.update({f"gbp_{name}_{acc}": value for name, value in fields.items()})
        return payload

    def test_field_config_declares_the_gbp_fields(self):
        self.assertEqual(self.gbp.field_config["advanced_fields"], ["topic_type", "call_to_action", "event", "offer"])

    def test_compose_page_renders_the_gbp_panel(self):
        response = self.client.get(
            reverse("composer:compose_edit", kwargs={"workspace_id": self.workspace.id, "post_id": self.post.id})
        )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for name in ("gbp_panel_", "gbp_topic_type_", "gbp_cta_type_", "gbp_event_title_", "gbp_offer_coupon_code_"):
            self.assertIn(name, html)

    def test_event_round_trips_into_platform_extra(self):
        response = self.client.post(
            self.save_url,
            data=self._payload(topic_type="EVENT", cta_type="BOOK", cta_url="https://droix.ai", **EVENT_FIELDS),
        )

        self.assertIn(response.status_code, (200, 204, 302))
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra["topic_type"], "EVENT")
        self.assertEqual(self.pp.platform_extra["event_title"], "Launch party")
        self.assertEqual(self.pp.platform_extra["cta_url"], "https://droix.ai")

    def test_invalid_panel_is_refused_and_nothing_saved(self):
        self.pp.platform_extra = {"topic_type": "STANDARD"}
        self.pp.save(update_fields=["platform_extra"])

        response = self.client.post(self.save_url, data=self._payload(topic_type="EVENT", event_title="No dates"))

        self.assertEqual(response.status_code, 400)
        errors = response.json()["errors"]["google_business"]
        self.assertTrue(any("start and end dates" in e for e in errors))
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra, {"topic_type": "STANDARD"})

    def test_save_without_the_panel_keeps_existing_settings(self):
        self.pp.platform_extra = {"topic_type": "OFFER", "event_title": "Deal"}
        self.pp.save(update_fields=["platform_extra"])

        response = self.client.post(self.save_url, data=self._payload(with_panel=False))

        self.assertIn(response.status_code, (200, 204, 302))
        self.pp.refresh_from_db()
        self.assertEqual(self.pp.platform_extra, {"topic_type": "OFFER", "event_title": "Deal"})

    def test_preview_shows_the_type_and_dates(self):
        response = self.client.post(
            reverse("composer:preview", kwargs={"workspace_id": self.workspace.id}),
            data=self._payload(topic_type="OFFER", **{**EVENT_FIELDS, "end_date": "2026-12-07"}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Offer · 5 Dec – 7 Dec")
