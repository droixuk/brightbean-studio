"""YouTube upload settings (DROIX): one statement of what a YouTube post may carry.

A YouTube ``PlatformPost`` keeps its settings in ``platform_extra`` (JSON, so no
migration). The composer, the REST API and the MCP tools all validate through
:func:`clean_settings` and :func:`settings_errors`, so the three can't disagree
about what is allowed; the provider (``providers.youtube.build_video_resource``)
turns the stored keys into the ``videos.insert`` body.

The API names a setting as below; the stored ``platform_extra`` key is the same
except where :data:`API_TO_EXTRA` says otherwise (``made_for_kids`` is stored as
``self_declared_made_for_kids``, the name the publisher has always read).

Categories and languages come from YouTube (``videoCategories.list`` for the
channel's region, ``i18nLanguages.list``), cached for a week, with the built-in
lists below as the fallback when YouTube can't be asked. Language codes are
YouTube's i18nLanguages ids: ``es`` and ``en-GB`` are valid, ``es-ES`` is not,
and one unknown code fails the whole ``videos.insert``.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Mapping

from django.conf import settings
from django.core.cache import cache

from providers.youtube import (
    DESCRIPTION_MAX_BYTES,
    TAGS_MAX_CHARS,
    TITLE_MAX_CHARS,
    VALID_LICENSES,
    VALID_PRIVACY_STATUSES,
    fit_youtube_tags,
    youtube_tags_length,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

#: API field -> ``platform_extra`` key, for the fields whose names differ.
API_TO_EXTRA = {"made_for_kids": "self_declared_made_for_kids"}

#: Every API field of the ``youtube`` settings object, in display order.
API_FIELDS = (
    "privacy_status",
    "made_for_kids",
    "tags",
    "thumbnail_asset_id",
    "category_id",
    "schedule_mode",
    "contains_synthetic_media",
    "has_paid_product_placement",
    "notify_subscribers",
    "license",
    "embeddable",
    "public_stats_viewable",
    "recording_date",
    "default_language",
    "default_audio_language",
    "localizations",
)

#: The ``platform_extra`` keys that hold YouTube settings.
SETTINGS_KEYS = tuple(API_TO_EXTRA.get(name, name) for name in API_FIELDS)

#: BrightBean's record of what happened on YouTube after the upload (thumbnail
#: outcome, the last push / unlist / delete). Written by
#: ``apps.publisher.youtube_video`` only; never an input to the publisher.
REMOTE_KEY = "youtube_remote"

#: Upload-now state (``apps.publisher.youtube_publish_at``).
PUBLISH_AT_STATE_KEYS = (
    "uploaded_for_publish_at",
    "publish_at_video_id",
    "publish_at_platform_post",
    "publish_at_mode",
    "early_privacy",
)

UPLOAD_NOW = "upload_now"
UPLOAD_UNLISTED = "upload_unlisted"
SCHEDULE_MODES = (UPLOAD_UNLISTED, UPLOAD_NOW)

# ---------------------------------------------------------------------------
# Fallback option lists
# ---------------------------------------------------------------------------

#: Assignable categories (``videoCategories.list``, ``assignable=true``) as
#: YouTube lists them for the US and the UK. Only a fallback: the live list for
#: the channel's region wins whenever YouTube can be asked.
FALLBACK_CATEGORIES = (
    {"id": "1", "title": "Film & Animation"},
    {"id": "2", "title": "Autos & Vehicles"},
    {"id": "10", "title": "Music"},
    {"id": "15", "title": "Pets & Animals"},
    {"id": "17", "title": "Sports"},
    {"id": "19", "title": "Travel & Events"},
    {"id": "20", "title": "Gaming"},
    {"id": "22", "title": "People & Blogs"},
    {"id": "23", "title": "Comedy"},
    {"id": "24", "title": "Entertainment"},
    {"id": "25", "title": "News & Politics"},
    {"id": "26", "title": "Howto & Style"},
    {"id": "27", "title": "Education"},
    {"id": "28", "title": "Science & Technology"},
    {"id": "29", "title": "Nonprofits & Activism"},
)

#: YouTube's i18nLanguages ids (``hl=en_GB`` names). Only a fallback, used until
#: the live ``i18nLanguages.list`` has been read once; it was written from
#: YouTube's language list, not fetched, so the live list is the authority.
FALLBACK_LANGUAGES = (
    {"id": "af", "name": "Afrikaans"},
    {"id": "am", "name": "Amharic"},
    {"id": "ar", "name": "Arabic"},
    {"id": "as", "name": "Assamese"},
    {"id": "az", "name": "Azerbaijani"},
    {"id": "be", "name": "Belarusian"},
    {"id": "bg", "name": "Bulgarian"},
    {"id": "bn", "name": "Bangla"},
    {"id": "bs", "name": "Bosnian"},
    {"id": "ca", "name": "Catalan"},
    {"id": "cs", "name": "Czech"},
    {"id": "da", "name": "Danish"},
    {"id": "de", "name": "German"},
    {"id": "el", "name": "Greek"},
    {"id": "en", "name": "English (US)"},
    {"id": "en-GB", "name": "English (UK)"},
    {"id": "en-IN", "name": "English (India)"},
    {"id": "es", "name": "Spanish (Spain)"},
    {"id": "es-419", "name": "Spanish (Latin America)"},
    {"id": "es-US", "name": "Spanish (United States)"},
    {"id": "et", "name": "Estonian"},
    {"id": "eu", "name": "Basque"},
    {"id": "fa", "name": "Persian"},
    {"id": "fi", "name": "Finnish"},
    {"id": "fil", "name": "Filipino"},
    {"id": "fr", "name": "French"},
    {"id": "fr-CA", "name": "French (Canada)"},
    {"id": "gl", "name": "Galician"},
    {"id": "gu", "name": "Gujarati"},
    {"id": "hi", "name": "Hindi"},
    {"id": "hr", "name": "Croatian"},
    {"id": "hu", "name": "Hungarian"},
    {"id": "hy", "name": "Armenian"},
    {"id": "id", "name": "Indonesian"},
    {"id": "is", "name": "Icelandic"},
    {"id": "it", "name": "Italian"},
    {"id": "iw", "name": "Hebrew"},
    {"id": "ja", "name": "Japanese"},
    {"id": "ka", "name": "Georgian"},
    {"id": "kk", "name": "Kazakh"},
    {"id": "km", "name": "Khmer"},
    {"id": "kn", "name": "Kannada"},
    {"id": "ko", "name": "Korean"},
    {"id": "ky", "name": "Kyrgyz"},
    {"id": "lo", "name": "Lao"},
    {"id": "lt", "name": "Lithuanian"},
    {"id": "lv", "name": "Latvian"},
    {"id": "mk", "name": "Macedonian"},
    {"id": "ml", "name": "Malayalam"},
    {"id": "mn", "name": "Mongolian"},
    {"id": "mr", "name": "Marathi"},
    {"id": "ms", "name": "Malay"},
    {"id": "my", "name": "Burmese"},
    {"id": "ne", "name": "Nepali"},
    {"id": "nl", "name": "Dutch"},
    {"id": "no", "name": "Norwegian"},
    {"id": "or", "name": "Odia"},
    {"id": "pa", "name": "Punjabi"},
    {"id": "pl", "name": "Polish"},
    {"id": "pt", "name": "Portuguese (Brazil)"},
    {"id": "pt-PT", "name": "Portuguese (Portugal)"},
    {"id": "ro", "name": "Romanian"},
    {"id": "ru", "name": "Russian"},
    {"id": "si", "name": "Sinhala"},
    {"id": "sk", "name": "Slovak"},
    {"id": "sl", "name": "Slovenian"},
    {"id": "sq", "name": "Albanian"},
    {"id": "sr", "name": "Serbian"},
    {"id": "sr-Latn", "name": "Serbian (Latin)"},
    {"id": "sv", "name": "Swedish"},
    {"id": "sw", "name": "Swahili"},
    {"id": "ta", "name": "Tamil"},
    {"id": "te", "name": "Telugu"},
    {"id": "th", "name": "Thai"},
    {"id": "tr", "name": "Turkish"},
    {"id": "uk", "name": "Ukrainian"},
    {"id": "ur", "name": "Urdu"},
    {"id": "uz", "name": "Uzbek"},
    {"id": "vi", "name": "Vietnamese"},
    {"id": "zh-CN", "name": "Chinese (China)"},
    {"id": "zh-HK", "name": "Chinese (Hong Kong)"},
    {"id": "zh-TW", "name": "Chinese (Taiwan)"},
    {"id": "zu", "name": "Zulu"},
)

# ---------------------------------------------------------------------------
# Live option lists (cached)
# ---------------------------------------------------------------------------

OPTIONS_CACHE_SECONDS = 7 * 24 * 3600
# After a failed read, don't ask again for this long (each save would otherwise
# pay a round trip to an API that just refused).
OPTIONS_FAILURE_SECONDS = 600
OPTIONS_HL = "en_GB"
DEFAULT_REGION = "US"


def _cache_get(key):
    try:
        return cache.get(key)
    except Exception:
        logger.warning("YouTube options cache unavailable", exc_info=True)
        return None


def _cache_set(key, value, timeout):
    try:
        cache.set(key, value, timeout)
    except Exception:
        logger.warning("YouTube options cache unavailable", exc_info=True)


def _live_enabled(account) -> bool:
    return (
        account is not None
        and getattr(account, "platform", "") == "youtube"
        and getattr(settings, "YOUTUBE_LIVE_OPTIONS", True)
    )


def _ask_youtube(account, failure_key: str, call):
    """Run ``call(provider, access_token)`` for ``account``; None on any failure."""
    if _cache_get(failure_key):
        return None
    try:
        from apps.publisher.engine import _provider_and_access_token

        provider, access_token = _provider_and_access_token(account)
        return call(provider, access_token)
    except Exception:
        logger.warning("Could not read YouTube options for account %s", getattr(account, "id", ""), exc_info=True)
        _cache_set(failure_key, 1, OPTIONS_FAILURE_SECONDS)
        return None


def channel_region(account) -> str:
    """The channel's country for ``videoCategories.list`` (``US`` when unknown)."""
    if not _live_enabled(account):
        return DEFAULT_REGION
    key = f"yt-options:region:{account.id}"
    region = _cache_get(key)
    if region is None:
        region = _ask_youtube(
            account,
            f"yt-options:region-failed:{account.id}",
            lambda provider, token: provider.get_channel_country(token, account.account_platform_id),
        )
        if region is None:
            return DEFAULT_REGION
        _cache_set(key, region, OPTIONS_CACHE_SECONDS)
    return region or DEFAULT_REGION


