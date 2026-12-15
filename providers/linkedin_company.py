"""LinkedIn provider variant for Company Page posting.

Lists organizations the authenticated member administers, lets the user
pick one, and publishes to that Company Page via the organization URN.
"""

from __future__ import annotations

import logging

from .linkedin import API_BASE, LINKEDIN_HEADERS, LinkedInProvider, picture_url
from .types import AccountProfile

logger = logging.getLogger(__name__)


class LinkedInCompanyProvider(LinkedInProvider):
    """LinkedIn provider scoped to Company Page posting."""

    @property
    def platform_name(self) -> str:
        return "LinkedIn (Company Page)"

    @property
    def required_scopes(self) -> list[str]:
        return [
            "r_basicprofile",
            "w_member_social",
            "w_organization_social",
            "r_organization_social",
            "rw_organization_admin",
        ]

    def get_profile(self, access_token: str) -> AccountProfile:
        """The Page itself, once it is known which one this account is.

        The login belongs to a person, so ``/v2/me`` describes that person.
        Before a Page has been picked there is nothing else to describe.
        """
        organization_id = self.credentials.get("organization_id")
        if not organization_id:
            return super().get_profile(access_token)
        resp = self._request(
            "GET",
            f"{API_BASE}/v2/organizations/{organization_id}"
            "?projection=(id,localizedName,vanityName,logoV2(original~:playableStreams))",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
        )
        org = resp.json()
        return AccountProfile(
            platform_id=str(org.get("id") or organization_id),
            name=org.get("localizedName", ""),
            handle=org.get("vanityName") or None,
            avatar_url=picture_url(org.get("logoV2", {}).get("original~")),
            extra=org,
        )

    def _member_profile(self, access_token: str) -> AccountProfile:
        return LinkedInProvider.get_profile(self, access_token)

    def get_user_pages(self, access_token: str) -> list[dict]:
        resp = self._request(
            "GET",
            f"{API_BASE}/v2/organizationalEntityAcls"
            "?q=roleAssignee&role=ADMINISTRATOR"
            "&projection=(elements*(organizationalTarget~(id,localizedName,vanityName,logoV2(original~:playableStreams))))",
            access_token=access_token,
            headers=LINKEDIN_HEADERS,
        )
        data = resp.json()
        pages: list[dict] = []
        for element in data.get("elements", []):
            org = element.get("organizationalTarget~", {})
            org_urn = element.get("organizationalTarget", "")
            org_id = org_urn.split(":")[-1] if org_urn else org.get("id", "")
            pages.append(
                {
                    "id": str(org_id),
                    "name": org.get("localizedName", ""),
                    "handle": org.get("vanityName", ""),
                    "access_token": access_token,
                    "picture": picture_url(org.get("logoV2", {}).get("original~")),
                }
            )
        return pages
