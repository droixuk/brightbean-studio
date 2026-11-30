"""The Google Business Profile listing photos page."""

import io
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError

PATCH_TARGET = "apps.publisher.engine._provider_and_access_token"


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Test WS", organization=organization)


@pytest.fixture
def gbp_account(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="google_business",
        account_platform_id="locations/456",
        account_name="DROIX Shop",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )


def _login_as(client, user, organization, workspace, role):
    OrgMembership.objects.create(user=user, organization=organization, org_role="member")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role=role)
    client.force_login(user)
    return client


@pytest.fixture
def manager_client(client, user, organization, workspace):
    return _login_as(client, user, organization, workspace, "manager")


@pytest.fixture
def provider():
    fake = MagicMock()
    fake.list_location_media.return_value = [
        {
            "name": "accounts/1/locations/456/media/m1",
            "mediaFormat": "PHOTO",
            "thumbnailUrl": "https://lh3.example/thumb.jpg",
            "googleUrl": "https://lh3.example/full.jpg",
            "locationAssociation": {"category": "COVER"},
        }
    ]
    with patch(PATCH_TARGET, return_value=(fake, "token")):
        yield fake


def _url(workspace, account):
    return reverse("social_accounts:gbp_photos", kwargs={"workspace_id": workspace.id, "account_id": account.id})


def _jpeg(width=400, height=300) -> SimpleUploadedFile:
    buf = io.BytesIO()
    # Noise so the JPEG clears Google's 10 KB minimum.
    Image.effect_noise((width, height), 100).convert("RGB").save(buf, "JPEG", quality=95)
    return SimpleUploadedFile("shop.jpg", buf.getvalue(), content_type="image/jpeg")


@pytest.mark.django_db
class TestGbpPhotosPage:
    def test_lists_photos_with_category(self, manager_client, workspace, gbp_account, provider):
        response = manager_client.get(_url(workspace, gbp_account))

        assert response.status_code == 200
        assert b"https://lh3.example/thumb.jpg" in response.content
        assert b"Cover" in response.content
        provider.list_location_media.assert_called_once_with("token")

    @pytest.mark.parametrize("role", ["editor", "viewer", "client", "contributor"])
    def test_needs_manage_social_accounts(self, client, user, organization, workspace, gbp_account, provider, role):
        _login_as(client, user, organization, workspace, role)

        assert client.get(_url(workspace, gbp_account)).status_code == 403
        assert client.post(_url(workspace, gbp_account), {"action": "delete", "media_name": "m1"}).status_code == 403
        provider.delete_location_media.assert_not_called()

    def test_other_platforms_are_not_found(self, manager_client, workspace, provider):
        other = SocialAccount.objects.create(
            workspace=workspace, platform="youtube", account_platform_id="yt", account_name="YT"
        )

        assert manager_client.get(_url(workspace, other)).status_code == 404

    def test_upload_sends_the_bytes_with_category(self, manager_client, workspace, gbp_account, provider):
        photo = _jpeg()

        response = manager_client.post(
            _url(workspace, gbp_account), {"action": "upload", "category": "EXTERIOR", "photo": photo}
        )

        assert response.status_code == 302
        args, kwargs = provider.upload_location_photo.call_args
        assert args == ("token", "EXTERIOR")
        assert kwargs["content_type"] == "image/jpeg"
        assert kwargs["data"][:2] == b"\xff\xd8"

    def test_upload_refuses_a_too_small_photo(self, manager_client, workspace, gbp_account, provider):
        response = manager_client.post(
            _url(workspace, gbp_account),
            {"action": "upload", "category": "COVER", "photo": _jpeg(width=400, height=200)},
            follow=True,
        )

        provider.upload_location_photo.assert_not_called()
        assert b"250 px" in response.content

    def test_upload_refuses_an_unoffered_category(self, manager_client, workspace, gbp_account, provider):
        manager_client.post(_url(workspace, gbp_account), {"action": "upload", "category": "MENU", "photo": _jpeg()})

        provider.upload_location_photo.assert_not_called()

    def test_delete(self, manager_client, workspace, gbp_account, provider):
        response = manager_client.post(
            _url(workspace, gbp_account), {"action": "delete", "media_name": "accounts/1/locations/456/media/m1"}
        )

        assert response.status_code == 302
        provider.delete_location_media.assert_called_once_with("token", "accounts/1/locations/456/media/m1")

    def test_google_error_is_shown_not_raised(self, manager_client, workspace, gbp_account, provider):
        provider.list_location_media.side_effect = APIError("PERMISSION_DENIED", status_code=403)

        response = manager_client.get(_url(workspace, gbp_account))

        assert response.status_code == 200
        assert b"PERMISSION_DENIED" in response.content

    def test_account_card_links_to_photos(self, manager_client, workspace, gbp_account):
        response = manager_client.get(reverse("social_accounts:list", kwargs={"workspace_id": workspace.id}))

        assert _url(workspace, gbp_account).encode() in response.content
