"""Google Business Profile API provider implementation."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlencode

from .base import SocialProvider
from .exceptions import APIError, OAuthError, PublishError
from .types import (
    AccountMetrics,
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

        # Built first: a post that can never be valid fails before any lookup.
        body = build_local_post_body(content.text or "", content.extra, content.media_urls)
        parent = self._post_parent(access_token)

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

    # ------------------------------------------------------------------
    # Listing photos (v4 location media)
    #
    # Photos of the business listing itself, not of a post. Uploaded through
    # ``media:startUpload`` + the bytes + ``media.create`` with a ``dataRef``,
    # so Google never has to fetch the file from us: BrightBean's media is not
    # guaranteed to sit at a public URL (local storage behind login, or a
    # private S3 bucket). ``source_url`` is still accepted for callers that do
    # have a public URL.
    # ------------------------------------------------------------------

    def _media_parent(self, access_token: str) -> str:
        """The v4 ``accounts/{a}/locations/{l}`` that owns the listing photos.

        The one place listing media resolves its account, so it can switch to a
        stored account id later without touching the callers.
        """
        return self._post_parent(access_token)

    def list_location_media(self, access_token: str) -> list[dict]:
        """Return the listing's media items (``name``, ``thumbnailUrl``, category …)."""
        parent = self._media_parent(access_token)
        items: list[dict] = []
        params: dict = {"pageSize": 100}
        for _ in range(MEDIA_LIST_MAX_PAGES):
            data = self._request(
                "GET",
                f"{POSTS_API}/{parent}/media",
                access_token=access_token,
                params=params,
            ).json()
            items.extend(data.get("mediaItems", []))
            token = data.get("nextPageToken")
            if not token:
                break
            params = {"pageSize": 100, "pageToken": token}
        return items

    def upload_location_photo(
        self,
        access_token: str,
        category: str,
        *,
        data: bytes | None = None,
        content_type: str | None = None,
        source_url: str | None = None,
    ) -> dict:
        """Add a photo to the listing under ``category`` and return the media item.

        Pass the image ``data`` (uploaded to Google directly) or a public
        ``source_url`` that Google fetches itself.
        """
        category = normalize_photo_category(category)
        if (data is None) == (source_url is None):
            raise ValueError("Pass exactly one of data or source_url")
        parent = self._media_parent(access_token)
        body: dict = {
            "mediaFormat": "PHOTO",
            "locationAssociation": {"category": category},
        }
        if source_url is not None:
            body["sourceUrl"] = source_url
        else:
            started = self._request(
                "POST",
                f"{POSTS_API}/{parent}/media:startUpload",
                access_token=access_token,
                json={},
            ).json()
            resource_name = started.get("resourceName")
            if not resource_name:
                raise PublishError(
                    "Google did not return an upload reference for the photo",
                    platform=self.platform_name,
                    raw_response=started,
                )
            self._request(
                "POST",
                f"{MEDIA_UPLOAD_API}/{resource_name}",
                access_token=access_token,
                params={"upload_type": "media"},
                headers={"Content-Type": content_type} if content_type else None,
                data=data,
            )
            body["dataRef"] = {"resourceName": resource_name}
        return self._request(
            "POST",
            f"{POSTS_API}/{parent}/media",
            access_token=access_token,
            json=body,
        ).json()

    def delete_location_media(self, access_token: str, media_name: str) -> None:
        """Delete one listing media item, by its id or its full resource name."""
        parent = self._media_parent(access_token)
        prefix = f"{parent}/media/"
        media_id = media_name[len(prefix) :] if media_name.startswith(prefix) else media_name
        # Only ever a bare id under this listing: a name from another location,
        # or one with a path in it, must not reach Google as a different target.
        if not media_id or "/" in media_id:
            raise ValueError(f"Not a media item of this listing: {media_name}")
        self._request(
            "DELETE",
            f"{POSTS_API}/{prefix}{media_id}",
            access_token=access_token,
        )

    # ------------------------------------------------------------------
    # Account insights (Business Profile Performance API)
    #
    # Kept together at the end of the class: account-level daily metrics and
    # monthly search keywords. ``get_account_metrics`` is the generic
    # SocialProvider entry point; the analytics sync calls
    # ``get_location_daily_metrics`` directly so a whole window costs one call.
    # ------------------------------------------------------------------

    # The Performance API answers for any [start, end] window, day by day.
    account_metrics_supports_date_range = True

    def get_location_daily_metrics(
        self, access_token: str, location_id: str, start: date, end: date
    ) -> list[GBPDailyMetrics]:
        """Daily Performance API metrics for one location, oldest day first.

        One ``fetchMultiDailyMetricsTimeSeries`` call covers every metric and
        the whole window. Google leaves ``value`` out of a day with no activity,
        and also out of the most recent days it has not processed yet (the data
        lags a few days). Both read as 0 here; ``reported`` says whether the day
        carried any value at all, so the caller can tell a quiet day from an
        unprocessed one at the end of the window.
        """
        resp = self._request(
            "GET",
            f"{PERFORMANCE_API}/{_location_resource(location_id)}:fetchMultiDailyMetricsTimeSeries",
            access_token=access_token,
            params=_daily_metrics_params(start, end),
        )
        return _parse_daily_metrics(resp.json())

    def get_account_metrics(self, access_token: str, date_range: tuple[datetime, datetime]) -> AccountMetrics:
        """Totals over ``date_range`` for the configured location.

        ``impressions`` is the sum of the four maps/search impression series
        (Google's "Business Profile views"); every catalog value, including
        that sum as ``profile_views``, also rides in ``extra``.
        """
        location_id = self.credentials.get("location_id")
        if not location_id:
            raise PublishError(
                "No Google Business location configured for account metrics",
                platform=self.platform_name,
                retryable=False,
            )
        start, end = date_range
        totals = dict.fromkeys(GBP_METRIC_KEYS, 0)
        for day in self.get_location_daily_metrics(access_token, location_id, start.date(), end.date()):
            for key, value in day.metrics.items():
                totals[key] += value
        return AccountMetrics(
            followers=None,
            impressions=totals["profile_views"],
            extra={**totals, "raw_insights": {"source": GBP_PERFORMANCE_SOURCE}},
        )

    def get_search_keywords(
        self,
        access_token: str,
        location_id: str,
        start_month: date,
        end_month: date,
        *,
        page_size: int = 100,
    ) -> list[GBPSearchKeyword]:
        """Search terms that showed the profile over whole months, biggest first.

        Only the first page is read (``page_size`` up to 100): the UI shows a
        top-N table. Low-volume terms come back as a threshold ("<15") instead
        of a count and sort after every exact count.
        """
        resp = self._request(
            "GET",
            f"{PERFORMANCE_API}/{_location_resource(location_id)}/searchkeywords/impressions/monthly",
            access_token=access_token,
            params={
                "monthlyRange.start_month.year": start_month.year,
                "monthlyRange.start_month.month": start_month.month,
                "monthlyRange.end_month.year": end_month.year,
                "monthlyRange.end_month.month": end_month.month,
                "pageSize": page_size,
            },
        )
        return _parse_search_keywords(resp.json())

    # ------------------------------------------------------------------
    # Channel insights (``apps.analytics.channel_sync``)
    #
    # Returns data in the ``apps.analytics.channel_insights`` contract shape.
    # ------------------------------------------------------------------

    def get_channel_profile_extras(self, access_token: str) -> dict:
        """Rating, review count, Maps link and verification state.

        Three independent reads (v4 reviews, Business Information metadata,
        Verifications ``VoiceOfMerchantState``). An unverified location is
        refused some of them with a 403, so each part that fails is left out;
        only all three failing raises (the first error). A rate-limit or quota
        refusal is never swallowed: the sync must stop calling.
        """
        location_id = _location_resource(self.credentials.get("location_id") or "")
        out: dict = {}
        first_error: Exception | None = None

        def attempt(fetch) -> None:
            nonlocal first_error
            try:
                out.update(fetch())
            except (APIError, PublishError) as exc:
                first_error = first_error or exc
                logger.info("Google Business channel insight part unavailable for %s: %s", location_id, exc)

        attempt(lambda: self._channel_review_summary(access_token))
        attempt(lambda: self._channel_maps_url(access_token, location_id))
        attempt(lambda: self._channel_verification(access_token, location_id))
        if not out and first_error is not None:
            raise first_error
        return out

    def _channel_review_summary(self, access_token: str) -> dict:
        body = self._request(
            "GET",
            f"{POSTS_API}/{self._post_parent(access_token)}/reviews",
            access_token=access_token,
            params={"pageSize": 1},
        ).json()
        out: dict = {}
        if body.get("averageRating") is not None:
            with contextlib.suppress(TypeError, ValueError):
                out["rating"] = round(float(body["averageRating"]), 2)
        out["review_count"] = _to_int(body.get("totalReviewCount"))
        return out

    def _channel_maps_url(self, access_token: str, location_id: str) -> dict:
        body = self._request(
            "GET",
            f"{BUSINESS_INFO_API}/{location_id}",
            access_token=access_token,
            params={"readMask": "metadata"},
        ).json()
        maps_url = (body.get("metadata") or {}).get("mapsUri")
        return {"maps_url": maps_url} if maps_url else {}

    def _channel_verification(self, access_token: str, location_id: str) -> dict:
        body = self._request(
            "GET",
            f"{VERIFICATIONS_API}/{location_id}/VoiceOfMerchantState",
            access_token=access_token,
        ).json()
        return {"verification_state": verification_state(body)}


