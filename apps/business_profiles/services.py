"""Read, cache and edit Google Business Profile locations.

Every write follows the same path (:func:`apply_location_changes`):

1. drop fields whose new value equals what Google already has;
2. refuse when this location already spent Google's 10 edits a minute;
3. ``validateOnly`` the patch, then send it for real, as ONE call carrying
   every changed field;
4. record a :class:`ProfileChange` and re-sync the snapshot, which tells us
   whether Google applied the edit or holds it for moderation.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import httpx
from django.db import transaction
from django.utils import timezone

from apps.social_accounts.models import SocialAccount
from providers.google_business_profile import (
    EDITABLE_FIELDS,
    BusinessProfileClient,
    BusinessProfileError,
)

from . import hours as hours_lib
from .models import LocationSnapshot, ProfileChange

logger = logging.getLogger(__name__)


GBP_PLATFORM = "google_business"
#: Refresh the access token when it expires within this window (Google tokens live an hour).
TOKEN_REFRESH_WINDOW = timedelta(minutes=5)
#: Attribute metadata and more-hours types change rarely; re-read them this often.
METADATA_MAX_AGE = timedelta(days=7)
#: Google's hard limit, per location, which cannot be raised.
EDITS_PER_MINUTE = 10
MAX_DESCRIPTION_LENGTH = 750
MAX_ADDITIONAL_CATEGORIES = 9
OPEN_STATUSES = ("OPEN", "CLOSED_TEMPORARILY", "CLOSED_PERMANENTLY")

FIELD_LABELS = {
    "title": "Business name",
    "phoneNumbers": "Phone",
    "websiteUri": "Website",
    "profile": "Description",
    "categories": "Categories",
    "regularHours": "Opening hours",
    "specialHours": "Holiday hours",
    "moreHours": "More hours",
    "openInfo": "Open status",
    "serviceArea": "Service area",
    "labels": "Labels",
    "storefrontAddress": "Address",
    "latlng": "Map pin",
    "attributes": "Attributes",
}

SUPPORTED_ATTRIBUTE_TYPES = ("BOOL", "ENUM", "URL", "REPEATED_ENUM")
_URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$", re.IGNORECASE)


class ProfileUpdateError(Exception):
    """A failure with a message that can be shown to the user as-is."""


# ---------------------------------------------------------------------------
# Accounts, credentials and the client
# ---------------------------------------------------------------------------


def is_location_account(account: SocialAccount) -> bool:
    return account.platform == GBP_PLATFORM and (account.account_platform_id or "").startswith("locations/")


def location_accounts(workspace_id):
    """The workspace's GBP accounts that are a location (``locations/{id}``)."""
    return (
        SocialAccount.objects.for_workspace(workspace_id)
        .filter(platform=GBP_PLATFORM, account_platform_id__startswith="locations/")
        .order_by("account_name")
    )


def _provider(account: SocialAccount):
    from apps.publisher.engine import _resolve_publish_credentials
    from providers import get_provider

    return get_provider(account.platform, _resolve_publish_credentials(account))


def _access_token(account: SocialAccount, provider, *, force: bool = False) -> str:
    """A usable token: refreshed when about to expire, or always with ``force``."""
    if not account.oauth_refresh_token:
        if force:
            raise ProfileUpdateError("Google refused this connection's access. Reconnect the account.")
        return account.oauth_access_token
    if force or account.token_expires_within(TOKEN_REFRESH_WINDOW):
        try:
            return account.refresh_oauth_token(provider, enqueue_backfill=False)
        except Exception as exc:
            logger.warning("Google Business token refresh failed for %s: %s", account.pk, exc)
            if force:
                raise ProfileUpdateError(
                    "Google refused to renew this connection's access. Reconnect the account."
                ) from exc
    return account.oauth_access_token


