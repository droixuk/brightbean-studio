"""Service layer: sync, patch building, the one-patch write path, accept/keep."""

import json
from datetime import date, timedelta

import pytest
from django.utils import timezone

from apps.business_profiles import services
from apps.business_profiles.models import ProfileChange

from .conftest import make_location

pytestmark = pytest.mark.django_db


def _body(request):
    return json.loads(request.content)


class TestSync:
    def test_sync_stores_location_diff_attributes_and_metadata(self, fake_google, make_account):
        fake_google.add(make_location(), google_version=make_location(websiteUri="https://google.example"))
        fake_google.attribute_metadata = [{"parent": "attributes/has_wifi", "valueType": "BOOL"}]
        account = make_account()

        snapshot = services.sync_location(account)

        assert snapshot.location["title"] == "DROIX Store"
        assert snapshot.diff_mask == ["websiteUri"]
        assert snapshot.google_location["websiteUri"] == "https://google.example"
        assert snapshot.more_hours_types == [{"hoursTypeId": "DELIVERY", "displayName": "Delivery"}]
        assert snapshot.attribute_metadata == [{"parent": "attributes/has_wifi", "valueType": "BOOL"}]
        assert snapshot.last_synced_at is not None
        assert snapshot.sync_error == ""

    def test_metadata_is_not_refetched_while_fresh(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account()
        services.sync_location(account)
        fake_google.requests.clear()

        services.sync_location(account)

        paths = [r.url.path for r in fake_google.requests]
        assert not any(p.endswith("/attributes") and "locations" not in p for p in paths)
        assert not any("categories" in p for p in paths)

    def test_sync_failure_is_recorded(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.fail("GET", "locations/1", 404)
        account = make_account()

        with pytest.raises(services.BusinessProfileError):
            services.sync_location(account)

        assert "could not find" in services.get_snapshot(account).sync_error

    def test_401_refreshes_the_token_once_and_retries(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.fail("GET", "locations/1", 401, {"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        account = make_account()

        services.sync_location(account)

        account.refresh_from_db()
        assert fake_google.refreshes == 1
        assert account.oauth_access_token == "fresh-1"
        location_gets = [r for r in fake_google.requests if r.url.path.endswith("/locations/1")]
        assert location_gets[-1].headers["Authorization"] == "Bearer fresh-1"

    def test_expiring_token_is_refreshed_before_calling(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account(token_expires_at=timezone.now() + timedelta(minutes=1))

        services.sync_location(account)

        assert fake_google.refreshes == 1

    def test_non_location_account_is_refused(self, fake_google, make_account):
        account = make_account(location_id="accounts/9")
        with pytest.raises(services.ProfileUpdateError):
            services.sync_location(account)


class TestApplyLocationChanges:
    def test_validates_then_writes_all_fields_in_one_patch(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account()

        change = services.apply_location_changes(
            account,
            None,
            {"websiteUri": "https://new.example", "profile": {"description": "New"}, "title": "DROIX Store"},
            kind=ProfileChange.Kind.INFO,
        )

        validate, real = fake_google.patches(validate_only=True), fake_google.patches(validate_only=False)
        assert len(validate) == 1 and len(real) == 1
        # "title" did not change, so it is not sent.
        assert real[0].url.params["updateMask"] == "profile,websiteUri"
        assert _body(real[0]) == {"profile": {"description": "New"}, "websiteUri": "https://new.example"}
        assert change.status == ProfileChange.Status.ACCEPTED
        assert change.fields == ["profile", "websiteUri"]
        assert change.before["websiteUri"] == "https://droix.ai"
        assert services.get_snapshot(account).location["websiteUri"] == "https://new.example"

    def test_moderated_edit_stays_pending_then_settles(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.moderate = True
        account = make_account()

        change = services.apply_location_changes(
            account, None, {"websiteUri": "https://new.example"}, kind=ProfileChange.Kind.INFO
        )
        assert change.status == ProfileChange.Status.PENDING

        # Google approves: nothing pending any more, our value is live.
        fake_google.pending["locations/1"].clear()
        services.sync_location(account)
        change.refresh_from_db()
        assert change.status == ProfileChange.Status.ACCEPTED

    def test_rejected_edit_is_marked(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.moderate = True
        account = make_account()
        change = services.apply_location_changes(
            account, None, {"websiteUri": "https://new.example"}, kind=ProfileChange.Kind.INFO
        )

        # Google rejects: the pending edit disappears and the old value is back.
        fake_google.pending["locations/1"].clear()
        fake_google.locations["locations/1"]["websiteUri"] = "https://droix.ai"
        services.sync_location(account)
        change.refresh_from_db()
        assert change.status == ProfileChange.Status.REJECTED

    def test_newer_edit_supersedes_pending_one(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.moderate = True
        account = make_account()
        first = services.apply_location_changes(account, None, {"websiteUri": "https://a.example"}, kind="info")
        services.apply_location_changes(account, None, {"websiteUri": "https://b.example"}, kind="info")
        first.refresh_from_db()
        assert first.status == ProfileChange.Status.SUPERSEDED

    def test_no_op_sends_nothing(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account()
        services.sync_location(account)
        fake_google.requests.clear()

        assert services.apply_location_changes(account, None, {"title": "DROIX Store"}, kind="info") is None
        assert fake_google.patches() == []

    def test_validation_failure_logs_error_and_skips_real_write(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account()
        services.sync_location(account)
        fake_google.fail(
            "PATCH",
            "locations/1",
            400,
            {
                "error": {
                    "code": 400,
                    "details": [{"fieldViolations": [{"field": "website_uri", "description": "Bad"}]}],
                }
            },
        )

        with pytest.raises(services.ProfileUpdateError, match="website_uri: Bad"):
            services.apply_location_changes(account, None, {"websiteUri": "https://x.example"}, kind="info")

        assert fake_google.patches(validate_only=False) == []
        change = ProfileChange.objects.get()
        assert change.status == ProfileChange.Status.ERROR
        assert "website_uri" in change.message

    def test_edit_budget(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account()
        for _ in range(services.EDITS_PER_MINUTE):
            ProfileChange.objects.create(
                workspace=account.workspace, social_account=account, kind="info", status="accepted"
            )

        with pytest.raises(services.ProfileUpdateError, match="10 edits per minute"):
            services.apply_location_changes(account, None, {"websiteUri": "https://x.example"}, kind="info")
        assert fake_google.patches() == []

    def test_unknown_fields_are_refused(self, fake_google, make_account):
        fake_google.add(make_location())
        with pytest.raises(services.ProfileUpdateError):
            services.apply_location_changes(make_account(), None, {"metadata": {}}, kind="info")


class TestBuilders:
    def test_hours_changes(self):
        location = make_location()
        days = [{"day": "MONDAY", "closed": False, "ranges": [{"open": "08:00", "close": "12:00"}]}]
        changes = services.build_hours_changes(
            location,
            regular_days=days,
            more_hours=[{"hoursTypeId": "DELIVERY", "days": days}],
            open_status="CLOSED_TEMPORARILY",
            valid_more_hours_types={"DELIVERY"},
        )
        assert changes["regularHours"]["periods"][0]["openTime"] == {"hours": 8}
        assert changes["moreHours"][0]["hoursTypeId"] == "DELIVERY"
        # canReopen is read-only and must not be written back.
        assert changes["openInfo"] == {"status": "CLOSED_TEMPORARILY"}

    def test_hours_changes_refuse_bad_status(self):
        with pytest.raises(services.ProfileUpdateError):
            services.build_hours_changes(make_location(), regular_days=[], more_hours=None, open_status="MAYBE")

    def test_empty_more_hours_clears_the_field(self):
        changes = services.build_hours_changes(make_location(), regular_days=[], more_hours=[], open_status="")
        assert changes["moreHours"] is None
        assert "openInfo" not in changes

    def test_info_changes_write_categories_together(self):
        changes = services.build_info_changes(
            make_location(phoneNumbers={"primaryPhone": "1", "additionalPhones": ["2"]}),
            description="  Hello  ",
            primary_phone="+44 1",
            website="",
            primary_category="categories/gcid:cafe",
            additional_categories=["categories/gcid:bakery", "categories/gcid:cafe", "categories/gcid:bakery"],
        )
        assert changes["profile"] == {"description": "Hello"}
        assert changes["phoneNumbers"] == {"primaryPhone": "+44 1", "additionalPhones": ["2"]}
        assert changes["websiteUri"] is None
        assert changes["categories"] == {
            "primaryCategory": {"name": "categories/gcid:cafe"},
            "additionalCategories": [{"name": "categories/gcid:bakery"}],
        }

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"description": "x" * 751},
            {"website": "droix.ai"},
            {"primary_category": "", "additional_categories": ["categories/gcid:a"]},
            {"primary_category": "cafe"},
            {
                "primary_category": "categories/gcid:p",
                "additional_categories": [f"categories/gcid:{i}" for i in range(10)],
            },
        ],
    )
    def test_info_validation(self, kwargs):
        base = {
            "description": "",
            "primary_phone": "",
            "website": "",
            "primary_category": "categories/gcid:p",
            "additional_categories": [],
        }
        with pytest.raises(services.ProfileUpdateError):
            services.build_info_changes(make_location(), **{**base, **kwargs})

    def test_same_categories_with_display_names_are_unchanged(self):
        ours = make_location()["categories"]
        submitted = {"primaryCategory": {"name": ours["primaryCategory"]["name"]}, "additionalCategories": []}
        assert services.same_value("categories", ours, submitted)


class TestHolidays:
    def test_apply_holiday_hours_merges_and_warns(self, fake_google, make_account):
        fake_google.add(make_location())
        account = make_account()
        start = date.today() + timedelta(days=10)
        entries = [{"date": (start + timedelta(days=i)).isoformat(), "mode": "closed"} for i in range(7)]

        change, warnings = services.apply_holiday_hours(account, None, entries)

        assert change is not None
        [real] = fake_google.patches(validate_only=False)
        assert real.url.params["updateMask"] == "specialHours"
        assert len(_body(real)["specialHours"]["specialHourPeriods"]) == 7
        assert len(warnings) == 1 and "7 days" in warnings[0]

    def test_bulk_applies_one_patch_per_location_and_reports_failures(self, fake_google, make_account):
        fake_google.add(make_location("locations/2"))
        fake_google.add(make_location("locations/3", regularHours={"periods": []}))
        ok = make_account("locations/2", name="Two")
        no_hours = make_account("locations/3", name="Three")
        day = (date.today() + timedelta(days=5)).isoformat()

        results = services.apply_holiday_hours_bulk([ok, no_hours], None, [{"date": day, "mode": "normal"}])

        assert results[0].error == "" and results[0].change is not None
        assert "regular opening hours" in results[1].error
        real = fake_google.patches(validate_only=False)
        assert [r.url.path.rsplit("/", 1)[-1] for r in real] == ["2"]


class TestResolveGoogleUpdate:
    def _setup(self, fake_google, make_account):
        fake_google.add(make_location(), google_version=make_location(websiteUri="https://google.example"))
        account = make_account()
        services.sync_location(account)
        fake_google.requests.clear()
        return account

    def test_accept_patches_googles_value(self, fake_google, make_account):
        account = self._setup(fake_google, make_account)

        change = services.resolve_google_update(account, None, "websiteUri", "accept")

        [real] = fake_google.patches(validate_only=False)
        assert _body(real) == {"websiteUri": "https://google.example"}
        assert change.kind == ProfileChange.Kind.ACCEPT_GOOGLE

    def test_keep_repatches_ours_even_though_unchanged(self, fake_google, make_account):
        account = self._setup(fake_google, make_account)

        change = services.resolve_google_update(account, None, "websiteUri", "keep")

        [real] = fake_google.patches(validate_only=False)
        assert _body(real) == {"websiteUri": "https://droix.ai"}
        assert change.kind == ProfileChange.Kind.KEEP_OURS

    def test_field_without_diff_is_refused(self, fake_google, make_account):
        account = self._setup(fake_google, make_account)
        with pytest.raises(services.ProfileUpdateError, match="no longer differs"):
            services.resolve_google_update(account, None, "title", "accept")

    def test_read_only_field_is_refused(self, fake_google, make_account):
        fake_google.add(make_location(), google_version=make_location(storefrontAddress={"addressLines": ["x"]}))
        account = make_account()
        services.sync_location(account)
        with pytest.raises(services.ProfileUpdateError, match="cannot be changed here"):
            services.resolve_google_update(account, None, "storefrontAddress", "accept")


class TestAttributes:
    META = [
        {"parent": "attributes/has_wifi", "valueType": "BOOL", "displayName": "Wi-Fi", "groupDisplayName": "Amenities"},
        {
            "parent": "attributes/pay",
            "valueType": "ENUM",
            "displayName": "Payment",
            "valueMetadata": [{"value": "card", "displayName": "Card"}],
        },
        {"parent": "attributes/url_menu", "valueType": "URL", "displayName": "Menu"},
        {
            "parent": "attributes/cards",
            "valueType": "REPEATED_ENUM",
            "displayName": "Credit cards",
            "groupDisplayName": "Payments",
            "repeatable": True,
            "valueMetadata": [
                {"value": "visa", "displayName": "VISA"},
                {"value": "mastercard", "displayName": "MasterCard"},
                {"value": "amex", "displayName": "American Express"},
            ],
        },
        {"parent": "attributes/url_appointment", "valueType": "URL", "displayName": "Appointments", "repeatable": True},
        {"parent": "attributes/future", "valueType": "INTEGER", "displayName": "Some new type"},
        {"parent": "attributes/old", "valueType": "BOOL", "deprecated": True},
    ]

    def test_fields_and_update(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = self.META
        fake_google.attributes["locations/1"] = [
            {"name": "attributes/has_wifi", "valueType": "BOOL", "values": [False]},
            {"name": "attributes/url_menu", "valueType": "URL", "uriValues": [{"uri": "https://m.example"}]},
        ]
        account = make_account()
        snapshot = services.sync_location(account)

        groups, skipped = services.attribute_fields(snapshot)
        assert skipped == 1  # only the unknown INTEGER type
        assert groups[0]["group"] == "Payments"  # preferred groups come first
        flat = {f["name"]: f for g in groups for f in g["fields"]}
        assert flat["attributes/has_wifi"]["value"] == "false"
        assert flat["attributes/url_menu"]["value"] == "https://m.example"
        assert "attributes/old" not in flat

        change = services.apply_attributes(
            account,
            None,
            {
                "attributes/has_wifi": "true",
                "attributes/pay": "card",
                "attributes/url_menu": "",
            },
        )

        patch_req = next(r for r in fake_google.requests if r.method == "PATCH")
        assert patch_req.url.params["attributeMask"] == "attributes/has_wifi,attributes/pay,attributes/url_menu"
        assert _body(patch_req)["attributes"] == [
            {"name": "attributes/has_wifi", "valueType": "BOOL", "values": [True]},
            {"name": "attributes/pay", "valueType": "ENUM", "values": ["card"]},
        ]
        assert change.status == ProfileChange.Status.ACCEPTED
        assert {a["name"] for a in services.get_snapshot(account).attributes} == {
            "attributes/has_wifi",
            "attributes/pay",
        }

    def test_invalid_enum_is_refused(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = self.META
        account = make_account()
        services.sync_location(account)
        with pytest.raises(services.ProfileUpdateError):
            services.apply_attributes(account, None, {"attributes/pay": "cash"})

    def test_repeated_enum_and_repeatable_url(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = self.META
        fake_google.attributes["locations/1"] = [
            {
                "name": "attributes/cards",
                "valueType": "REPEATED_ENUM",
                "repeatedEnumValue": {"setValues": ["visa", "mastercard"], "unsetValues": ["amex"]},
            },
        ]
        account = make_account()
        snapshot = services.sync_location(account)
        flat = {f["name"]: f for g in services.attribute_fields(snapshot)[0] for f in g["fields"]}
        assert flat["attributes/cards"]["value"] == ["mastercard", "visa"]
        assert flat["attributes/cards"]["summary"] == "MasterCard, VISA"
        assert flat["attributes/cards"]["label"] == "Credit cards"  # no clash in this group
        assert flat["attributes/url_appointment"]["value"] == []
        assert flat["attributes/url_appointment"]["repeatable"] is True

        # The form posts lists, with a marker so "nothing ticked" is still seen.
        services.apply_attributes(
            account,
            None,
            {
                "attributes/cards": ["__present__", "visa", "amex"],
                "attributes/url_appointment": ["__present__", "https://a.example", "", "https://b.example"],
            },
        )
        patch_req = next(r for r in fake_google.requests if r.method == "PATCH")
        assert patch_req.url.params["attributeMask"] == "attributes/cards,attributes/url_appointment"
        assert _body(patch_req)["attributes"] == [
            {
                "name": "attributes/cards",
                "valueType": "REPEATED_ENUM",
                # amex moves from unset to set; nothing else is explicitly unset.
                "repeatedEnumValue": {"setValues": ["amex", "visa"], "unsetValues": []},
            },
            {
                "name": "attributes/url_appointment",
                "valueType": "URL",
                "uriValues": [{"uri": "https://a.example"}, {"uri": "https://b.example"}],
            },
        ]

    def test_clashing_labels_are_told_apart(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = [
            *self.META,
            {
                "parent": "attributes/pay_credit_card",
                "valueType": "BOOL",
                "displayName": "Credit cards",
                "groupDisplayName": "Payments",
            },
        ]
        account = make_account()
        snapshot = services.sync_location(account)
        flat = {f["name"]: f for g in services.attribute_fields(snapshot)[0] for f in g["fields"]}
        assert flat["attributes/pay_credit_card"]["label"] == "Credit cards"
        assert flat["attributes/cards"]["label"] == "Credit cards accepted"

    def test_unticking_everything_clears_the_attribute(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = self.META
        fake_google.attributes["locations/1"] = [
            {"name": "attributes/cards", "valueType": "REPEATED_ENUM", "repeatedEnumValue": {"setValues": ["visa"]}},
        ]
        account = make_account()
        services.sync_location(account)
        services.apply_attributes(account, None, {"attributes/cards": ["__present__"]})
        patch_req = next(r for r in fake_google.requests if r.method == "PATCH")
        assert patch_req.url.params["attributeMask"] == "attributes/cards"
        assert _body(patch_req)["attributes"] == []

    def test_bad_choices_are_refused(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = self.META
        account = make_account()
        services.sync_location(account)
        with pytest.raises(services.ProfileUpdateError):
            services.apply_attributes(account, None, {"attributes/cards": ["__present__", "bitcoin"]})
        with pytest.raises(services.ProfileUpdateError):
            services.apply_attributes(
                account, None, {"attributes/url_menu": ["https://a.example", "https://b.example"]}
            )
        with pytest.raises(services.ProfileUpdateError):
            services.apply_attributes(account, None, {"attributes/url_appointment": ["__present__", "not a url"]})

    def test_unchanged_sends_nothing(self, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.attribute_metadata = self.META
        account = make_account()
        services.sync_location(account)
        assert services.apply_attributes(account, None, {"attributes/has_wifi": ""}) is None


def test_holiday_rows_merge_bank_holidays_and_existing(fake_google, make_account):
    day = date.today() + timedelta(days=3)
    fake_google.add(
        make_location(
            specialHours={
                "specialHourPeriods": [
                    {"startDate": {"year": day.year, "month": day.month, "day": day.day}, "closed": True}
                ]
            }
        )
    )
    account = make_account()
    snapshot = services.sync_location(account)

    rows = services.holiday_rows(snapshot)

    custom = next(r for r in rows if r["date"] == day)
    assert custom["mode"] == "closed" and custom["existing"] == "Closed"
    assert any(r["bank_holiday"] for r in rows)