# ----------------------------------------------------------------------
# Local post payloads (``publish_post``)
#
# The composer stores a GBP post's settings in ``PlatformPost.platform_extra``
# under the flat keys in ``EXTRA_KEYS``, and the engine merges them into
# ``PublishContent.extra``. The legacy ``event`` / ``offer`` dicts (Google's
# own shape) are still honoured when the flat keys are absent.
# ----------------------------------------------------------------------

#: Post types offered. ALERT exists in the API but only for COVID-19 updates.
TOPIC_TYPES = ("STANDARD", "EVENT", "OFFER")
#: Button types. GET_OFFER is deprecated, and an OFFER post takes no button.
CTA_TYPES = ("BOOK", "ORDER", "SHOP", "LEARN_MORE", "SIGN_UP", "CALL")
#: Every ``platform_extra`` key the composer writes for a GBP post.
EXTRA_KEYS = (
    "topic_type",
    "cta_type",
    "cta_url",
    "event_title",
    "event_start_date",
    "event_start_time",
    "event_end_date",
    "event_end_time",
    "offer_coupon_code",
    "offer_redeem_url",
    "offer_terms",
)
#: Times used when a post gives only dates: the whole first and last day.
DEFAULT_START_TIME = "00:00"
DEFAULT_END_TIME = "23:59"