def call_google[T](account: SocialAccount, work: Callable[[BusinessProfileClient], T]) -> T:
    """Run ``work`` with a client for ``account``; refresh the token once on a 401."""
    if not is_location_account(account):
        raise ProfileUpdateError("This account is not a Google Business Profile location.")
    provider = _provider(account)
    client = BusinessProfileClient(provider, _access_token(account, provider), account.account_platform_id)
    try:
        try:
            return work(client)
        except BusinessProfileError as exc:
            if not exc.is_auth or not account.oauth_refresh_token:
                raise
        client.access_token = _access_token(account, provider, force=True)
        return work(client)
    except httpx.HTTPError as exc:
        raise ProfileUpdateError("Could not reach Google Business Profile. Try again in a moment.") from exc


# ---------------------------------------------------------------------------
# Snapshots and sync
# ---------------------------------------------------------------------------


def get_snapshot(account: SocialAccount) -> LocationSnapshot:
    snapshot, _ = LocationSnapshot.objects.get_or_create(
        social_account=account, defaults={"workspace_id": account.workspace_id}
    )
    return snapshot


def _category_names(location: dict) -> list[str]:
    categories = location.get("categories") or {}
    names = [(categories.get("primaryCategory") or {}).get("name")]
    names += [c.get("name") for c in categories.get("additionalCategories") or []]
    return [n for n in names if n]


def sync_location(account: SocialAccount, *, force_metadata: bool = False) -> LocationSnapshot:
    """Refresh the snapshot from Google. Records and re-raises a failure.

    The location itself and Google's diff are required; attributes and the
    rarely-changing metadata are best-effort so one unsupported endpoint does
    not hide the hours.
    """
    snapshot = get_snapshot(account)
    now = timezone.now()

    def work(client: BusinessProfileClient) -> dict:
        result: dict[str, Any] = {"location": client.get_location(), "updated": client.get_google_updated()}
        try:
            result["attributes"] = client.get_attributes()
        except BusinessProfileError as exc:
            if exc.is_auth:
                raise
            logger.info("Attributes unavailable for %s: %s", account.pk, exc)
        names = _category_names(result["location"])
        key = ",".join(names)
        stale = snapshot.metadata_synced_at is None or snapshot.metadata_synced_at < now - METADATA_MAX_AGE
        if force_metadata or stale or key != snapshot.metadata_category_key:
            try:
                result["attribute_metadata"] = client.list_available_attributes()
                result["more_hours_types"] = client.more_hours_types(names)
                result["metadata_key"] = key
            except BusinessProfileError as exc:
                if exc.is_auth:
                    raise
                logger.info("Profile metadata unavailable for %s: %s", account.pk, exc)
        return result

    try:
        result = call_google(account, work)
    except (BusinessProfileError, ProfileUpdateError) as exc:
        snapshot.sync_error = str(exc)
        snapshot.save(update_fields=["sync_error"])
        raise

    snapshot.location = result["location"]
    snapshot.google_location = result["updated"]["location"]
    snapshot.diff_mask = result["updated"]["diff_mask"]
    snapshot.pending_mask = result["updated"]["pending_mask"]
    if "attributes" in result:
        snapshot.attributes = result["attributes"]
    if "metadata_key" in result:
        snapshot.attribute_metadata = result["attribute_metadata"]
        snapshot.more_hours_types = result["more_hours_types"]
        snapshot.metadata_category_key = result["metadata_key"]
        snapshot.metadata_synced_at = now
    snapshot.last_synced_at = now
    snapshot.sync_error = ""
    snapshot.save()
    reconcile_changes(snapshot)
    return snapshot


def ensure_synced(account: SocialAccount) -> LocationSnapshot:
    snapshot = get_snapshot(account)
    if snapshot.last_synced_at is None:
        snapshot = sync_location(account)
    return snapshot


# ---------------------------------------------------------------------------
# Comparing values
# ---------------------------------------------------------------------------


