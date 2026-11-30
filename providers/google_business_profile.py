"""Google Business Profile *location* management (Business Information API v1).

``providers.google_business`` publishes local posts; this module reads and
edits the business profile itself: hours, special (holiday) hours, more hours,
open status, description, phone, website, categories and attributes, plus the
"Google updated this" diff Google keeps per location.

It is a thin, synchronous client bound to one location and one access token.
It knows nothing about Django: the caller (``apps.business_profiles.services``)
resolves credentials, refreshes the token and decides what to write. HTTP goes
through the provider's ``_request`` so every Google call shares one transport
(and one test seam, ``providers.base.httpx.Client``).

Facts about the API this client leans on:

- Every location edit is moderated and may sit "pending" before going live.
- Google allows only 10 edits per minute per location, so a caller batches
  every changed field into ONE ``patch_location`` call; ``updateMask`` names the
  top-level fields that call replaces.
- ``categories`` must carry ``primaryCategory`` and ``additionalCategories``
  together, and ``regularHours`` must exist before ``specialHours``.
- There is no accept/reject endpoint for Google's own updates: accepting is
  patching Google's value back, keeping ours is patching ours.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from .base import SocialProvider
from .exceptions import APIError, ProviderError, RateLimitError
from .google_errors import AUTH_REASONS, QUOTA_REASONS, google_error_message, google_error_reasons

logger = logging.getLogger(__name__)

BUSINESS_INFO_API = "https://mybusinessbusinessinformation.googleapis.com/v1"

#: Region and language for category and attribute metadata. DROIX's locations
#: are British; the API needs both to localise display names.
DEFAULT_REGION_CODE = "GB"
DEFAULT_LANGUAGE_CODE = "en"

#: Everything the business-profile page shows. ``metadata`` is read-only.
LOCATION_READ_MASK = ",".join(
    [
        "name",
        "title",
        "phoneNumbers",
        "websiteUri",
        "profile",
        "categories",
        "regularHours",
        "specialHours",
        "moreHours",
        "openInfo",
        "serviceArea",
        "labels",
        "storefrontAddress",
        "metadata",
    ]
)

#: Top-level location fields this app may write. Anything else in an update
#: mask is a programming error and is refused before it reaches Google.
EDITABLE_FIELDS = frozenset(
    {
        "title",
        "phoneNumbers",
        "websiteUri",
        "profile",
        "categories",
        "regularHours",
        "specialHours",
        "moreHours",
        "openInfo",
        "serviceArea",
        "labels",
    }
)

MAX_PAGES = 20


class BusinessProfileError(APIError):
    """A Business Information API failure, with a message fit to show a user.

    Stays an :class:`APIError` (``status_code`` included) so code that routes on
    the provider exception contract keeps working. ``is_auth`` says the token
    was refused (refresh or reconnect), ``is_rate_limited`` that Google's
    per-location edit limit or the project quota was hit.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reasons: Iterable[str] = (),
        field_violations: list[dict] | None = None,
        detail: str = "",
        **kwargs,
    ):
        self.reasons = set(reasons)
        self.field_violations = field_violations or []
        self.detail = detail
        super().__init__(message, status_code=status_code, **kwargs)

    @property
    def is_auth(self) -> bool:
        return self.status_code == 401 or bool(self.reasons & AUTH_REASONS)

    @property
    def is_rate_limited(self) -> bool:
        return self.status_code == 429 or bool(self.reasons & (QUOTA_REASONS | {"resource_exhausted"}))


def _field_violations(body: dict) -> list[dict]:
    """``google.rpc.BadRequest.fieldViolations`` from an error body."""
    error = (body or {}).get("error")
    if not isinstance(error, dict):
        return []
    violations: list[dict] = []
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        for violation in detail.get("fieldViolations") or []:
            if isinstance(violation, dict):
                violations.append(
                    {"field": str(violation.get("field", "")), "description": str(violation.get("description", ""))}
                )
    return violations


def _error_info_reasons(body: dict) -> set[str]:
    """``google.rpc.ErrorInfo.reason`` values (e.g. ``THROTTLED``), lower-cased."""
    error = (body or {}).get("error")
    if not isinstance(error, dict):
        return set()
    return {
        str(detail["reason"]).lower()
        for detail in error.get("details") or []
        if isinstance(detail, dict) and detail.get("reason")
    }


