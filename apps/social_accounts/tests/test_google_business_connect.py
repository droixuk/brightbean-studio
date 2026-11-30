"""Connecting Google Business Profile locations: picker, reconnect, metadata, disconnect."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.social_accounts.models import SocialAccount
from apps.social_accounts.views import OAUTH_SESSION_KEY, _sign_state
from providers.google_business import BusinessLocation
from providers.types import OAuthTokens

DROIX = BusinessLocation(
    name="locations/1",
    account_name="accounts/9",
    title="DROIX",
    address="1 High Street, London, E1 1AA",
    website="https://droix.example/",
    phone="020 0000 0000",
    verified=True,
    open_status="OPEN",
)
GADGETS = BusinessLocation(
    name="locations/2",
    account_name="accounts/9",
    title="Entertainment Gadgets Ltd",
    address="2 Low Road, London",
    verified=False,
)


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Test WS", organization=organization)


@pytest.fixture
def authenticated_client(client, user, organization, workspace):
    from apps.members.models import OrgMembership, WorkspaceMembership

    OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="manager")
    client.force_login(user)
    return client


def _callback(client, workspace, user, locations, tokens=None):
    nonce = "nonce-gbp"
    state = _sign_state(workspace.id, "google_business", user.id, nonce)
    session = client.session
    session[OAUTH_SESSION_KEY] = {"nonce": nonce}
    session.save()
    provider = MagicMock()
    provider.exchange_code.return_value = tokens or OAuthTokens(
        access_token="access-1", refresh_token="refresh-1", expires_in=3600
    )
    provider.list_locations.return_value = locations
    url = reverse("social_accounts:oauth_callback", kwargs={"platform": "google_business"})
    with patch("apps.social_accounts.views._get_provider_for_platform", return_value=provider):
        response = client.get(url, {"code": "code", "state": state})
    return response, provider


def _gbp_accounts(workspace):
    return SocialAccount.objects.filter(workspace=workspace, platform="google_business").order_by("account_platform_id")


@pytest.mark.django_db
class TestCallback:
    def test_several_locations_go_to_the_picker(self, authenticated_client, workspace, user):
        SocialAccount.objects.create(
            workspace=workspace,
            platform="google_business",
            account_platform_id="locations/2",
            account_name="Entertainment Gadgets Ltd",
        )

        response, provider = _callback(authenticated_client, workspace, user, [DROIX, GADGETS])

        assert response.status_code == 302
        assert response.url == reverse("social_accounts:select_account")
        provider.get_profile.assert_not_called()
        assert _gbp_accounts(workspace).count() == 1  # nothing connected yet
        page_data = authenticated_client.session["oauth_page_select"]
        assert page_data["platform"] == "google_business"
        assert page_data["user_tokens"]["access_token"] == "access-1"
        assert page_data["user_tokens"]["refresh_token"] == "refresh-1"
        rows = {row["id"]: row for row in page_data["pages"]}
        assert rows["locations/1"]["name"] == "DROIX"
        assert rows["locations/1"]["category"] == DROIX.address
        assert rows["locations/1"]["account_id"] == "accounts/9"
        assert rows["locations/1"]["already_connected"] is False
        assert rows["locations/2"]["already_connected"] is True

    def test_one_location_connects_directly_with_its_metadata(self, authenticated_client, workspace, user):
        response, provider = _callback(authenticated_client, workspace, user, [DROIX])

        assert response.status_code == 302
        assert "select-account" not in response.url
        provider.get_profile.assert_not_called()
        account = _gbp_accounts(workspace).get()
        assert account.account_platform_id == "locations/1"
        assert account.account_name == "DROIX"
        assert account.google_business_account_id == "accounts/9"
        assert account.platform_metadata == DROIX.metadata()
        assert account.oauth_refresh_token == "refresh-1"

    def test_no_location_falls_back_to_get_profile(self, authenticated_client, workspace, user):
        from providers.types import AccountProfile

        nonce = "nonce-gbp"
        state = _sign_state(workspace.id, "google_business", user.id, nonce)
        session = authenticated_client.session
        session[OAUTH_SESSION_KEY] = {"nonce": nonce}
        session.save()
        provider = MagicMock()
        provider.exchange_code.return_value = OAuthTokens(access_token="a", refresh_token="r")
        provider.list_locations.return_value = []
        provider.get_profile.return_value = AccountProfile(platform_id="accounts/9", name="accounts/9")
        url = reverse("social_accounts:oauth_callback", kwargs={"platform": "google_business"})
        with patch("apps.social_accounts.views._get_provider_for_platform", return_value=provider):
            authenticated_client.get(url, {"code": "code", "state": state})

        account = _gbp_accounts(workspace).get()
        assert account.account_platform_id == "accounts/9"
        assert account.google_business_account_id == ""
        assert account.platform_metadata == {}


@pytest.mark.django_db
class TestPicker:
    def _stash(self, client, workspace, locations, expires_at=None):
        session = client.session
        session["oauth_page_select"] = {
            "workspace_id": str(workspace.id),
            "platform": "google_business",
            "user_tokens": {
                "access_token": "access-2",
                "refresh_token": "refresh-2",
                "expires_in": 3600,
                "user_expires_at": (expires_at or timezone.now() + timedelta(hours=1)).isoformat(),
            },
            "pages": [
                {
                    "id": loc.name,
                    "name": loc.title,
                    "category": loc.address,
                    "website": loc.website,
                    "verified": loc.verified,
                    "account_id": loc.account_name,
                    "location": loc.metadata(),
                    "already_connected": False,
                }
                for loc in locations
            ],
        }
        session.save()

    def test_renders_locations_with_address_and_verification(self, authenticated_client, workspace):
        self._stash(authenticated_client, workspace, [DROIX, GADGETS])

        response = authenticated_client.get(reverse("social_accounts:select_account"))

        body = response.content.decode()
        assert response.status_code == 200
        assert "Select Locations" in body
        assert "Google Business Profile" in body
        assert DROIX.address in body
        assert "https://droix.example/" in body
        assert body.count("Not verified") == 1
        # Both are selectable: GBP rows carry no can_publish flag.
        assert 'value="locations/1"' in body and 'value="locations/2"' in body
        assert "disabled" not in body.split('value="locations/2"')[1].split(">")[0]

    def test_each_selected_location_becomes_an_account_sharing_the_grant(self, authenticated_client, workspace):
        expires_at = timezone.now() + timedelta(minutes=50)
        self._stash(authenticated_client, workspace, [DROIX, GADGETS], expires_at=expires_at)

        response = authenticated_client.post(
            reverse("social_accounts:select_account"),
            {"selected_pages": ["locations/1", "locations/2"]},
        )

        assert response.status_code == 302
        droix, gadgets = _gbp_accounts(workspace)
        assert (droix.account_name, gadgets.account_name) == ("DROIX", "Entertainment Gadgets Ltd")
        for account in (droix, gadgets):
            assert account.oauth_access_token == "access-2"
            assert account.oauth_refresh_token == "refresh-2"
            assert account.google_business_account_id == "accounts/9"
            # Counted from the original grant, not from when the picker was submitted.
            assert abs((account.token_expires_at - expires_at).total_seconds()) < 5
        assert droix.platform_metadata["verified"] is True
        assert gadgets.platform_metadata["address"] == GADGETS.address
        assert "oauth_page_select" not in authenticated_client.session

    def test_only_the_ticked_location_is_connected(self, authenticated_client, workspace):
        self._stash(authenticated_client, workspace, [DROIX, GADGETS])

        authenticated_client.post(reverse("social_accounts:select_account"), {"selected_pages": ["locations/1"]})

        assert list(_gbp_accounts(workspace).values_list("account_platform_id", flat=True)) == ["locations/1"]

    def test_reconnect_refreshes_tokens_without_duplicating(self, authenticated_client, workspace):
        existing = SocialAccount.objects.create(
            workspace=workspace,
            platform="google_business",
            account_platform_id="locations/1",
            account_name="Old name",
            oauth_access_token="stale",
            oauth_refresh_token="stale-refresh",
            connection_status=SocialAccount.ConnectionStatus.ERROR,
        )
        self._stash(authenticated_client, workspace, [DROIX, GADGETS])

        authenticated_client.post(
            reverse("social_accounts:select_account"),
            {"selected_pages": ["locations/1", "locations/2"]},
        )
        self._stash(authenticated_client, workspace, [DROIX, GADGETS])
        authenticated_client.post(
            reverse("social_accounts:select_account"),
            {"selected_pages": ["locations/1", "locations/2"]},
        )

        assert _gbp_accounts(workspace).count() == 2
        existing.refresh_from_db()
        assert existing.account_name == "DROIX"
        assert existing.oauth_access_token == "access-2"
        assert existing.oauth_refresh_token == "refresh-2"
        assert existing.connection_status == SocialAccount.ConnectionStatus.CONNECTED


@pytest.mark.django_db
class TestDisconnect:
    def _account(self, workspace, n, refresh="shared-refresh"):
        return SocialAccount.objects.create(
            workspace=workspace,
            platform="google_business",
            account_platform_id=f"locations/{n}",
            account_name=f"Shop {n}",
            oauth_access_token="access",
            oauth_refresh_token=refresh,
        )

    def _disconnect(self, client, workspace, account):
        provider = MagicMock()
        with patch("providers.get_provider", return_value=provider):
            client.post(
                reverse("social_accounts:disconnect", kwargs={"workspace_id": workspace.id, "account_id": account.id})
            )
        return provider

    def test_a_shared_grant_is_not_revoked_while_a_sibling_uses_it(self, authenticated_client, workspace):
        first, second = self._account(workspace, 1), self._account(workspace, 2)
        assert first.shares_google_business_grant is True
        assert first.revokes_platform_grant_on_disconnect is False

        provider = self._disconnect(authenticated_client, workspace, first)

        provider.revoke_token.assert_not_called()
        assert not SocialAccount.objects.filter(pk=first.pk).exists()

        second.refresh_from_db()
        assert second.shares_google_business_grant is False
        assert second.revokes_platform_grant_on_disconnect is True
        provider = self._disconnect(authenticated_client, workspace, second)
        provider.revoke_token.assert_called_once_with("shared-refresh")

    def test_a_separate_grant_is_revoked(self, authenticated_client, workspace):
        own = self._account(workspace, 1, refresh="own-refresh")
        self._account(workspace, 2, refresh="other-refresh")

        provider = self._disconnect(authenticated_client, workspace, own)

        provider.revoke_token.assert_called_once_with("own-refresh")


@pytest.mark.django_db
def test_account_card_shows_the_location_address(authenticated_client, workspace):
    SocialAccount.objects.create(
        workspace=workspace,
        platform="google_business",
        account_platform_id="locations/1",
        account_name="DROIX",
        platform_metadata=DROIX.metadata(),
    )

    response = authenticated_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))

    assert response.status_code == 200
    assert DROIX.address in response.content.decode()