def _canonical(value: Any) -> Any:
    """Drop empty/zero leaves so ``{"hours": 9, "minutes": 0}`` equals ``{"hours": 9}``."""
    if isinstance(value, dict):
        cleaned = {k: _canonical(v) for k, v in value.items()}
        return {k: v for k, v in cleaned.items() if v not in (None, "", 0, False, [], {})}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    return value


def comparable(field_name: str, value: Any) -> Any:
    """What matters about a field when deciding whether it changed."""
    if field_name == "categories" and isinstance(value, dict):
        return {
            "primary": (value.get("primaryCategory") or {}).get("name"),
            "additional": sorted(c.get("name", "") for c in value.get("additionalCategories") or []),
        }
    if field_name == "openInfo" and isinstance(value, dict):
        value = {k: v for k, v in value.items() if k != "canReopen"}
    if field_name == "specialHours" and isinstance(value, dict):
        periods = value.get("specialHourPeriods") or []
        return {"specialHourPeriods": sorted((_canonical(p) for p in periods), key=repr)}
    if field_name == "regularHours" and isinstance(value, dict):
        return {"periods": sorted((_canonical(p) for p in value.get("periods") or []), key=repr)}
    if field_name == "moreHours" and isinstance(value, list):
        return sorted(
            (
                {
                    "hoursTypeId": m.get("hoursTypeId"),
                    "periods": sorted(map(repr, map(_canonical, m.get("periods") or []))),
                }
                for m in value
            ),
            key=repr,
        )
    return _canonical(value)


def same_value(field_name: str, a: Any, b: Any) -> bool:
    return comparable(field_name, a) == comparable(field_name, b)


def reconcile_changes(snapshot: LocationSnapshot) -> None:
    """Settle pending changes against the freshly synced snapshot."""
    pending_fields = set(snapshot.pending_mask)
    for change in ProfileChange.objects.filter(
        social_account_id=snapshot.social_account_id, status=ProfileChange.Status.PENDING
    ):
        if set(change.fields) & pending_fields:
            continue
        if all(same_value(f, snapshot.location.get(f), change.after.get(f)) for f in change.fields):
            change.status = ProfileChange.Status.ACCEPTED
            change.message = ""
        else:
            change.status = ProfileChange.Status.REJECTED
            change.message = (
                "Google's current value differs from this edit: it was rejected in moderation or changed since."
            )
        change.save(update_fields=["status", "message", "updated_at"])


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _check_edit_budget(account: SocialAccount) -> None:
    recent = (
        ProfileChange.objects.filter(social_account=account, created_at__gte=timezone.now() - timedelta(minutes=1))
        .exclude(status=ProfileChange.Status.ERROR)
        .count()
    )
    if recent >= EDITS_PER_MINUTE:
        raise ProfileUpdateError(
            "Google allows 10 edits per minute per location and this one has used them. Wait a minute and try again."
        )


def _log_error(account, user, kind, fields, before, after, message) -> None:
    ProfileChange.objects.create(
        workspace_id=account.workspace_id,
        social_account=account,
        user=user,
        kind=kind,
        fields=fields,
        before=before,
        after=after,
        status=ProfileChange.Status.ERROR,
        message=message,
    )


