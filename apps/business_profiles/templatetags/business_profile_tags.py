"""Readable summaries of Google location values for the sync and change log views."""

import json

from django import template

from apps.business_profiles.hours import parse_regular_hours
from apps.business_profiles.services import FIELD_LABELS

register = template.Library()

_STATUS_LABELS = {
    "OPEN": "Open",
    "CLOSED_TEMPORARILY": "Temporarily closed",
    "CLOSED_PERMANENTLY": "Permanently closed",
}


def _truncate(text: str, length: int = 160) -> str:
    return text if len(text) <= length else text[: length - 1] + "…"


@register.filter
def gbp_value(value, field_name=""):
    """A one-line human summary of a top-level location field's value."""
    if value in (None, "", [], {}):
        return "Not set"
    if field_name == "phoneNumbers" and isinstance(value, dict):
        extra = len(value.get("additionalPhones") or [])
        return (value.get("primaryPhone") or "Not set") + (f" (+{extra} more)" if extra else "")
    if field_name == "profile" and isinstance(value, dict):
        return _truncate(value.get("description") or "Not set")
    if field_name == "categories" and isinstance(value, dict):
        names = [value.get("primaryCategory") or {}] + list(value.get("additionalCategories") or [])
        return ", ".join(c.get("displayName") or c.get("name", "") for c in names if c) or "Not set"
    if field_name == "regularHours" and isinstance(value, dict):
        parts = []
        for day in parse_regular_hours(value):
            ranges = ", ".join(f"{r['open']}-{r['close']}" for r in day["ranges"]) or "closed"
            parts.append(f"{day['label'][:3]} {ranges}")
        return "; ".join(parts)
    if field_name == "specialHours" and isinstance(value, dict):
        count = len({json.dumps(p.get("startDate"), sort_keys=True) for p in value.get("specialHourPeriods") or []})
        return f"{count} date{'s' if count != 1 else ''} with special hours"
    if field_name == "moreHours" and isinstance(value, list):
        return ", ".join(m.get("hoursTypeId", "") for m in value) or "Not set"
    if field_name == "openInfo" and isinstance(value, dict):
        return _STATUS_LABELS.get(value.get("status", ""), value.get("status", "Not set"))
    if isinstance(value, str):
        return _truncate(value)
    return _truncate(json.dumps(value, ensure_ascii=False))


@register.filter
def field_label(name):
    return FIELD_LABELS.get(name, name)


@register.filter
def field_labels(names):
    if not isinstance(names, list):
        return ""
    return ", ".join(FIELD_LABELS.get(n, n.split("/")[-1].replace("_", " ")) for n in names)


@register.filter
def open_status_label(status):
    return _STATUS_LABELS.get(status, status)
