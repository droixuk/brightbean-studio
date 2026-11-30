"""Views: rendering, permissions and workspace scoping."""

import json
from datetime import date, timedelta

import pytest
from django.urls import reverse

from apps.business_profiles import services
from apps.business_profiles.models import ProfileChange

from .conftest import make_location

pytestmark = pytest.mark.django_db


def _url(name, account, **kwargs):
    return reverse(f"business_profiles:{name}", kwargs={"workspace_id": account.workspace_id, "account_id": account.id})


@pytest.fixture
def location_account(fake_google, make_account):
    fake_google.add(make_location(), google_version=make_location(websiteUri="https://google.example"))
    fake_google.attribute_metadata = [
        {"parent": "attributes/has_wifi", "valueType": "BOOL", "displayName": "Wi-Fi", "groupDisplayName": "Amenities"}
    ]
    return make_account()


class TestProfilePage:
    def test_manager_sees_editors_and_first_view_syncs(self, client, member, location_account):
        client.force_login(member("manager"))

        response = client.get(_url("profile", location_account))

        assert response.status_code == 200
        body = response.content.decode()
        assert "Save hours" in body
        assert "Save holiday hours" in body
        assert "Save profile info" in body
        assert "Wi-Fi" in body
        assert "Changed by Google" in body
        assert "Accept Google&#x27;s value" in body or "Accept Google's value" in body
        assert services.get_snapshot(location_account).last_synced_at is not None

    def test_viewer_can_view_but_not_edit(self, client, member, location_account):
        client.force_login(member("viewer"))

        response = client.get(_url("profile", location_account))

        assert response.status_code == 200
        body = response.content.decode()
        assert "Save hours" not in body
        assert "Accept Google" not in body
        assert "Editing needs permission" in body

    def test_viewer_cannot_post(self, client, member, location_account, fake_google):
        client.force_login(member("viewer"))
        for name in ("sync", "save_hours", "save_holidays", "save_info", "save_attributes", "resolve"):
            assert client.post(_url(name, location_account)).status_code == 403
        assert client.get(_url("category_search", location_account), {"q": "cafe"}).status_code == 403
        assert fake_google.patches() == []

    def test_non_member_is_refused(self, client, user, location_account):
        client.force_login(user)  # no workspace membership
        assert client.get(_url("profile", location_account)).status_code == 403

    def test_account_from_another_workspace_is_404(
        self, client, member, fake_google, make_account, workspace, other_workspace
    ):
        fake_google.add(make_location("locations/9"))
        foreign = make_account("locations/9", ws=other_workspace)
        client.force_login(member("manager"))
        workspace_id = workspace.id

        url = reverse("business_profiles:profile", kwargs={"workspace_id": workspace_id, "account_id": foreign.id})
        assert client.get(url).status_code == 404
        post_url = reverse(
            "business_profiles:save_info", kwargs={"workspace_id": workspace_id, "account_id": foreign.id}
        )
        assert client.post(post_url).status_code == 404

    def test_non_gbp_account_is_404(self, client, member, workspace):
        from apps.social_accounts.models import SocialAccount

        other = SocialAccount.objects.create(
            workspace=workspace, platform="facebook", account_platform_id="locations/1", account_name="FB"
        )
        client.force_login(member("manager"))
        assert client.get(_url("profile", other)).status_code == 404

    def test_sync_failure_on_first_view_renders_message(self, client, member, fake_google, make_account):
        fake_google.add(make_location())
        fake_google.fail("GET", "locations/1", 403, {"error": {"code": 403, "status": "PERMISSION_DENIED"}})
        account = make_account()
        client.force_login(member("manager"))

        response = client.get(_url("profile", account))

        assert response.status_code == 200
        assert "cannot manage this location" in response.content.decode()


class TestEdits:
    def test_save_hours_via_htmx(self, client, member, location_account, fake_google):
        client.force_login(member("manager"))
        days = [{"day": "MONDAY", "closed": False, "ranges": [{"open": "08:00", "close": "18:00"}]}]

        response = client.post(
            _url("save_hours", location_account),
            {"regular_hours": json.dumps(days), "more_hours": "[]", "open_status": "OPEN"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "Saved and live on Google." in response.content.decode()
        [real] = fake_google.patches(validate_only=False)
        assert real.url.params["updateMask"] == "regularHours"
        assert ProfileChange.objects.get().kind == ProfileChange.Kind.HOURS

    def test_invalid_hours_show_error_without_writing(self, client, member, location_account, fake_google):
        client.force_login(member("manager"))
        days = [{"day": "MONDAY", "closed": False, "ranges": [{"open": "18:00", "close": "18:00"}]}]

        response = client.post(
            _url("save_hours", location_account), {"regular_hours": json.dumps(days)}, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "same time" in response.content.decode()
        assert fake_google.patches() == []

    def test_non_htmx_post_redirects(self, client, member, location_account):
        client.force_login(member("manager"))
        response = client.post(_url("save_info", location_account), {"description": "x" * 800})
        assert response.status_code == 302
        assert "tab=info" in response["Location"]

    def test_save_holidays_with_bulk_targets_scoped_to_workspace(
        self, client, member, location_account, fake_google, make_account, other_workspace
    ):
        fake_google.add(make_location("locations/2"))
        fake_google.add(make_location("locations/9"))
        sibling = make_account("locations/2", name="Sibling")
        foreign = make_account("locations/9", ws=other_workspace, name="Foreign")
        client.force_login(member("manager"))
        day = (date.today() + timedelta(days=4)).isoformat()

        response = client.post(
            _url("save_holidays", location_account),
            {"entries": json.dumps([{"date": day, "mode": "closed"}]), "targets": [str(sibling.id), str(foreign.id)]},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "Also applied to: Sibling" in response.content.decode()
        written = {r.url.path.rsplit("/", 1)[-1] for r in fake_google.patches(validate_only=False)}
        assert written == {"1", "2"}

    def test_resolve_accept(self, client, member, location_account, fake_google):
        client.force_login(member("manager"))
        client.get(_url("profile", location_account))

        response = client.post(
            _url("resolve", location_account), {"field": "websiteUri", "action": "accept"}, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "Accepted Google" in response.content.decode()
        [real] = fake_google.patches(validate_only=False)
        assert json.loads(real.content) == {"websiteUri": "https://google.example"}

    def test_save_attributes(self, client, member, location_account, fake_google):
        client.force_login(member("manager"))
        client.get(_url("profile", location_account))

        response = client.post(
            _url("save_attributes", location_account), {"attr:attributes/has_wifi": "true"}, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "Saved 1 attribute on Google." in response.content.decode()

    def test_category_search(self, client, member, location_account):
        client.force_login(member("manager"))
        response = client.get(_url("category_search", location_account), {"q": "caf"})
        assert response.json() == {"results": [{"name": "categories/gcid:cafe", "displayName": "Cafe"}]}
        assert client.get(_url("category_search", location_account), {"q": "c"}).json() == {"results": []}

    def test_sync_now(self, client, member, location_account, fake_google):
        client.force_login(member("manager"))
        response = client.post(_url("sync", location_account), {"tab": "sync"}, HTTP_HX_REQUEST="true")
        assert response.status_code == 200
        assert "Synced with Google." in response.content.decode()


def test_account_card_links_gbp_locations_only(client, member, fake_google, make_account, workspace):
    fake_google.add(make_location())
    account = make_account()
    make_account("accounts/5", name="Account-level")
    client.force_login(member("manager"))

    body = client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id})).content.decode()

    assert body.count("Business profile") == 1
    assert _url("profile", account) in body