def categories(account=None) -> tuple[list[dict], str]:
    """``([{"id", "title"}], source)``: the channel region's assignable categories.

    ``source`` is ``"youtube"`` for a list YouTube returned (now or within the
    cache's week), ``"fallback"`` for :data:`FALLBACK_CATEGORIES`.
    """
    if _live_enabled(account):
        region = channel_region(account)
        key = f"yt-options:categories:{region}:{OPTIONS_HL}"
        rows = _cache_get(key)
        if not rows:
            rows = _ask_youtube(
                account,
                f"yt-options:categories-failed:{region}",
                lambda provider, token: provider.list_video_categories(token, region_code=region, hl=OPTIONS_HL),
            )
            if rows:
                _cache_set(key, rows, OPTIONS_CACHE_SECONDS)
        if rows:
            return list(rows), "youtube"
    return [dict(row) for row in FALLBACK_CATEGORIES], "fallback"


def languages(account=None) -> tuple[list[dict], str]:
    """``([{"id", "name"}], source)``: YouTube's i18nLanguages, sorted by name.

    The cached live list is used whenever there is one (languages don't depend
    on the channel); otherwise it is read with ``account``'s token, and failing
    that :data:`FALLBACK_LANGUAGES` stands in.
    """
    key = f"yt-options:languages:{OPTIONS_HL}"
    rows = _cache_get(key)
    if not rows and _live_enabled(account):
        rows = _ask_youtube(
            account,
            "yt-options:languages-failed",
            lambda provider, token: provider.list_i18n_languages(token, hl=OPTIONS_HL),
        )
        if rows:
            _cache_set(key, rows, OPTIONS_CACHE_SECONDS)
    if rows:
        return sorted(rows, key=lambda row: row["name"].lower()), "youtube"
    return sorted((dict(row) for row in FALLBACK_LANGUAGES), key=lambda row: row["name"].lower()), "fallback"