MEDIA_UPLOAD_API = "https://mybusiness.googleapis.com/upload/v1/media"
MEDIA_LIST_MAX_PAGES = 10
#: Listing photo categories offered in the UI. Google has more (FOOD_AND_DRINK,
#: MENU, ROOMS …); ``normalize_photo_category`` accepts all of them.
PHOTO_CATEGORIES = ("COVER", "PROFILE", "EXTERIOR", "INTERIOR", "PRODUCT", "ADDITIONAL")
_ALL_PHOTO_CATEGORIES = frozenset(
    {*PHOTO_CATEGORIES, "AT_WORK", "FOOD_AND_DRINK", "MENU", "COMMON_AREA", "ROOMS", "TEAMS"}
)


def normalize_photo_category(category: str) -> str:
    """Upper-case ``category``, map the deprecated LOGO to PROFILE, reject unknowns."""
    value = (category or "").strip().upper()
    if value == "LOGO":
        value = "PROFILE"
    if value not in _ALL_PHOTO_CATEGORIES:
        raise ValueError(f"Unknown listing photo category: {category}")
    return value


def _google_date(iso_date: str) -> dict:
    year, month, day = (int(part) for part in iso_date.split("-"))
    return {"year": year, "month": month, "day": day}


def _google_time(hh_mm: str) -> dict:
    hours, minutes = (int(part) for part in hh_mm.split(":")[:2])
    return {"hours": hours, "minutes": minutes}