def apply_location_changes(
    account: SocialAccount,
    user,
    changes: dict[str, Any],
    *,
    kind: str,
    force: bool = False,
) -> ProfileChange | None:
    """Validate, then write ``changes`` (top-level field -> value) in ONE patch.

    A value of ``None`` clears the field. Unchanged fields are dropped unless
    ``force`` (used to re-assert our value over Google's). Returns the change
    record, or ``None`` when nothing differed.
    """
    snapshot = ensure_synced(account)
    current = snapshot.location
    unknown = set(changes) - EDITABLE_FIELDS
    if unknown:
        raise ProfileUpdateError(f"{', '.join(sorted(unknown))} cannot be edited here.")
    changed = {k: v for k, v in changes.items() if force or not same_value(k, current.get(k), v)}
    if not changed:
        return None
    _check_edit_budget(account)

    mask = sorted(changed)
    before = {k: current.get(k) for k in mask}

    def work(client: BusinessProfileClient) -> dict:
        client.patch_location(changed, mask, validate_only=True)
        return client.patch_location(changed, mask)

    try:
        response = call_google(account, work)
    except (BusinessProfileError, ProfileUpdateError) as exc:
        _log_error(account, user, kind, mask, before, changed, str(exc))
        raise ProfileUpdateError(str(exc)) from exc

    # Google answers with the location as stored, in its own normal form
    # (formatted phone numbers and so on); compare against that later.
    after = {k: response.get(k, changed[k]) for k in mask}
    with transaction.atomic():
        ProfileChange.objects.filter(social_account=account, status=ProfileChange.Status.PENDING).filter(
            fields__has_any_keys=mask
        ).update(status=ProfileChange.Status.SUPERSEDED, updated_at=timezone.now())
        change = ProfileChange.objects.create(
            workspace_id=account.workspace_id,
            social_account=account,
            user=user,
            kind=kind,
            fields=mask,
            before=before,
            after=after,
            status=ProfileChange.Status.PENDING,
        )
    try:
        sync_location(account)
    except (BusinessProfileError, ProfileUpdateError) as exc:
        logger.info("Post-edit sync failed for %s: %s", account.pk, exc)
        snapshot.location = {**snapshot.location, **{k: v for k, v in after.items() if v is not None}}
        snapshot.save(update_fields=["location"])
    change.refresh_from_db()
    return change


# ---------------------------------------------------------------------------
# Building values from the forms
# ---------------------------------------------------------------------------


def build_hours_changes(location: dict, *, regular_days, more_hours, open_status, valid_more_hours_types=None) -> dict:
    """The ``regularHours``/``moreHours``/``openInfo`` patch for the hours form."""
    changes: dict[str, Any] = {"regularHours": hours_lib.build_regular_hours(regular_days)}
    if not changes["regularHours"]["periods"] and (location.get("specialHours") or {}).get("specialHourPeriods"):
        raise ProfileUpdateError("Google needs regular hours while holiday hours are set. Open at least one day.")
    if more_hours is not None:
        changes["moreHours"] = hours_lib.build_more_hours(more_hours, valid_more_hours_types) or None
    if open_status:
        if open_status not in OPEN_STATUSES:
            raise ProfileUpdateError("Choose a valid open status.")
        open_info = {k: v for k, v in (location.get("openInfo") or {}).items() if k != "canReopen"}
        open_info["status"] = open_status
        changes["openInfo"] = open_info
    return changes


def build_info_changes(
    location: dict,
    *,
    description: str,
    primary_phone: str,
    website: str,
    primary_category: str,
    additional_categories: list[str],
) -> dict:
    """The ``profile``/``phoneNumbers``/``websiteUri``/``categories`` patch."""
    description = (description or "").strip()
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise ProfileUpdateError(f"The description is {len(description)} characters; Google allows 750.")
    website = (website or "").strip()
    if website and not _URL_RE.match(website):
        raise ProfileUpdateError("The website must be a full address starting with http:// or https://.")

    phones = location.get("phoneNumbers") or {}
    additional_phones = phones.get("additionalPhones") or []
    primary_phone = (primary_phone or "").strip()
    phone_numbers: dict | None = None
    if primary_phone or additional_phones:
        phone_numbers = {"primaryPhone": primary_phone}
        if additional_phones:
            phone_numbers["additionalPhones"] = additional_phones

    changes: dict[str, Any] = {
        "profile": {"description": description} if description else None,
        "phoneNumbers": phone_numbers,
        "websiteUri": website or None,
    }

    primary_category = (primary_category or "").strip()
    additional = [c.strip() for c in additional_categories if c and c.strip()]
    if primary_category or additional:
        if not primary_category:
            raise ProfileUpdateError("Choose a primary category.")
        additional = [c for c in dict.fromkeys(additional) if c != primary_category]
        if len(additional) > MAX_ADDITIONAL_CATEGORIES:
            raise ProfileUpdateError(f"Google allows up to {MAX_ADDITIONAL_CATEGORIES} additional categories.")
        for name in [primary_category, *additional]:
            if not name.startswith("categories/"):
                raise ProfileUpdateError(f"'{name}' is not a Google category.")
        # Primary and additional categories are always written together.
        changes["categories"] = {
            "primaryCategory": {"name": primary_category},
            "additionalCategories": [{"name": n} for n in additional],
        }
    return changes