def language_ids(account=None) -> set[str]:
    return {row["id"] for row in languages(account)[0]}


def category_ids(account=None) -> set[str]:
    return {row["id"] for row in categories(account)[0]}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class YouTubeSettingsError(ValueError):
    """Invalid YouTube settings; ``errors`` lists each problem as a sentence."""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _bytes(text: str) -> int:
    return len((text or "").encode("utf-8"))


def _check_text(label: str, value, *, max_chars: int | None = None, max_bytes: int | None = None) -> list[str]:
    errors = []
    text = str(value or "")
    if "<" in text or ">" in text:
        errors.append(f"{label} can't contain < or > (YouTube refuses them).")
    if max_chars is not None and len(text) > max_chars:
        errors.append(f"{label} is {len(text)} characters; YouTube allows {max_chars}.")
    if max_bytes is not None and _bytes(text) > max_bytes:
        errors.append(f"{label} is {_bytes(text):,} bytes; YouTube allows {max_bytes:,} (bytes, not characters).")
    return errors


def _optional_bool(name: str, value, errors: list[str]):
    if value is None or isinstance(value, bool):
        return value
    errors.append(f"{name} must be true, false or null.")
    return None


def _clean_localizations(value, *, known: set[str], errors: list[str]) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        errors.append("localizations must be an object of {language: {title, description}}.")
        return None
    out: dict = {}
    for lang, loc in value.items():
        lang = str(lang).strip()
        if lang not in known:
            errors.append(f"localizations: {lang!r} is not a YouTube language code.")
            continue
        if not isinstance(loc, Mapping):
            errors.append(f"localizations.{lang} must be an object with a title and a description.")
            continue
        title = str(loc.get("title") or "").strip()
        description = str(loc.get("description") or "")
        if not title:
            errors.append(f"localizations.{lang} needs a title.")
            continue
        errors.extend(_check_text(f"localizations.{lang}.title", title, max_chars=TITLE_MAX_CHARS))
        errors.extend(_check_text(f"localizations.{lang}.description", description, max_bytes=DESCRIPTION_MAX_BYTES))
        out[lang] = {"title": title, "description": description}
    return out