def _event_from_extra(extra: dict) -> dict | None:
    """Google's ``event`` object from the flat keys (or the legacy dict)."""
    title = (extra.get("event_title") or "").strip()
    start_date = extra.get("event_start_date")
    end_date = extra.get("event_end_date")
    if not (title or start_date or end_date):
        legacy = extra.get("event")
        return legacy if isinstance(legacy, dict) and legacy else None
    if not (title and start_date and end_date):
        return None
    try:
        schedule = {
            "startDate": _google_date(start_date),
            "startTime": _google_time(extra.get("event_start_time") or DEFAULT_START_TIME),
            "endDate": _google_date(end_date),
            "endTime": _google_time(extra.get("event_end_time") or DEFAULT_END_TIME),
        }
    except (TypeError, ValueError):
        return None
    return {"title": title, "schedule": schedule}


def _offer_from_extra(extra: dict) -> dict | None:
    """Google's ``offer`` object from the flat keys (or the legacy dict)."""
    fields = {
        "couponCode": (extra.get("offer_coupon_code") or "").strip(),
        "redeemOnlineUrl": (extra.get("offer_redeem_url") or "").strip(),
        "termsConditions": (extra.get("offer_terms") or "").strip(),
    }
    offer = {k: v for k, v in fields.items() if v}
    if offer:
        return offer
    legacy = extra.get("offer")
    return legacy if isinstance(legacy, dict) and legacy else None


def _call_to_action_from_extra(extra: dict, topic_type: str) -> dict | None:
    """Google's ``callToAction``, or None. OFFER posts never carry one."""
    if topic_type == "OFFER":
        return None
    action_type = (extra.get("cta_type") or "").strip().upper()
    if action_type not in CTA_TYPES:  # also drops the deprecated GET_OFFER
        return None
    if action_type == "CALL":
        return {"actionType": "CALL"}
    url = (extra.get("cta_url") or "").strip()
    if not url:
        return None
    return {"actionType": action_type, "url": url}


def build_local_post_body(summary: str, extra: dict, media_urls: list[str] | None = None) -> dict:
    """The ``localPosts.create`` body for a STANDARD, EVENT or OFFER post.

    Raises a permanent ``PublishError`` when an EVENT or OFFER lacks the title
    and schedule Google requires, rather than letting Google reject it.
    """
    topic_type = (extra.get("topic_type") or "STANDARD").strip().upper()
    if topic_type not in TOPIC_TYPES:
        topic_type = "STANDARD"

    body: dict = {
        "languageCode": extra.get("language_code") or "en",
        "summary": summary,
        "topicType": topic_type,
    }
    if media_urls:
        body["media"] = [{"mediaFormat": "PHOTO", "sourceUrl": url} for url in media_urls]

    call_to_action = _call_to_action_from_extra(extra, topic_type)
    if call_to_action:
        body["callToAction"] = call_to_action

    if topic_type in ("EVENT", "OFFER"):
        event = _event_from_extra(extra)
        if not event:
            raise PublishError(
                f"A Google Business {topic_type.lower()} post needs a title and start and end dates",
                platform="Google Business",
                retryable=False,
            )
        body["event"] = event

    if topic_type == "OFFER":
        offer = _offer_from_extra(extra)
        if offer:
            body["offer"] = offer

    return body


# ----------------------------------------------------------------------
# Account insights helpers (Business Profile Performance API)
# ----------------------------------------------------------------------

PERFORMANCE_API = "https://businessprofileperformance.googleapis.com/v1"
#: ``raw.source`` marker on analytics rows written from the Performance API.
GBP_PERFORMANCE_SOURCE = "gbp_performance"

#: Performance API ``DailyMetric`` → analytics catalog key. The four
#: impression series are also summed into ``profile_views``. The deprecated
#: BUSINESS_CONVERSATIONS / BUSINESS_FOOD_ORDERS are deliberately not requested.
GBP_DAILY_METRICS: dict[str, str] = {
    "BUSINESS_IMPRESSIONS_DESKTOP_MAPS": "maps_views",
    "BUSINESS_IMPRESSIONS_MOBILE_MAPS": "maps_views",
    "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH": "search_views",
    "BUSINESS_IMPRESSIONS_MOBILE_SEARCH": "search_views",
    "WEBSITE_CLICKS": "website_clicks",
    "CALL_CLICKS": "calls",
    "BUSINESS_DIRECTION_REQUESTS": "directions",
    "BUSINESS_BOOKINGS": "bookings",
}
GBP_METRIC_KEYS: tuple[str, ...] = (
    "profile_views",
    "search_views",
    "maps_views",
    "website_clicks",
    "calls",
    "directions",
    "bookings",
)