def apply_holiday_hours(account: SocialAccount, user, entries: list[dict]) -> tuple[ProfileChange | None, list[str]]:
    """Merge holiday entries into the location's special hours and write them."""
    snapshot = ensure_synced(account)
    try:
        special = hours_lib.build_special_hours(
            snapshot.location.get("specialHours"), entries, snapshot.location.get("regularHours")
        )
    except hours_lib.HoursError as exc:
        raise ProfileUpdateError(str(exc)) from exc
    warnings = hours_lib.long_closure_warnings(special)
    value = special if special["specialHourPeriods"] else None
    change = apply_location_changes(account, user, {"specialHours": value}, kind=ProfileChange.Kind.HOLIDAYS)
    return change, warnings


@dataclass
class BulkResult:
    account: SocialAccount
    change: ProfileChange | None = None
    error: str = ""
    warnings: list[str] = field(default_factory=list)


def apply_holiday_hours_bulk(accounts, user, entries: list[dict]) -> list[BulkResult]:
    """One patch per location; "normal" uses each location's own regular hours."""
    results = []
    for account in accounts:
        try:
            sync_location(account)
            change, warnings = apply_holiday_hours(account, user, entries)
            results.append(BulkResult(account, change, warnings=warnings))
        except (ProfileUpdateError, BusinessProfileError) as exc:
            results.append(BulkResult(account, error=str(exc)))
    return results


def resolve_google_update(account: SocialAccount, user, field_name: str, action: str) -> ProfileChange | None:
    """Accept Google's value for a field (patch it back) or keep ours (re-patch ours)."""
    snapshot = ensure_synced(account)
    if field_name not in snapshot.diff_mask:
        raise ProfileUpdateError("Google's value no longer differs for this field. Sync to refresh.")
    if field_name not in EDITABLE_FIELDS:
        raise ProfileUpdateError(
            f"{FIELD_LABELS.get(field_name, field_name)} cannot be changed here; review it in Google Business Profile."
        )
    if action == "accept":
        value, kind = snapshot.google_location.get(field_name), ProfileChange.Kind.ACCEPT_GOOGLE
    elif action == "keep":
        value, kind = snapshot.location.get(field_name), ProfileChange.Kind.KEEP_OURS
    else:
        raise ProfileUpdateError("Unknown action.")
    return apply_location_changes(account, user, {field_name: value}, kind=kind, force=True)


# ---------------------------------------------------------------------------
# Attributes
# ---------------------------------------------------------------------------


#: The form field marker for list-valued attributes, so "nothing ticked" still
#: reaches the server (an unticked checkbox sends nothing at all).
ATTRIBUTE_LIST_MARKER = "__present__"

#: Groups shown first, in this order; any others follow alphabetically.
_ATTRIBUTE_GROUP_ORDER = (
    "From the business",
    "Service options",
    "Payments",
    "Place page URLs",
    "Place page attributes",
    "Accessibility",
    "Amenities",
    "Parking",
)

AttributeValue = str | list[str]


def _is_list_attribute(meta: dict) -> bool:
    value_type = meta.get("valueType")
    return value_type == "REPEATED_ENUM" or (value_type == "URL" and bool(meta.get("repeatable")))


