"""Google Business Profile API provider implementation."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlencode

from .base import SocialProvider
from .exceptions import OAuthError, PublishError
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
#: Location fields read by ``get_profile``. ``locations.list`` requires a mask.
LOCATION_READ_MASK = "name,title,storefrontAddress,phoneNumbers"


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
        resp = self._request(
            "GET",
            f"{ACCOUNTS_API}/accounts",
            access_token=access_token,
        )
        return [a["name"] for a in resp.json().get("accounts", []) if a.get("name")]

    def _list_locations(self, access_token: str, account_id: str) -> list[dict]:
        """Return the locations of one account (first page, up to 100)."""
        resp = self._request(
            "GET",
            f"{BUSINESS_INFO_API}/{account_id}/locations",
            access_token=access_token,
            # The Business Information API rejects locations.list without a
            # readMask (400 INVALID_ARGUMENT, "read_mask: Field is required").
            params={"readMask": LOCATION_READ_MASK, "pageSize": 100},
        )
        return resp.json().get("locations", [])

    def _find_location(self, access_token: str, wanted: str | None = None) -> tuple[str, dict] | None:
        """Return ``(account name, location)``, or None if no account has one.

        Every account is checked, not just the first: the account Google lists
        first is usually the user's personal one, while the business often
        belongs to a location group (business account). With ``wanted`` (a
        ``locations/123`` name) only that location matches.
        """
        configured = self.credentials.get("account_id")
        accounts = [configured] if configured else self._list_accounts(access_token)
        if not accounts:
            raise PublishError(
                "No Google Business accounts found",
                platform=self.platform_name,
            )
        for account_id in accounts:
            for location in self._list_locations(access_token, account_id):
                if not wanted or location.get("name") == wanted:
                    return account_id, location
        return None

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
        """Fetch the Google Business account and primary location info."""
        found = self._find_location(access_token)
        if found:
            account_id, loc = found
            name = loc.get("title", loc.get("name", ""))
            address_obj = loc.get("storefrontAddress", {})
            address_lines = address_obj.get("addressLines", [])
            address = ", ".join(address_lines) if address_lines else ""
            phone = loc.get("phoneNumbers", {}).get("primaryPhone", "")
            return AccountProfile(
                platform_id=loc.get("name", account_id),
                name=name,
                handle=None,
                extra={"address": address, "phone": phone, "account_id": account_id},
            )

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
