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


# ----------------------------------------------------------------------
# Agent API and MCP (DROIX)
#
# The same settings as the composer's panel, under names an API client can
# guess: ``{"type": "update", "button": "learn_more", "button_url": "https://…"}``.
# REST and MCP both go through ``updated_google_business_extra``, which hands
# the values to ``parse_google_business_extra``, so the rules cannot drift
# from the composer's.
# ----------------------------------------------------------------------

API_TYPES = {"update": "STANDARD", "event": "EVENT", "offer": "OFFER"}
API_BUTTONS = tuple(cta_type.lower() for cta_type in CTA_TYPES)
# API field -> (the composer panel's field, the platform_extra key).
_API_FIELDS = {
    "button": ("cta_type", "cta_type"),
    "button_url": ("cta_url", "cta_url"),
    "title": ("event_title", "event_title"),
    "start_date": ("start_date", "event_start_date"),
    "start_time": ("start_time", "event_start_time"),
    "end_date": ("end_date", "event_end_date"),
    "end_time": ("end_time", "event_end_time"),
    "coupon_code": ("offer_coupon_code", "offer_coupon_code"),
    "redeem_url": ("offer_redeem_url", "offer_redeem_url"),
    "terms": ("offer_terms", "offer_terms"),
}
API_FIELD_NAMES = ("type", *_API_FIELDS)
_SCHEDULE_FIELDS = ("title", "start_date", "start_time", "end_date", "end_time")
_FIELDS_BY_TYPE = {
    "update": ("button", "button_url"),
    "event": ("button", "button_url", *_SCHEDULE_FIELDS),
    "offer": (*_SCHEDULE_FIELDS, "coupon_code", "redeem_url", "terms"),
}


class GoogleBusinessSettingsError(ValueError):
    """``google_business`` settings a post can't take; the message says why."""


def extra_from_api(data: Mapping) -> dict:
    """The API-shaped ``data`` as validated ``platform_extra`` keys.

    Stricter than the composer in one way: a field that does not apply to the
    post type (a button on an offer, dates on an update) is refused instead of
    dropped, so a client is never told a setting was stored when it was not.
    """
    if not isinstance(data, Mapping):
        raise GoogleBusinessSettingsError("google_business must be an object.")
    unknown = sorted(set(data) - set(API_FIELD_NAMES))
    if unknown:
        raise GoogleBusinessSettingsError(
            f"Unknown google_business field(s): {', '.join(unknown)}. Use {', '.join(API_FIELD_NAMES)}."
        )
    given = {name: value for name, value in data.items() if value is not None}
    for name, value in given.items():
        if not isinstance(value, str):
            raise GoogleBusinessSettingsError(f"google_business.{name} must be a string.")
    given = {name: value.strip() for name, value in given.items() if value.strip()}

    post_type = given.pop("type", "update").lower()
    if post_type not in API_TYPES:
        raise GoogleBusinessSettingsError(
            f"google_business.type must be one of {', '.join(API_TYPES)}; got {post_type!r}."
        )
    misplaced = [name for name in given if name not in _FIELDS_BY_TYPE[post_type]]
    if misplaced:
        raise GoogleBusinessSettingsError(
            f"{', '.join(misplaced)} cannot be set on a Google Business {post_type} post "
            f"(it takes {', '.join(_FIELDS_BY_TYPE[post_type])})."
        )

    button = given.get("button", "").lower()
    if button:
        if button not in API_BUTTONS:
            raise GoogleBusinessSettingsError(
                f"google_business.button must be one of {', '.join(API_BUTTONS)}; got {button!r}."
            )
        if button == "call" and "button_url" in given:
            raise GoogleBusinessSettingsError("A call button takes no button_url: it dials the listing's phone number.")
        if button != "call" and "button_url" not in given:
            raise GoogleBusinessSettingsError(
                f"google_business.button_url is required with the {button} button: the link it opens."
            )
    elif "button_url" in given:
        raise GoogleBusinessSettingsError(
            f"google_business.button_url was sent without a button; set button to one of {', '.join(API_BUTTONS)}."
        )

    form = {"gbp_topic_type_api": API_TYPES[post_type]}
    for name, value in given.items():
        form[f"gbp_{_API_FIELDS[name][0]}_api"] = value
    extra, errors = parse_google_business_extra(form, "api")
    if errors:
        raise GoogleBusinessSettingsError(" ".join(errors))
    return extra


def updated_google_business_extra(account, existing_extra: Mapping | None, data: Mapping) -> dict:
    """``existing_extra`` with its Google Business post settings replaced by ``data``.

    The whole block is replaced, as when the composer's panel is saved: a
    setting left out of ``data`` is removed. Keys the block does not own
    (``post_type``, ``language_code`` …) are kept.
    """
    if getattr(account, "platform", "") != "google_business":
        display = getattr(account, "get_platform_display", None)
        label = display() if callable(display) else str(getattr(account, "platform", ""))
        raise GoogleBusinessSettingsError(
            f"google_business settings only apply to Google Business Profile accounts, not {label}."
        )
    return merge_google_business_extra(dict(existing_extra or {}), extra_from_api(data))


def api_google_business_settings(extra: Mapping | None) -> dict:
    """The stored settings in API shape; every field present, ``None`` when unset."""
    extra = extra or {}
    names = {topic_type: name for name, topic_type in API_TYPES.items()}
    out: dict = {"type": names.get(str(extra.get("topic_type") or "STANDARD").upper(), "update")}
    for name, (_form_field, key) in _API_FIELDS.items():
        value = extra.get(key)
        value = value if isinstance(value, str) and value else None
        out[name] = value.lower() if value and name == "button" else value
    return out


def json_schema() -> dict:
    """``google_business`` as a JSON Schema property (for MCP tools)."""

    def text(description: str) -> dict:
        return {"type": ["string", "null"], "description": description}

    return {
        "type": ["object", "null"],
        "description": (
            "Google Business Profile accounts only: the post's type and button. "
            'For a "Learn more" button send {"button": "learn_more", "button_url": "https://…"}. '
            "The object replaces the stored settings as a whole."
        ),
        "properties": {
            "type": {
                "type": ["string", "null"],
                "enum": [*API_TYPES, None],
                "description": "update (default), event or offer.",
            },
            "button": {
                "type": ["string", "null"],
                "enum": [*API_BUTTONS, None],
                "description": (
                    "The button under an update or event: learn_more, book, order, shop (shown as Buy), "
                    "sign_up or call. An offer takes none."
                ),
            },
            "button_url": text("The full http(s) link the button opens. Required unless the button is call."),
            "title": text(f"Event or offer title, required for those: up to {EVENT_TITLE_MAX_LENGTH} characters."),
            "start_date": text("Event or offer start, YYYY-MM-DD. Required for those."),
            "start_time": text(f"HH:MM, optional (default {DEFAULT_START_TIME})."),
            "end_date": text("Event or offer end, YYYY-MM-DD. Required for those."),
            "end_time": text(f"HH:MM, optional (default {DEFAULT_END_TIME})."),
            "coupon_code": text(f"Offer only: up to {COUPON_CODE_MAX_LENGTH} characters."),
            "redeem_url": text("Offer only: the full http(s) link where the offer is redeemed."),
            "terms": text("Offer only: terms and conditions."),
        },
        "additionalProperties": False,
    }