def _attribute_value(attribute: dict | None, meta: dict | None = None) -> AttributeValue:
    """A stored attribute in the form's canonical shape.

    BOOL and ENUM are strings ("" = not set); URL is a string, or a list of
    strings when the attribute is repeatable; REPEATED_ENUM is the sorted list
    of values that are set.
    """
    value_type = (attribute or {}).get("valueType") or (meta or {}).get("valueType")
    as_list = _is_list_attribute(meta or attribute or {})
    if value_type == "REPEATED_ENUM":
        if not attribute:
            return []
        return sorted(str(v) for v in (attribute.get("repeatedEnumValue") or {}).get("setValues") or [])
    if value_type == "URL":
        uris = [str((u or {}).get("uri", "")) for u in (attribute or {}).get("uriValues") or []]
        uris = [u for u in uris if u]
        return uris if as_list else (uris[0] if uris else "")
    values = (attribute or {}).get("values") or []
    if not values:
        return ""
    if value_type == "BOOL":
        return "true" if values[0] is True else "false"
    return str(values[0])


def _option_label(meta: dict, value: str) -> str:
    for option in meta.get("valueMetadata") or []:
        if str(option.get("value")) == value:
            return str(option.get("displayName") or value)
    return value


def _summary(meta: dict, value: AttributeValue) -> str:
    """Short human text for a value, for read-only views and the change log."""
    if not value:
        return "Not set"
    value_type = meta.get("valueType")
    if value_type == "BOOL":
        return "Yes" if value == "true" else "No"
    if isinstance(value, list):
        if value_type == "REPEATED_ENUM":
            return ", ".join(_option_label(meta, v) for v in value)
        return ", ".join(value)
    if value_type == "ENUM":
        return _option_label(meta, value)
    return value


def _group_sort_key(name: str) -> tuple[int, str]:
    try:
        return (_ATTRIBUTE_GROUP_ORDER.index(name), name)
    except ValueError:
        return (len(_ATTRIBUTE_GROUP_ORDER), name)


def attribute_fields(snapshot: LocationSnapshot) -> tuple[list[dict], int]:
    """Editable attributes grouped for the form, and how many were skipped.

    Every value type Google offers is editable (BOOL, ENUM, URL, repeatable
    URL, REPEATED_ENUM); ``skipped`` only counts types Google may add later.
    """
    current = {a.get("name"): a for a in snapshot.attributes or []}
    groups: dict[str, list[dict[str, Any]]] = {}
    skipped = 0
    for meta in snapshot.attribute_metadata or []:
        name = meta.get("parent") or meta.get("name")
        if not name or meta.get("deprecated") or meta.get("isDeprecated"):
            continue
        value_type = meta.get("valueType")
        if value_type not in SUPPORTED_ATTRIBUTE_TYPES:
            skipped += 1
            continue
        value = _attribute_value(current.get(name), meta)
        options = [
            {"value": str(v.get("value")), "label": v.get("displayName") or str(v.get("value"))}
            for v in meta.get("valueMetadata") or []
        ]
        item: dict[str, Any] = {
            "name": name,
            "slug": name.split("/")[-1],
            "label": meta.get("displayName") or name.split("/")[-1].replace("_", " ").capitalize(),
            "type": value_type,
            "repeatable": _is_list_attribute(meta),
            "value": value,
            "is_set": bool(value),
            "summary": _summary(meta, value),
            "options": options,
            # Few choices read better as pills than as a dropdown.
            "as_pills": value_type == "ENUM" and len(options) <= 4,
            "links_json": json.dumps(value) if isinstance(value, list) and value_type == "URL" else "[]",
        }
        groups.setdefault(meta.get("groupDisplayName") or "Other", []).append(item)
    ordered: list[dict[str, Any]] = []
    for group_name in sorted(groups, key=_group_sort_key):
        fields = groups[group_name]
        # Google names some pairs the same, e.g. "Credit cards" (yes/no) and
        # "Credit cards" (which networks). Tell the multi-choice one apart.
        labels = [str(f["label"]) for f in fields]
        for f in fields:
            if f["type"] == "REPEATED_ENUM" and labels.count(str(f["label"])) > 1:
                f["label"] = f"{f['label']} accepted"
        fields = sorted(fields, key=lambda item: str(item["label"]))
        ordered.append(
            {
                "group": group_name,
                "fields": fields,
                "set_count": sum(1 for f in fields if f["is_set"]),
                "total": len(fields),
            }
        )
    return ordered, skipped