@dataclass(frozen=True)
class GBPDailyMetrics:
    """One location-day: every ``GBP_METRIC_KEYS`` value (0 when absent)."""

    day: date
    metrics: dict[str, int]
    reported: bool = False


@dataclass(frozen=True)
class GBPSearchKeyword:
    """A monthly search term: an exact ``value``, or a ``threshold`` ("<N")."""

    keyword: str
    value: int | None = None
    threshold: int | None = None


def _location_resource(location_id: str) -> str:
    """``locations/{id}`` from a bare id, ``locations/{id}`` or a v4 path."""
    location_id = location_id.strip("/")
    if "locations/" in location_id:
        return "locations/" + location_id.split("locations/", 1)[1]
    return f"locations/{location_id}"


def _daily_metrics_params(start: date, end: date) -> dict:
    # httpx repeats a key whose value is a list: dailyMetrics=A&dailyMetrics=B.
    return {
        "dailyMetrics": list(GBP_DAILY_METRICS),
        "dailyRange.start_date.year": start.year,
        "dailyRange.start_date.month": start.month,
        "dailyRange.start_date.day": start.day,
        "dailyRange.end_date.year": end.year,
        "dailyRange.end_date.month": end.month,
        "dailyRange.end_date.day": end.day,
    }


def _to_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def _parse_daily_metrics(data: dict) -> list[GBPDailyMetrics]:
    by_day: dict[date, dict[str, int]] = {}
    reported: set[date] = set()
    for group in data.get("multiDailyMetricTimeSeries") or []:
        for series in group.get("dailyMetricTimeSeries") or []:
            key = GBP_DAILY_METRICS.get(series.get("dailyMetric", ""))
            if key is None:
                continue
            for point in (series.get("timeSeries") or {}).get("datedValues") or []:
                d = point.get("date") or {}
                try:
                    day = date(int(d["year"]), int(d["month"]), int(d["day"]))
                except (KeyError, TypeError, ValueError):
                    continue
                values = by_day.setdefault(day, dict.fromkeys(GBP_METRIC_KEYS, 0))
                if "value" in point:
                    reported.add(day)
                value = _to_int(point.get("value"))
                values[key] += value
                if key in ("maps_views", "search_views"):
                    values["profile_views"] += value
    return [GBPDailyMetrics(day=day, metrics=by_day[day], reported=day in reported) for day in sorted(by_day)]


def _parse_search_keywords(data: dict) -> list[GBPSearchKeyword]:
    out: list[GBPSearchKeyword] = []
    for row in data.get("searchKeywordsCounts") or []:
        keyword = (row.get("searchKeyword") or "").strip()
        insights = row.get("insightsValue") or {}
        if not keyword:
            continue
        if "value" in insights:
            out.append(GBPSearchKeyword(keyword=keyword, value=_to_int(insights["value"])))
        elif "threshold" in insights:
            out.append(GBPSearchKeyword(keyword=keyword, threshold=_to_int(insights["threshold"])))
    # Exact counts first (largest first), then thresholds (largest bound first).
    out.sort(key=lambda k: (k.value is None, -(k.value if k.value is not None else (k.threshold or 0))))
    return out


# ----------------------------------------------------------------------
# Channel insights (``GoogleBusinessProvider.get_channel_profile_extras``)
# ----------------------------------------------------------------------

VERIFICATIONS_API = "https://mybusinessverifications.googleapis.com/v1"


def verification_state(voice_of_merchant: dict) -> str:
    """Map a ``VoiceOfMerchantState`` to the contract's ``verification_state``.

    ``hasVoiceOfMerchant`` means the listing is verified and its edits go
    live. Otherwise Google names what is in the way: a guideline violation
    reads "suspended", a pending verification (or the wait after one)
    "pending", and anything else "unverified".
    https://developers.google.com/my-business/reference/verifications/rest/v1/VoiceOfMerchantState
    """
    if voice_of_merchant.get("hasVoiceOfMerchant"):
        return "verified"
    if "complyWithGuidelines" in voice_of_merchant:
        return "suspended"
    if (voice_of_merchant.get("verify") or {}).get("hasPendingVerification") or (
        "waitForVoiceOfMerchant" in voice_of_merchant
    ):
        return "pending"
    return "unverified"