def clean_settings(data: Mapping, *, account=None, workspace=None) -> dict:
    """Validate API-shaped YouTube settings; return the ``platform_extra`` updates.

    ``data`` holds only the fields the caller sent. Each becomes a
    ``platform_extra`` key (see :data:`API_TO_EXTRA`); ``None`` means "remove
    the key", i.e. back to YouTube's default. Cross-field rules that depend on
    what is already stored (translations need a video language) are checked by
    :func:`settings_errors` on the merged result.

    Raises :class:`YouTubeSettingsError` listing every problem.
    """
    errors: list[str] = []
    out: dict = {}
    unknown = sorted(set(data) - set(API_FIELDS))
    if unknown:
        errors.append(f"Unknown YouTube setting(s): {', '.join(unknown)}.")

    def put(name, value):
        out[API_TO_EXTRA.get(name, name)] = value

    if "privacy_status" in data:
        value = data["privacy_status"]
        if value is not None and value not in VALID_PRIVACY_STATUSES:
            errors.append(f"privacy_status must be one of {', '.join(VALID_PRIVACY_STATUSES)}.")
        else:
            put("privacy_status", value)

    for name in ("made_for_kids", "contains_synthetic_media", "has_paid_product_placement"):
        if name in data:
            put(name, _optional_bool(name, data[name], errors))
    for name in ("notify_subscribers", "embeddable", "public_stats_viewable"):
        if name in data:
            put(name, _optional_bool(name, data[name], errors))

    if "tags" in data:
        value = data["tags"]
        if value is None:
            put("tags", None)
        elif not isinstance(value, list | tuple) or not all(isinstance(t, str) for t in value):
            errors.append("tags must be a list of strings.")
        else:
            tags = list(dict.fromkeys(t.strip() for t in value if t.strip()))
            if any("<" in t or ">" in t for t in tags):
                errors.append("tags can't contain < or >.")
            length = youtube_tags_length(tags)
            if length > TAGS_MAX_CHARS:
                errors.append(
                    f"tags total {length} characters as YouTube counts them (commas, and quotes around tags "
                    f"with spaces, included); YouTube allows {TAGS_MAX_CHARS}."
                )
            put("tags", fit_youtube_tags(tags))

    if "thumbnail_asset_id" in data:
        value = data["thumbnail_asset_id"]
        if value in (None, ""):
            put("thumbnail_asset_id", None)
        else:
            asset_id = _thumbnail_asset_id(value, workspace=workspace, errors=errors)
            if asset_id:
                put("thumbnail_asset_id", asset_id)

    if "category_id" in data:
        value = data["category_id"]
        if value in (None, ""):
            put("category_id", None)
        else:
            value = str(value).strip()
            if value not in category_ids(account):
                errors.append(f"category_id {value!r} is not an assignable YouTube category for this channel.")
            else:
                put("category_id", value)

    if "schedule_mode" in data:
        value = data["schedule_mode"]
        if value not in (None, *SCHEDULE_MODES):
            errors.append('schedule_mode must be "upload_unlisted", "upload_now" or null.')
        else:
            put("schedule_mode", value)

    if "license" in data:
        value = data["license"]
        if value is not None and value not in VALID_LICENSES:
            errors.append(f"license must be one of {', '.join(VALID_LICENSES)}, or null.")
        else:
            put("license", value)

    if "recording_date" in data:
        value = data["recording_date"]
        if value in (None, ""):
            put("recording_date", None)
        else:
            parsed = _parse_date(value)
            if parsed is None:
                errors.append("recording_date must be a date (YYYY-MM-DD).")
            else:
                put("recording_date", parsed.isoformat())

    known_languages: set[str] | None = None

    def known():
        nonlocal known_languages
        if known_languages is None:
            known_languages = language_ids(account)
        return known_languages

    for name in ("default_language", "default_audio_language"):
        if name in data:
            value = data[name]
            if value in (None, ""):
                put(name, None)
            elif str(value).strip() not in known():
                errors.append(
                    f"{name} {value!r} is not a YouTube language code (use YouTube's i18nLanguages ids, "
                    'e.g. "en-GB", "es" — not "es-ES").'
                )
            else:
                put(name, str(value).strip())

    if "localizations" in data:
        value = data["localizations"]
        if value in (None, {}):
            put("localizations", None)
        else:
            cleaned = _clean_localizations(value, known=known(), errors=errors)
            if cleaned is not None:
                put("localizations", cleaned)

    if errors:
        raise YouTubeSettingsError(errors)
    return out