def _clean_list(raw: AttributeValue | None) -> list[str]:
    items = raw if isinstance(raw, list) else [raw or ""]
    seen: list[str] = []
    for item in items:
        item = (item or "").strip()
        if item and item != ATTRIBUTE_LIST_MARKER and item not in seen:
            seen.append(item)
    return seen


def _clean_scalar(raw: AttributeValue | None) -> str:
    if isinstance(raw, list):
        raw = raw[-1] if raw else ""
    return (raw or "").strip()


def build_attribute_updates(
    snapshot: LocationSnapshot, submitted: dict[str, AttributeValue]
) -> tuple[list[dict], list[str]]:
    """``(attributes, attribute_mask)`` for the submitted values that differ.

    ``submitted`` maps attribute name to the form value: a string for BOOL,
    ENUM and single URLs ("" = unset), a list for repeatable URLs and
    REPEATED_ENUM (empty = unset). An attribute in the mask but absent from
    the list is deleted on Google.
    """
    meta_by_name = {(m.get("parent") or m.get("name")): m for m in snapshot.attribute_metadata or []}
    current = {a.get("name"): a for a in snapshot.attributes or []}
    attributes: list[dict] = []
    mask: list[str] = []
    for name, raw in submitted.items():
        meta = meta_by_name.get(name)
        if not meta or meta.get("valueType") not in SUPPORTED_ATTRIBUTE_TYPES:
            continue
        label = meta.get("displayName", name)
        value_type = meta["valueType"]
        before = _attribute_value(current.get(name), meta)

        if value_type == "REPEATED_ENUM":
            allowed = {str(v.get("value")) for v in meta.get("valueMetadata") or []}
            chosen = sorted(_clean_list(raw))
            if any(v not in allowed for v in chosen):
                raise ProfileUpdateError(f"{label}: choose from the listed options.")
            if chosen == before:
                continue
            mask.append(name)
            previous_unset = (current.get(name) or {}).get("repeatedEnumValue", {}).get("unsetValues") or []
            unset = sorted(str(v) for v in previous_unset if str(v) not in chosen)
            if chosen or unset:
                attributes.append(
                    {
                        "name": name,
                        "valueType": "REPEATED_ENUM",
                        "repeatedEnumValue": {"setValues": chosen, "unsetValues": unset},
                    }
                )
            continue

        if value_type == "URL":
            uris = _clean_list(raw)
            if not _is_list_attribute(meta) and len(uris) > 1:
                raise ProfileUpdateError(f"{label}: only one link is allowed.")
            for uri in uris:
                if not _URL_RE.match(uri):
                    raise ProfileUpdateError(f"{label}: enter a full http(s) address.")
            if uris == (before if isinstance(before, list) else ([before] if before else [])):
                continue
            mask.append(name)
            if uris:
                attributes.append({"name": name, "valueType": "URL", "uriValues": [{"uri": u} for u in uris]})
            continue

        value = _clean_scalar(raw)
        if value == before:
            continue
        mask.append(name)
        if not value:
            continue
        if value_type == "BOOL":
            if value not in ("true", "false"):
                raise ProfileUpdateError(f"{label}: choose yes or no.")
            attributes.append({"name": name, "valueType": "BOOL", "values": [value == "true"]})
        else:
            allowed = {str(v.get("value")) for v in meta.get("valueMetadata") or []}
            if value not in allowed:
                raise ProfileUpdateError(f"{label}: choose one of the listed options.")
            attributes.append({"name": name, "valueType": "ENUM", "values": [value]})
    return attributes, mask