def describe_google_error(status_code: int | None, body: dict) -> BusinessProfileError:
    """Turn a Google error envelope into a :class:`BusinessProfileError`."""
    reasons = google_error_reasons(body) | _error_info_reasons(body)
    violations = _field_violations(body)
    detail = google_error_message(body)

    if status_code == 401 or reasons & AUTH_REASONS:
        message = "Google refused this connection's access. Reconnect the Google Business Profile account."
    elif status_code == 429 or reasons & (QUOTA_REASONS | {"resource_exhausted", "throttled"}):
        message = "Google's edit limit was reached (10 edits per minute per location). Wait a minute and try again."
    elif status_code == 403:
        message = (
            "Google refused the request: this Google account cannot manage this location "
            "(or the Business Profile API is not enabled for the app)."
        )
    elif status_code == 404:
        message = "Google could not find this location. It may have been removed or moved to another account."
    elif status_code == 400 and violations:
        parts = [f"{v['field'] or 'request'}: {v['description']}".strip(": ") for v in violations]
        message = "Google rejected the change. " + "; ".join(parts)
    elif status_code == 400:
        message = f"Google rejected the change. {detail}".strip()
    elif status_code == 409 or "aborted" in reasons:
        message = "The location changed on Google while saving. Sync and try again."
    elif status_code is not None and status_code >= 500:
        message = "Google Business Profile is having trouble right now. Try again in a few minutes."
    else:
        message = f"Google Business Profile error{f' {status_code}' if status_code else ''}. {detail}".strip()

    return BusinessProfileError(
        message,
        status_code=status_code,
        reasons=reasons,
        field_violations=violations,
        detail=detail,
        platform="Google Business",
        raw_response=body,
        retryable=bool(status_code and (status_code >= 500 or status_code == 429)),
    )


def normalize_mask(mask: str | Iterable[str] | None) -> list[str]:
    """A field mask as a sorted list of *top-level* camelCase field names.

    Google answers masks as one comma-separated string, sometimes in
    snake_case (``phone_numbers.primary_phone``). Edits here work on whole
    top-level fields, so ``profile.description`` collapses to ``profile``.
    """
    if not mask:
        return []
    items = mask.split(",") if isinstance(mask, str) else list(mask)
    fields: set[str] = set()
    for item in items:
        head = str(item).strip().split(".")[0]
        if not head:
            continue
        first, *rest = head.split("_")
        fields.add(first + "".join(part[:1].upper() + part[1:] for part in rest))
    return sorted(fields)


