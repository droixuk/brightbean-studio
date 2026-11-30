"""Google Business Profile post settings from the composer form.

The composer renders a "Post settings" panel per selected GBP account (post
type, button, event/offer details). ``parse_google_business_extra`` turns that
panel's fields into the ``PlatformPost.platform_extra`` keys
``GoogleBusinessProvider.publish_post`` reads (see
``providers.google_business.EXTRA_KEYS``) and lists what is wrong with them.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, time

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

from providers.google_business import (
    CTA_TYPES,
    DEFAULT_END_TIME,
    DEFAULT_START_TIME,
    EXTRA_KEYS,
    TOPIC_TYPES,
)

#: Google's limit on an event or offer title.
EVENT_TITLE_MAX_LENGTH = 58
COUPON_CODE_MAX_LENGTH = 58
OFFER_TERMS_MAX_LENGTH = 5000

TOPIC_TYPE_LABELS = {"STANDARD": "Update", "EVENT": "Event", "OFFER": "Offer"}
CTA_TYPE_LABELS = {
    "BOOK": "Book",
    "ORDER": "Order online",
    "SHOP": "Buy",
    "LEARN_MORE": "Learn more",
    "SIGN_UP": "Sign up",
    "CALL": "Call now",
}

_url_validator = URLValidator(schemes=["http", "https"])


def panel_submitted(data: Mapping, account_id) -> bool:
    """Whether the form carried this account's GBP panel (its hidden marker)."""
    return f"gbp_panel_{account_id}" in data


def _field(data: Mapping, name: str, account_id) -> str:
    return (data.get(f"gbp_{name}_{account_id}") or "").strip()


def _valid_url(value: str) -> bool:
    try:
        _url_validator(value)
    except ValidationError:
        return False
    return True


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_time(value: str) -> time | None:
    try:
        return time.fromisoformat(value)
    except ValueError:
        return None


def parse_google_business_extra(data: Mapping, account_id) -> tuple[dict, list[str]]:
    """Return ``(platform_extra keys, errors)`` for one account's GBP panel.

    Only the keys that apply to the chosen post type are returned: an Offer
    keeps no button, an Update keeps no event dates.
    """
    errors: list[str] = []
    topic_type = _field(data, "topic_type", account_id).upper() or "STANDARD"
    if topic_type not in TOPIC_TYPES:
        errors.append("Choose a post type: Update, Event or Offer.")
        topic_type = "STANDARD"
    extra: dict = {"topic_type": topic_type}

    if topic_type != "OFFER":
        cta_type = _field(data, "cta_type", account_id).upper()
        if cta_type:
            if cta_type not in CTA_TYPES:
                errors.append("Choose a valid button type.")
            else:
                extra["cta_type"] = cta_type
                if cta_type != "CALL":
                    cta_url = _field(data, "cta_url", account_id)
                    if not cta_url:
                        errors.append("Add the link the button opens.")
                    elif not _valid_url(cta_url):
                        errors.append("The button link must be a full http(s) URL.")
                    else:
                        extra["cta_url"] = cta_url

    if topic_type in ("EVENT", "OFFER"):
        kind = TOPIC_TYPE_LABELS[topic_type].lower()
        title = _field(data, "event_title", account_id)
        if not title:
            errors.append(f"Add a title for the {kind}.")
        elif len(title) > EVENT_TITLE_MAX_LENGTH:
            errors.append(f"The {kind} title must be at most {EVENT_TITLE_MAX_LENGTH} characters.")
        else:
            extra["event_title"] = title

        raw = {name: _field(data, name, account_id) for name in ("start_date", "start_time", "end_date", "end_time")}
        start_date = _parse_date(raw["start_date"]) if raw["start_date"] else None
        end_date = _parse_date(raw["end_date"]) if raw["end_date"] else None
        start_time = _parse_time(raw["start_time"]) if raw["start_time"] else None
        end_time = _parse_time(raw["end_time"]) if raw["end_time"] else None
        if not raw["start_date"] or not raw["end_date"]:
            errors.append(f"Add the {kind}'s start and end dates.")
        if (raw["start_date"] and not start_date) or (raw["end_date"] and not end_date):
            errors.append("Dates must be in YYYY-MM-DD format.")
        if (raw["start_time"] and not start_time) or (raw["end_time"] and not end_time):
            errors.append("Times must be in HH:MM format.")
        if start_date and end_date:
            starts = datetime.combine(start_date, start_time or time.fromisoformat(DEFAULT_START_TIME))
            ends = datetime.combine(end_date, end_time or time.fromisoformat(DEFAULT_END_TIME))
            if ends < starts:
                errors.append(f"The {kind} must end after it starts.")
            else:
                extra["event_start_date"] = start_date.isoformat()
                extra["event_end_date"] = end_date.isoformat()
                if start_time:
                    extra["event_start_time"] = start_time.strftime("%H:%M")
                if end_time:
                    extra["event_end_time"] = end_time.strftime("%H:%M")

    if topic_type == "OFFER":
        coupon = _field(data, "offer_coupon_code", account_id)
        if len(coupon) > COUPON_CODE_MAX_LENGTH:
            errors.append(f"The coupon code must be at most {COUPON_CODE_MAX_LENGTH} characters.")
        elif coupon:
            extra["offer_coupon_code"] = coupon
        redeem_url = _field(data, "offer_redeem_url", account_id)
        if redeem_url and not _valid_url(redeem_url):
            errors.append("The redeem link must be a full http(s) URL.")
        elif redeem_url:
            extra["offer_redeem_url"] = redeem_url
        terms = _field(data, "offer_terms", account_id)
        if len(terms) > OFFER_TERMS_MAX_LENGTH:
            errors.append(f"The terms must be at most {OFFER_TERMS_MAX_LENGTH} characters.")
        elif terms:
            extra["offer_terms"] = terms

    return extra, errors


def merge_google_business_extra(existing: dict | None, parsed: dict) -> dict:
    """``existing`` with every GBP post key replaced by ``parsed``.

    Keys the panel does not own (e.g. ``language_code``) survive; the legacy
    ``event`` / ``offer`` dicts are dropped so they cannot outlive an edit.
    """
    owned = {*EXTRA_KEYS, "event", "offer"}
    kept = {k: v for k, v in (existing or {}).items() if k not in owned}
    return {**kept, **parsed}


def google_business_summary(extra: dict | None) -> str:
    """A short label for a GBP post, e.g. ``"Event · 5 Dec – 7 Dec"``; empty for an Update."""
    extra = extra or {}
    topic_type = extra.get("topic_type") or "STANDARD"
    if topic_type not in ("EVENT", "OFFER"):
        return ""
    label = TOPIC_TYPE_LABELS[topic_type]
    start = _parse_date(extra.get("event_start_date") or "")
    end = _parse_date(extra.get("event_end_date") or "")
    if not (start and end):
        return label

    def fmt(d: date) -> str:
        return f"{d.day} {d:%b}" if start.year == end.year else f"{d.day} {d:%b %Y}"

    if start == end:
        return f"{label} · {fmt(start)}"
    return f"{label} · {fmt(start)} – {fmt(end)}"