def apply_attributes(account: SocialAccount, user, submitted: dict[str, AttributeValue]) -> ProfileChange | None:
    snapshot = ensure_synced(account)
    attributes, mask = build_attribute_updates(snapshot, submitted)
    if not mask:
        return None
    _check_edit_budget(account)
    current = {a.get("name"): a for a in snapshot.attributes or []}
    before = {name: current.get(name) for name in mask}
    after = {name: next((a for a in attributes if a["name"] == name), None) for name in mask}

    def work(client: BusinessProfileClient) -> list[dict]:
        client.update_attributes(attributes, mask)
        return client.get_attributes()

    try:
        snapshot.attributes = call_google(account, work)
    except (BusinessProfileError, ProfileUpdateError) as exc:
        _log_error(account, user, ProfileChange.Kind.ATTRIBUTES, mask, before, after, str(exc))
        raise ProfileUpdateError(str(exc)) from exc
    snapshot.save(update_fields=["attributes"])
    return ProfileChange.objects.create(
        workspace_id=account.workspace_id,
        social_account=account,
        user=user,
        kind=ProfileChange.Kind.ATTRIBUTES,
        fields=mask,
        before=before,
        after=after,
        # Attribute edits are not reported in Google's pending mask.
        status=ProfileChange.Status.ACCEPTED,
    )


def search_categories(account: SocialAccount, query: str) -> list[dict]:
    results = call_google(account, lambda client: client.search_categories(query))
    return [{"name": c.get("name", ""), "displayName": c.get("displayName", "")} for c in results if c.get("name")]


# ---------------------------------------------------------------------------
# Page view model
# ---------------------------------------------------------------------------


def holiday_rows(snapshot: LocationSnapshot, today: date | None = None) -> list[dict]:
    """Upcoming bank holidays plus every future special-hours date, by date."""
    from .holidays import upcoming_bank_holidays

    today = today or date.today()
    special = hours_lib.parse_special_hours(snapshot.location.get("specialHours"))
    regular = snapshot.location.get("regularHours")
    rows: dict[date, dict] = {}
    for holiday in upcoming_bank_holidays(today):
        rows[holiday["date"]] = {"date": holiday["date"], "name": holiday["name"], "bank_holiday": True}
    for day in special:
        if day >= today:
            rows.setdefault(day, {"date": day, "name": "", "bank_holiday": False})
    result = []
    for day in sorted(rows):
        row = rows[day]
        existing = special.get(day)
        normal = {"closed": False, "ranges": hours_lib.ranges_for_weekday(regular, day.weekday())}
        if not normal["ranges"]:
            normal = {"closed": True, "ranges": []}
        if existing is None:
            mode = ""
        elif existing["closed"]:
            mode = "closed"
        elif normal["ranges"] and existing["ranges"] == normal["ranges"]:
            mode = "normal"
        else:
            mode = "custom"
        result.append(
            {
                **row,
                "iso": day.isoformat(),
                "weekday": day.strftime("%a"),
                "existing": hours_lib.summarize_ranges(existing),
                "normal": hours_lib.summarize_ranges(normal),
                "mode": mode,
                "ranges": (existing or {}).get("ranges") or normal["ranges"] or [{"open": "10:00", "close": "16:00"}],
            }
        )
    return result


def field_status_rows(snapshot: LocationSnapshot) -> list[dict]:
    """One row per field Google changed or still moderates."""
    rows = []
    for name in sorted(set(snapshot.diff_mask) | set(snapshot.pending_mask), key=lambda n: FIELD_LABELS.get(n, n)):
        rows.append(
            {
                "field": name,
                "label": FIELD_LABELS.get(name, name),
                "pending": name in snapshot.pending_mask,
                "google_changed": name in snapshot.diff_mask,
                "editable": name in EDITABLE_FIELDS,
                "ours": snapshot.location.get(name),
                "google": snapshot.google_location.get(name),
            }
        )
    return rows