class BusinessProfileClient:
    """One Google Business Profile location, seen through one access token.

    ``provider`` is any configured :class:`SocialProvider` (normally the
    ``google_business`` one); only its ``_request`` helper is used.
    ``location_name`` is the API resource name, ``locations/{id}``.
    """

    def __init__(
        self,
        provider: SocialProvider,
        access_token: str,
        location_name: str,
        *,
        region_code: str = DEFAULT_REGION_CODE,
        language_code: str = DEFAULT_LANGUAGE_CODE,
    ):
        if not location_name.startswith("locations/"):
            raise ValueError(f"Expected a 'locations/{{id}}' resource name, got {location_name!r}")
        self.provider = provider
        self.access_token = access_token
        self.location_name = location_name
        self.region_code = region_code
        self.language_code = language_code

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _call(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        url = f"{BUSINESS_INFO_API}/{path}"
        try:
            response = self.provider._request(method, url, access_token=self.access_token, params=params, json=json)
        except BusinessProfileError:
            raise
        except RateLimitError as exc:
            raise describe_google_error(429, exc.raw_response) from exc
        except ProviderError as exc:
            raise describe_google_error(getattr(exc, "status_code", None), exc.raw_response) from exc
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _paginate(self, path: str, params: dict, key: str) -> list[dict]:
        items: list[dict] = []
        page_params = dict(params)
        for _ in range(MAX_PAGES):
            data = self._call("GET", path, params=page_params)
            items.extend(item for item in data.get(key) or [] if isinstance(item, dict))
            token = data.get("nextPageToken")
            if not token:
                break
            page_params = {**params, "pageToken": token}
        return items

    # ------------------------------------------------------------------
    # Location
    # ------------------------------------------------------------------

    def get_location(self, read_mask: str = LOCATION_READ_MASK) -> dict:
        """``GET locations/{id}?readMask=...`` — our (the merchant's) version."""
        return self._call("GET", self.location_name, params={"readMask": read_mask})

    def patch_location(
        self, fields: dict[str, Any], update_mask: Iterable[str], *, validate_only: bool = False
    ) -> dict:
        """``PATCH locations/{id}`` replacing the top-level fields in ``update_mask``.

        A field named in the mask but absent from ``fields`` (or ``None``) is cleared, which
        is how Google expresses "remove". Fields outside :data:`EDITABLE_FIELDS`
        are refused here rather than sent.
        """
        mask = list(dict.fromkeys(update_mask))
        if not mask:
            raise ValueError("update_mask must name at least one field")
        unknown = [f for f in mask if f not in EDITABLE_FIELDS]
        if unknown:
            raise ValueError(f"Not editable through this client: {', '.join(unknown)}")
        body = {key: fields[key] for key in mask if fields.get(key) is not None}
        params = {"updateMask": ",".join(mask), "validateOnly": "true" if validate_only else "false"}
        return self._call("PATCH", self.location_name, params=params, json=body)

    def get_google_updated(self, read_mask: str = LOCATION_READ_MASK) -> dict:
        """``GET locations/{id}:getGoogleUpdated`` with masks normalised.

        Returns ``{"location": {...}, "diff_mask": [...], "pending_mask": [...]}``:
        Google's version of the location, the fields where Google's version
        differs from ours, and the fields where our edits await moderation.
        """
        data = self._call("GET", f"{self.location_name}:getGoogleUpdated", params={"readMask": read_mask})
        return {
            "location": data.get("location") or {},
            "diff_mask": normalize_mask(data.get("diffMask")),
            "pending_mask": normalize_mask(data.get("pendingMask")),
        }

    # ------------------------------------------------------------------
    # Attributes
    # ------------------------------------------------------------------

    def get_attributes(self) -> list[dict]:
        """``GET locations/{id}/attributes`` — the values set on this location."""
        data = self._call("GET", f"{self.location_name}/attributes")
        return [a for a in data.get("attributes") or [] if isinstance(a, dict)]

    def update_attributes(self, attributes: list[dict], attribute_mask: Iterable[str]) -> list[dict]:
        """``PATCH locations/{id}/attributes?attributeMask=...``.

        An attribute named in the mask but missing from ``attributes`` is
        deleted on Google; deprecated ones are silently ignored by Google.
        """
        mask = list(dict.fromkeys(attribute_mask))
        if not mask:
            raise ValueError("attribute_mask must name at least one attribute")
        masked = set(mask)
        body = {
            "name": f"{self.location_name}/attributes",
            "attributes": [a for a in attributes if a.get("name") in masked],
        }
        data = self._call(
            "PATCH",
            f"{self.location_name}/attributes",
            params={"attributeMask": ",".join(mask)},
            json=body,
        )
        return [a for a in data.get("attributes") or [] if isinstance(a, dict)]

    def list_available_attributes(self) -> list[dict]:
        """``GET attributes?parent=locations/{id}`` — attribute metadata, all pages.

        Only ``parent``: Google rejects ``languageCode``/``regionCode`` with it
        ("Field must not be set when parent is set"); those go with
        ``categoryName`` lookups, and the location already implies both.
        """
        return self._paginate(
            "attributes",
            {"parent": self.location_name, "pageSize": 200},
            "attributeMetadata",
        )

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------

    def search_categories(self, query: str, *, page_size: int = 20) -> list[dict]:
        """``GET categories?filter=displayName=...`` — first page of matches."""
        query = (query or "").strip()
        if not query:
            return []
        data = self._call(
            "GET",
            "categories",
            params={
                "regionCode": self.region_code,
                "languageCode": self.language_code,
                "filter": f"displayName={query}",
                "view": "BASIC",
                "pageSize": page_size,
            },
        )
        return [c for c in data.get("categories") or [] if isinstance(c, dict)]

    def batch_get_categories(self, names: Iterable[str]) -> list[dict]:
        """``GET categories:batchGet?names=...&view=FULL`` — includes ``moreHoursTypes``."""
        names = [n for n in dict.fromkeys(names) if n]
        if not names:
            return []
        data = self._call(
            "GET",
            "categories:batchGet",
            params={
                "names": names,
                "regionCode": self.region_code,
                "languageCode": self.language_code,
                "view": "FULL",
            },
        )
        return [c for c in data.get("categories") or [] if isinstance(c, dict)]

    def more_hours_types(self, category_names: Iterable[str]) -> list[dict]:
        """The ``moreHoursTypes`` valid for these categories, de-duplicated by id."""
        seen: dict[str, dict] = {}
        for category in self.batch_get_categories(category_names):
            for hours_type in category.get("moreHoursTypes") or []:
                type_id = hours_type.get("hoursTypeId")
                if type_id and type_id not in seen:
                    seen[type_id] = {
                        "hoursTypeId": type_id,
                        "displayName": hours_type.get("localizedDisplayName")
                        or hours_type.get("displayName")
                        or type_id,
                    }
        return sorted(seen.values(), key=lambda t: t["displayName"])