def _parse_date(value) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _thumbnail_asset_id(value, *, workspace, errors: list[str]) -> str | None:
    """The id of a JPEG/PNG image in ``workspace``'s media library, or None (with an error)."""
    try:
        asset_uuid = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        errors.append("thumbnail_asset_id is not a valid UUID.")
        return None
    if workspace is None:
        return str(asset_uuid)
    from apps.media_library.models import MediaAsset

    asset = MediaAsset.objects.filter(id=asset_uuid, workspace=workspace).first()
    if asset is None:
        errors.append("thumbnail_asset_id is not a media asset in this workspace.")
        return None
    if asset.media_type != "image" or (asset.mime_type or "").lower() not in ("image/jpeg", "image/png"):
        errors.append("thumbnail_asset_id must be a JPEG or PNG image.")
        return None
    return str(asset.id)


def apply_updates(extra: Mapping | None, updates: Mapping) -> dict:
    """``extra`` with ``updates`` applied: a ``None`` value removes the key."""
    out = dict(extra or {})
    for key, value in updates.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


def settings_errors(extra: Mapping | None, account=None) -> list[str]:
    """What is wrong with a YouTube post's stored settings, as sentences.

    The publisher's last check before ``videos.insert`` (via
    ``apps.composer.services.publish_blocker``) and the cross-field check after
    a save: a language code YouTube doesn't know fails the whole upload, and
    translations are only accepted alongside a video language.
    """
    extra = extra or {}
    errors: list[str] = []
    default_language = str(extra.get("default_language") or "")
    codes = [("Video language", default_language)]
    codes.append(("Audio language", str(extra.get("default_audio_language") or "")))
    localizations = extra.get("localizations") or {}
    if isinstance(localizations, Mapping):
        codes.extend((f"Translation {lang!r}", str(lang)) for lang in localizations)
    if any(code for _label, code in codes):
        known = language_ids(account)
        for label, code in codes:
            if code and code not in known:
                errors.append(
                    f"{label} {code!r} is not a YouTube language code (YouTube refuses the whole upload). "
                    'Use YouTube\'s ids, e.g. "en-GB", "es", "pt".'
                )
    if localizations and not default_language:
        errors.append("Translations need a video language: set the video language too.")
    if default_language and isinstance(localizations, Mapping) and default_language in localizations:
        errors.append(f"There's a translation for {default_language!r}, which is the video language itself.")
    return errors


