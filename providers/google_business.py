"""Google Business Profile API provider implementation."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlencode

from .base import SocialProvider
from .exceptions import OAuthError, PublishError
from .types import (
    AccountProfile,
    AuthType,
    MediaType,
    OAuthTokens,
    PostMetrics,
    PostType,
    PublishContent,
    PublishResult,
)

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
ACCOUNTS_API = "https://mybusinessaccountmanagement.googleapis.com/v1"
BUSINESS_INFO_API = "https://mybusinessbusinessinformation.googleapis.com/v1"
POSTS_API = "https://mybusiness.googleapis.com/v4"
#: Location fields read by ``list_locations``/``get_profile``. ``locations.list``
#: requires a mask. ``metadata`` carries ``hasVoiceOfMerchant`` (verified).
LOCATION_READ_MASK = "name,title,storefrontAddress,phoneNumbers,websiteUri,metadata,openInfo"
#: Google's maximum ``pageSize`` for ``locations.list``.
LOCATION_PAGE_SIZE = 100


def format_address(address: dict | None) -> str:
    """One-line storefront address: street lines, then town and postcode."""
    if not address:
        return ""
    parts = [line for line in address.get("addressLines", []) if line]
    for key in ("locality", "postalCode"):
        value = address.get(key)
        if value and value not in parts:
            parts.append(value)
    return ", ".join(parts)


@dataclass(frozen=True)
class BusinessLocation:
    """One Business Profile listing the signed-in Google user can manage.

    ``name`` is the Business Information API name (``locations/123``) and is
    what a connected ``SocialAccount`` stores as ``account_platform_id``;
    ``account_name`` (``accounts/456``) is the account that owns it, which the
    v4 posts API needs in its path.
    """

    name: str
    account_name: str
    title: str
    address: str = ""
    website: str = ""
    phone: str = ""
    #: ``metadata.hasVoiceOfMerchant``: Google lets this login act for the
    #: business (verified and not suspended). None when Google omits it.
    verified: bool | None = None
    #: ``openInfo.status``: OPEN, CLOSED_PERMANENTLY, CLOSED_TEMPORARILY, or "".
    open_status: str = ""

    @classmethod
    def from_api(cls, account_name: str, loc: dict) -> BusinessLocation:
        metadata = loc.get("metadata") or {}
        verified = metadata.get("hasVoiceOfMerchant")
        return cls(
            name=loc.get("name", ""),
            account_name=account_name,
            title=loc.get("title") or loc.get("name", ""),
            address=format_address(loc.get("storefrontAddress")),
            website=loc.get("websiteUri", ""),
            phone=(loc.get("phoneNumbers") or {}).get("primaryPhone", ""),
            verified=verified if isinstance(verified, bool) else None,
            open_status=(loc.get("openInfo") or {}).get("status", ""),
        )

    def metadata(self) -> dict:
        """The JSON stored on ``SocialAccount.platform_metadata``."""
        return {
            "title": self.title,
            "address": self.address,
            "website": self.website,
            "phone": self.phone,
            "verified": self.verified,
            "open_status": self.open_status,
        }

    def to_profile(self) -> AccountProfile:
        return AccountProfile(
            platform_id=self.name,
            name=self.title,
            handle=None,
            extra={
                "address": self.address,
                "phone": self.phone,
                "account_id": self.account_name,
                "location": self.metadata(),
            },
        )


class GoogleBusinessProvider(SocialProvider):
    """Google Business Profile provider.

    Uses Google OAuth 2.0.  The ``credentials`` dict must contain:

    - ``client_id``
    - ``client_secret``

    Optional:
    - ``account_id`` – Google Business account (``accounts/123``)
    - ``location_id`` – Google Business location (``locations/456``); the
      publish engine sets it from the connected account
    """

    # Publishes from hosted URLs only — the platform fetches the media
    # itself, so ``PublishContent.media_files`` is never read and the engine
    # can skip downloading the asset to local disk entirely.
    needs_local_media = False

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    @property
    def platform_name(self) -> str:
        return "Google Business"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return 1500

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.TEXT, PostType.IMAGE]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.JPEG, MediaType.PNG]

    @property
    def required_scopes(self) -> list[str]:
        return ["https://www.googleapis.com/auth/business.manage"]

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        """Build the Google OAuth 2.0 authorization URL."""
        params = {
            "client_id": self.credentials["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.required_scopes),
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        """Exchange an authorization code for Google access/refresh tokens."""
        resp = self._request(
            "POST",
            TOKEN_URL,
            data={
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        data = resp.json()
        if "error" in data:
            raise OAuthError(
                f"Token exchange failed: {data.get('error_description', data['error'])}",
                platform=self.platform_name,
                raw_response=data,
            )
        return OAuthTokens(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_in=data.get("expires_in"),
            token_type=data.get("token_type", "Bearer"),
            scope=data.get("scope"),
            raw_response=data,
        )

    def refresh_token(self, refresh_token: str) -> OAuthTokens:
        """Refresh an expired Google access token."""
        resp = self._request(
            "POST",
            TOKEN_URL,
            data={
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        data = resp.json()
        if "error" in data:
            raise OAuthError(
                f"Token refresh failed: {data.get('error_description', data['error'])}",
                platform=self.platform_name,
                raw_response=data,
            )
        return OAuthTokens(
            access_token=data["access_token"],
            refresh_token=refresh_token,  # Google doesn't rotate refresh tokens
            expires_in=data.get("expires_in"),
            token_type=data.get("token_type", "Bearer"),
            scope=data.get("scope"),
            raw_response=data,
        )

    def revoke_token(self, access_token: str) -> bool:
        """Revoke a Google OAuth token."""
        try:
            self._request(
                "POST",
                REVOKE_URL,
                params={"token": access_token},
            )
            return True
        except Exception:
            logger.exception("Failed to revoke Google token")
            return False

    # ------------------------------------------------------------------
    # Account / location helpers
    # ------------------------------------------------------------------

    def _list_accounts(self, access_token: str) -> list[str]:
        """Return the resource names (``accounts/123``) the user can manage."""
        names: list[str] = []
        page_token = ""
        while True:
            resp = self._request(
                "GET",
                f"{ACCOUNTS_API}/accounts",
                access_token=access_token,
                params={"pageToken": page_token} if page_token else None,
            )
            data = resp.json()
            names.extend(a["name"] for a in data.get("accounts", []) if a.get("name"))
            page_token = data.get("nextPageToken", "")
            if not page_token:
                return names

    def _iter_locations(self, access_token: str, account_id: str) -> Iterator[dict]:
        """Yield every location of one account, following ``nextPageToken``."""
        page_token = ""
        while True:
            # The Business Information API rejects locations.list without a
            # readMask (400 INVALID_ARGUMENT, "read_mask: Field is required").
            params: dict = {"readMask": LOCATION_READ_MASK, "pageSize": LOCATION_PAGE_SIZE}
            if page_token:
                params["pageToken"] = page_token
            resp = self._request(
                "GET",
                f"{BUSINESS_INFO_API}/{account_id}/locations",
                access_token=access_token,
                params=params,
            )
            data = resp.json()
            yield from data.get("locations", [])
            page_token = data.get("nextPageToken", "")
            if not page_token:
                return

    def _list_locations(self, access_token: str, account_id: str) -> list[dict]:
        """Return every location of one account (all pages)."""
        return list(self._iter_locations(access_token, account_id))

    def _accounts_to_search(self, access_token: str) -> list[str]:
        configured = self.credentials.get("account_id")
        accounts = [configured] if configured else self._list_accounts(access_token)
        if not accounts:
            raise PublishError(
                "No Google Business accounts found",
                platform=self.platform_name,
            )
        return accounts

    def list_locations(self, access_token: str) -> list[BusinessLocation]:
        """Every location the user can manage, across all accounts and pages.

        A location reachable through two accounts (a personal account and a
        location group, say) is listed once, under the first account Google
        returned it for. With an ``account_id`` credential only that account
        is searched.
        """
        seen: set[str] = set()
        locations: list[BusinessLocation] = []
        for account_id in self._accounts_to_search(access_token):
            for raw in self._iter_locations(access_token, account_id):
                location = BusinessLocation.from_api(account_id, raw)
                if location.name and location.name not in seen:
                    seen.add(location.name)
                    locations.append(location)
        return locations

    def _find_location(self, access_token: str, wanted: str | None = None) -> tuple[str, dict] | None:
        """Return ``(account name, location)``, or None if no account has one.

        Every account is checked, not just the first: the account Google lists
        first is usually the user's personal one, while the business often
        belongs to a location group (business account). With ``wanted`` (a
        ``locations/123`` name) only that location matches. Stops reading
        pages at the first match.
        """
        for account_id in self._accounts_to_search(access_token):
            for location in self._iter_locations(access_token, account_id):
                if not wanted or location.get("name") == wanted:
                    return account_id, location
        return None

    def _get_location(self, access_token: str, location_id: str) -> dict:
        """Read one location by name (``locations/123``) in a single call."""
        resp = self._request(
            "GET",
            f"{BUSINESS_INFO_API}/{location_id}",
            access_token=access_token,
            params={"readMask": LOCATION_READ_MASK},
        )
        return resp.json()

    def _post_parent(self, access_token: str) -> str:
        """Return the v4 parent for local posts, ``accounts/{a}/locations/{l}``.

        The v4 API needs the account in the path; the Business Information API
        names a location ``locations/{l}`` without it.
        """
        account_id = self.credentials.get("account_id")
        location_id = self.credentials.get("location_id")
        if location_id and location_id.startswith("accounts/"):
            return location_id
        if account_id and location_id:
            return f"{account_id}/{location_id}"
        found = self._find_location(access_token, wanted=location_id)
        if not found:
            raise PublishError(
                "No locations found for Google Business account",
                platform=self.platform_name,
                retryable=False,
            )
        account_id, location = found
        return f"{account_id}/{location['name']}"

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str) -> AccountProfile:
        """Fetch the connected location, or the first one found.

        With a ``location_id`` credential (the publish engine and the health
        check set it from the connected account) that location is read
        directly, so checking one of several connected listings never reports
        a sibling's name. Without it, the first location across all accounts
        is returned (a fresh connect, the connection-link flow). The profile's
        ``extra["location"]`` is ``BusinessLocation.metadata()``.
        """
        location_id = self.credentials.get("location_id") or ""
        if location_id.startswith("locations/"):
            raw = self._get_location(access_token, location_id)
            account_id = self.credentials.get("account_id") or ""
            return BusinessLocation.from_api(account_id, raw).to_profile()

        found = self._find_location(access_token)
        if found:
            account_id, loc = found
            return BusinessLocation.from_api(account_id, loc).to_profile()

        account_id = self.credentials.get("account_id") or self._list_accounts(access_token)[0]
        return AccountProfile(
            platform_id=account_id,
            name=account_id,
        )

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        """Publish a local post to Google Business Profile."""
        if content.text and len(content.text) > self.max_caption_length:
            raise PublishError(
                f"Post text exceeds {self.max_caption_length} characters (got {len(content.text)})",
                platform=self.platform_name,
                retryable=False,
            )

        parent = self._post_parent(access_token)

        # Determine topic type
        topic_type = content.extra.get("topic_type", "STANDARD")

        body: dict = {
            "languageCode": content.extra.get("language_code", "en"),
            "summary": content.text or "",
            "topicType": topic_type,
        }

        # Attach media
        if content.media_urls:
            body["media"] = [{"mediaFormat": "PHOTO", "sourceUrl": url} for url in content.media_urls]

        # EVENT type extras
        if topic_type == "EVENT" and content.extra.get("event"):
            body["event"] = content.extra["event"]

        # OFFER type extras
        if topic_type == "OFFER" and content.extra.get("offer"):
            body["offer"] = content.extra["offer"]

        resp = self._request(
            "POST",
            f"{POSTS_API}/{parent}/localPosts",
            access_token=access_token,
            json=body,
        )
        data = resp.json()

        post_name = data.get("name", "")
        return PublishResult(
            platform_post_id=post_name,
            url=data.get("searchUrl"),
            extra=data,
        )

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        """Fetch metrics for a Google Business local post."""
        resp = self._request(
            "GET",
            f"{POSTS_API}/{post_id}",
            access_token=access_token,
        )
        data = resp.json()
        search_views = 0
        maps_views = 0
        for metric in data.get("searchActionMetrics", []):
            if metric.get("metricType") == "QUERIES_DIRECT":
                search_views += metric.get("value", 0)
        return PostMetrics(
            impressions=search_views + maps_views,
            extra={
                "search_views": search_views,
                "maps_views": maps_views,
                "raw": data,
            },
        )
