"""Per-account publish settings set through the Agent API and MCP (DROIX).

Two ``PlatformPost.platform_extra`` keys the publisher already reads:

* ``post_type``: the hint ``PublishEngine._resolve_post_type`` honours, e.g.
  ``reel`` to publish a Facebook Page video as a Reel instead of a regular
  video. It has to be a ``PostType`` value the account's provider supports.
  The publisher still ignores it when the attachments can't take it (a Reel
  needs exactly one video) and decides from the media instead.
* ``thumb_offset``: Instagram only. Milliseconds into the video of the frame
  Instagram shows as the Reel's cover: the Graph API's REELS container field
  of that name. Unset, Instagram uses the first frame.

The API calls them ``post_type`` and ``cover_frame_ms``. REST and MCP both go
through :func:`updated_post_settings`, so the rules can't drift between them.
"""

from __future__ import annotations

from collections.abc import Mapping

POST_TYPE_KEY = "post_type"
COVER_FRAME_KEY = "thumb_offset"

# API field name -> platform_extra key.
API_FIELDS = {"post_type": POST_TYPE_KEY, "cover_frame_ms": COVER_FRAME_KEY}

INSTAGRAM_PLATFORMS = frozenset({"instagram", "instagram_login"})


class PostSettingsError(ValueError):
    """A ``post_type`` / ``cover_frame_ms`` the account can't take; the message says why."""


def _platform_label(account) -> str:
    display = getattr(account, "get_platform_display", None)
    return display() if callable(display) else str(getattr(account, "platform", ""))


def supported_post_types(platform: str) -> list[str]:
    """The ``PostType`` values ``platform``'s provider publishes, in its own order."""
    from providers import PROVIDER_REGISTRY

    provider_cls = PROVIDER_REGISTRY.get(platform)
    if provider_cls is None:
        return []
    return [post_type.value for post_type in provider_cls().supported_post_types]


def clean_post_type(account, value) -> str:
    """``value`` if it is a post type ``account`` can publish; else :class:`PostSettingsError`."""
    from providers.types import PostType

    known = [post_type.value for post_type in PostType]
    if not isinstance(value, str) or value not in known:
        raise PostSettingsError(f"post_type must be one of {', '.join(known)}; got {value!r}.")
    supported = supported_post_types(account.platform)
    if value not in supported:
        raise PostSettingsError(
            f"post_type {value!r} isn't available for {_platform_label(account)} accounts; "
            f"use one of {', '.join(supported) or '(none)'}."
        )
    return value


def clean_cover_frame_ms(account, value) -> int:
    """``value`` as whole milliseconds for an Instagram ``account``; else :class:`PostSettingsError`."""
    if account.platform not in INSTAGRAM_PLATFORMS:
        raise PostSettingsError(f"cover_frame_ms only applies to Instagram accounts, not {_platform_label(account)}.")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PostSettingsError(f"cover_frame_ms must be a whole number of milliseconds, 0 or more; got {value!r}.")
    return value


def updated_post_settings(account, existing_extra: Mapping | None, data: Mapping) -> dict:
    """``existing_extra`` with the API-shaped ``data`` applied, validated.

    Only the fields present in ``data`` change: a value sets the setting and
    ``None`` removes it. Every other key of ``existing_extra`` (YouTube
    settings, a Pinterest board, anything the composer stored) is kept.
    ``cover_frame_ms`` is refused for a non-Instagram account even as ``None``,
    so a client learns that the field means nothing there.
    """
    out = dict(existing_extra or {})
    if "post_type" in data:
        if data["post_type"] is None:
            out.pop(POST_TYPE_KEY, None)
        else:
            out[POST_TYPE_KEY] = clean_post_type(account, data["post_type"])
    if "cover_frame_ms" in data:
        if account.platform not in INSTAGRAM_PLATFORMS:
            raise PostSettingsError(
                f"cover_frame_ms only applies to Instagram accounts, not {_platform_label(account)}."
            )
        if data["cover_frame_ms"] is None:
            out.pop(COVER_FRAME_KEY, None)
        else:
            out[COVER_FRAME_KEY] = clean_cover_frame_ms(account, data["cover_frame_ms"])
    return out


def json_schema_properties() -> dict:
    """``post_type`` and ``cover_frame_ms`` as JSON Schema properties (for MCP tools)."""
    from providers.types import PostType

    return {
        "post_type": {
            "type": ["string", "null"],
            "enum": [*(post_type.value for post_type in PostType), None],
            "description": (
                "Publish as this post type instead of letting the media decide, e.g. reel for a Facebook Page "
                "Reel (3-90 s) rather than a regular video. Must be one the account's platform supports. "
                "Ignored at publish time when the media can't take it (a Reel needs exactly one video)."
            ),
        },
        "cover_frame_ms": {
            "type": ["integer", "null"],
            "minimum": 0,
            "description": (
                "Instagram accounts only: the Reel's cover frame in milliseconds from the start of the video "
                "(Instagram's thumb_offset). Unset, Instagram uses the first frame."
            ),
        },
    }


def api_post_settings(platform: str, extra: Mapping | None) -> dict:
    """The stored settings in API shape: ``{"post_type": ..., "cover_frame_ms": ...}``, ``None`` when unset."""
    extra = extra or {}
    post_type = extra.get(POST_TYPE_KEY)
    cover = extra.get(COVER_FRAME_KEY) if platform in INSTAGRAM_PLATFORMS else None
    return {
        "post_type": post_type if isinstance(post_type, str) and post_type else None,
        "cover_frame_ms": cover if isinstance(cover, int) and not isinstance(cover, bool) else None,
    }