def title_description_errors(title: str | None = None, description: str | None = None) -> list[str]:
    """What YouTube would refuse in a YouTube-only title/description (``None`` = not sent)."""
    errors: list[str] = []
    if title is not None:
        if not title.strip():
            errors.append("title can't be empty.")
        errors.extend(_check_text("title", title, max_chars=TITLE_MAX_CHARS))
    if description is not None:
        errors.extend(_check_text("description", description, max_bytes=DESCRIPTION_MAX_BYTES))
    return errors


def updated_settings(account, existing_extra: Mapping | None, data: Mapping, *, workspace=None) -> dict:
    """``existing_extra`` with the API-shaped ``data`` applied, fully validated.

    The REST API's and MCP's one entry point: field checks
    (:func:`clean_settings`), then the cross-field ones on the merged result
    (:func:`settings_errors`). Raises :class:`YouTubeSettingsError`.
    """
    if getattr(account, "platform", "") != "youtube":
        raise YouTubeSettingsError(["YouTube settings only apply to a YouTube account."])
    updates = clean_settings(data, account=account, workspace=workspace)
    extra = apply_updates(existing_extra, updates)
    errors = settings_errors(extra, account)
    if errors:
        raise YouTubeSettingsError(errors)
    return extra


def json_schema() -> dict:
    """The ``youtube`` settings object as a JSON Schema without ``$ref`` (for MCP tools)."""
    nullable_bool = {"type": ["boolean", "null"]}
    return {
        "type": "object",
        "description": (
            "YouTube settings for the post's YouTube account. Omit a field to leave it as it is; send null to "
            "unset it (YouTube's default). Language codes are YouTube's i18nLanguages ids, e.g. en-GB, es, de, "
            "fr, it, ru, pt, zh-CN (es-ES is not one)."
        ),
        "properties": {
            "privacy_status": {"type": ["string", "null"], "enum": [*VALID_PRIVACY_STATUSES, None]},
            "made_for_kids": nullable_bool,
            "tags": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "At most 500 characters in all, counting commas and quotes around tags with spaces.",
            },
            "thumbnail_asset_id": {
                "type": ["string", "null"],
                "description": "A JPEG or PNG MediaAsset id from this workspace.",
            },
            "category_id": {
                "type": ["string", "null"],
                "description": "An assignable YouTube category id, e.g. 28 (Science & Technology).",
            },
            "schedule_mode": {
                "type": ["string", "null"],
                "enum": [*SCHEDULE_MODES, None],
                "description": (
                    "Upload as soon as the post is scheduled. upload_unlisted: unlisted (link and embed work at "
                    "once), BrightBean makes it public at the scheduled time. upload_now: private, YouTube "
                    "publishes it at the time."
                ),
            },
            "contains_synthetic_media": {**nullable_bool, "description": "Altered or synthetic content."},
            "has_paid_product_placement": {
                **nullable_bool,
                "description": "Paid promotion: true, false, or null for not declared.",
            },
            "notify_subscribers": {**nullable_bool, "description": "Default true."},
            "license": {"type": ["string", "null"], "enum": [*VALID_LICENSES, None]},
            "embeddable": nullable_bool,
            "public_stats_viewable": nullable_bool,
            "recording_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
            "default_language": {"type": ["string", "null"], "description": "Video (title/description) language."},
            "default_audio_language": {"type": ["string", "null"], "description": "Spoken language."},
            "localizations": {
                "type": ["object", "null"],
                "description": "Translated metadata: {language: {title, description}}. Needs default_language.",
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "maxLength": TITLE_MAX_CHARS},
                        "description": {"type": "string"},
                    },
                    "required": ["title"],
                    "additionalProperties": False,
                },
            },
        },
        "additionalProperties": False,
    }


# ---------------------------------------------------------------------------
# Reading back
# ---------------------------------------------------------------------------


def api_settings(extra: Mapping | None) -> dict:
    """A YouTube post's settings in the API's shape (every field, ``None`` when unset)."""
    extra = extra or {}
    out: dict = {}
    for name in API_FIELDS:
        value = extra.get(API_TO_EXTRA.get(name, name))
        if name == "made_for_kids":
            value = bool(value) if value is not None else None
        elif name == "tags":
            value = list(value or [])
        elif name == "schedule_mode":
            value = value if value in SCHEDULE_MODES else None
        elif name == "localizations":
            value = dict(value) if isinstance(value, Mapping) and value else None
        out[name] = value
    return out


# ---------------------------------------------------------------------------
# Composer form
# ---------------------------------------------------------------------------


def settings_panel_submitted(post_data, acc_id) -> bool:
    return f"yt_settings_present_{acc_id}" in post_data


def languages_panel_submitted(post_data, acc_id) -> bool:
    return f"yt_languages_present_{acc_id}" in post_data


def composer_form_data(post_data, acc_id) -> dict:
    """The composer's YouTube fields for one account, as API-shaped settings.

    Only the sections whose hidden marker the form sent are read, so a save from
    a form that didn't render them (or from outside the composer) leaves the
    stored values alone.
    """
    data: dict = {}
    if settings_panel_submitted(post_data, acc_id):
        data["category_id"] = post_data.get(f"yt_category_id_{acc_id}", "").strip() or None
        paid = post_data.get(f"yt_paid_promotion_{acc_id}", "").strip()
        data["has_paid_product_placement"] = {"yes": True, "no": False}.get(paid)
        data["notify_subscribers"] = post_data.get(f"yt_notify_subscribers_{acc_id}") == "true"
        data["license"] = post_data.get(f"yt_license_{acc_id}", "").strip() or None
        data["embeddable"] = post_data.get(f"yt_embeddable_{acc_id}") == "true"
        data["public_stats_viewable"] = post_data.get(f"yt_public_stats_viewable_{acc_id}") == "true"
        data["contains_synthetic_media"] = post_data.get(f"yt_contains_synthetic_media_{acc_id}") == "true"
        data["recording_date"] = post_data.get(f"yt_recording_date_{acc_id}", "").strip() or None
    if languages_panel_submitted(post_data, acc_id):
        data["default_language"] = post_data.get(f"yt_default_language_{acc_id}", "").strip() or None
        data["default_audio_language"] = post_data.get(f"yt_default_audio_language_{acc_id}", "").strip() or None
        langs = post_data.getlist(f"yt_loc_lang_{acc_id}")
        titles = post_data.getlist(f"yt_loc_title_{acc_id}")
        descriptions = post_data.getlist(f"yt_loc_description_{acc_id}")
        localizations: dict = {}
        problems: list[str] = []
        for index, lang in enumerate(langs):
            lang = (lang or "").strip()
            title = titles[index] if index < len(titles) else ""
            description = descriptions[index] if index < len(descriptions) else ""
            if not lang and not title.strip() and not description.strip():
                continue  # an empty row
            if not lang:
                problems.append(f"Translation {index + 1} has no language chosen.")
                continue
            if lang in localizations:
                problems.append(f"There are two translations for {lang!r}.")
            localizations[lang] = {"title": title, "description": description}
        data["localizations"] = localizations or None
        if problems:
            data["_problems"] = problems
    return data


def parse_composer_form(post_data, acc_id, *, account=None, existing_extra=None) -> tuple[dict, list[str]]:
    """``(platform_extra updates, errors)`` for one YouTube account's composer panel."""
    data = composer_form_data(post_data, acc_id)
    errors = list(data.pop("_problems", []))
    if not data:
        return {}, errors
    try:
        updates = clean_settings(data, account=account)
    except YouTubeSettingsError as exc:
        return {}, errors + exc.errors
    merged = apply_updates(existing_extra, updates)
    errors += settings_errors(merged, account)
    return updates, errors
