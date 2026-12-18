"""Pydantic request/response shapes for the Agent API.

Kept small on purpose: agents will rely on the auto-generated OpenAPI
spec at ``/api/v1/docs``, so every field needs a sensible description.

We deliberately don't expose internal fields like ``workspace_id`` in
request bodies — workspace scope comes from the bearer token, never
from client-supplied JSON. This is the same confused-deputy defence
Postiz uses.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import TYPE_CHECKING, Literal

from ninja import Field, Schema
from pydantic import ConfigDict, field_serializer

from providers import is_video_only, requires_media
from providers.types import PostType

if TYPE_CHECKING:
    from apps.analytics.derive import DerivedMetric
    from apps.composer.models import PlatformPost, Post


def _serialize_utc_z(value: dt.datetime | None) -> str | None:
    """Render a datetime as ISO 8601 with a trailing ``Z`` for UTC.

    Pydantic's default datetime serialization emits ``+00:00`` for UTC,
    while Django's JSON encoder emits ``Z``. Without explicit normalization
    REST and MCP responses can disagree for the same instant.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# /me
# ---------------------------------------------------------------------------


class AccountSummary(Schema):
    id: uuid.UUID
    platform: str
    account_name: str
    account_handle: str = ""
    connection_status: str
    char_limit: int = Field(
        2200,
        description="Maximum caption length the platform accepts. Reject locally before calling /posts.",
    )
    escaped_chars: str = Field(
        "",
        description=(
            "Characters the platform requires escaped, each costing two against ``char_limit``. "
            "LinkedIn escapes its reserved little-text set, so count a caption as "
            "``len(caption) + sum(caption.count(c) for c in escaped_chars)`` before rejecting it. "
            "Empty for platforms that publish the caption verbatim."
        ),
    )
    needs_title: bool = Field(
        False,
        description="True when the platform requires a title (YouTube, Pinterest). When false, the title field is ignored.",
    )
    supports_first_comment: bool = Field(
        True,
        description=(
            "True when the platform can auto-post a first comment after publish. "
            "False for TikTok, Pinterest, Bluesky, Google Business. "
            "LinkedIn Personal returns false when authorized via OIDC instead of the Community Management API. "
            "If false, ``first_comment`` is silently dropped at publish time."
        ),
    )
    requires_video: bool = Field(
        False,
        description=(
            "True when the platform publishes only video (TikTok, YouTube). Scheduling a post "
            "with no video in ``media_asset_ids`` is rejected with 422."
        ),
    )
    requires_media: bool = Field(
        False,
        description=(
            "True when the platform can't publish text alone (Instagram, Pinterest, and the "
            "``requires_video`` platforms). Scheduling a post with no ``media_asset_ids`` is "
            "rejected with 422."
        ),
    )

    @classmethod
    def from_social_account(cls, sa) -> AccountSummary:
        return cls(
            id=sa.id,
            platform=sa.platform,
            account_name=sa.account_name,
            account_handle=getattr(sa, "account_handle", "") or "",
            connection_status=sa.connection_status,
            char_limit=sa.char_limit,
            escaped_chars=sa.escaped_chars,
            needs_title=bool(sa.field_config.get("needs_title", False)),
            supports_first_comment=sa.supports_first_comment(),
            requires_video=is_video_only(sa.platform),
            requires_media=requires_media(sa.platform),
        )


class StorageSummary(Schema):
    used_bytes: int
    limit_bytes: int
    remaining_bytes: int
    plan_slug: str = Field("", description="IntelligenceSubscription plan slug; empty if no active subscription.")


class MeResponse(Schema):
    """Echoes everything the key is scoped to so an agent can self-introspect."""

    api_key_id: uuid.UUID
    workspace_id: uuid.UUID
    workspace_name: str
    organization_id: uuid.UUID
    permissions: list[str]
    storage: StorageSummary
    allowlisted_accounts: list[AccountSummary]


# ---------------------------------------------------------------------------
# /accounts
# ---------------------------------------------------------------------------


class AccountsListResponse(Schema):
    accounts: list[AccountSummary]


# ---------------------------------------------------------------------------
# /posts — write
# ---------------------------------------------------------------------------


PostAction = Literal["draft", "schedule"]


class YouTubeLocalization(Schema):
    """One language's translated title and description."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=100, description="Up to 100 characters; no < or >.")
    description: str = Field("", description="Up to 5,000 bytes (UTF-8), not characters; no < or >.")


class YouTubeSettings(Schema):
    """YouTube settings of a post's YouTube account (stored in its ``platform_extra``).

    The same rules as the composer's YouTube panel. On create, omitted and
    ``null`` both mean "not set" (YouTube's default). On update, an omitted field
    is left as it is and ``null`` unsets it. Language codes are YouTube's
    i18nLanguages ids (``en-GB``, ``es``, ``de``, ``fr``, ``it``, ``ru``,
    ``pt``, ``zh-CN``…; ``es-ES`` is not one) and are checked against YouTube's
    list: one unknown code would fail the whole upload.

    Settings changed after a video is on YouTube reach it only through
    ``POST /posts/{id}/youtube/sync``; nothing is sent automatically.
    """

    model_config = ConfigDict(extra="forbid")

    privacy_status: Literal["public", "unlisted", "private"] | None = Field(None, description="Default public.")
    made_for_kids: bool | None = Field(None, description="Self-declared made for kids. Default false.")
    tags: list[str] | None = Field(
        None,
        description=(
            "At most 500 characters in all as YouTube counts them: commas between tags, and the two quotes "
            "YouTube adds around a tag that contains a space, included."
        ),
    )
    thumbnail_asset_id: uuid.UUID | None = Field(None, description="A JPEG or PNG MediaAsset in this workspace.")
    category_id: str | None = Field(
        None,
        description='An assignable category id for the channel\'s region, e.g. "28" (Science & Technology). '
        "Unset uploads as YouTube's default, 22 (People & Blogs).",
    )
    schedule_mode: Literal["upload_unlisted", "upload_now"] | None = Field(
        None,
        description=(
            "Upload as soon as the post is scheduled. ``upload_unlisted`` (the composer's default): unlisted, so "
            "the link and embed work at once, and BrightBean makes it public at the scheduled time. "
            "``upload_now``: private, and YouTube publishes it at the scheduled time. "
            "null: BrightBean uploads at the scheduled time."
        ),
    )
    contains_synthetic_media: bool | None = Field(None, description="Altered or synthetic content disclosure.")
    has_paid_product_placement: bool | None = Field(
        None, description="Paid promotion: true / false, or null for not declared (nothing is sent)."
    )
    notify_subscribers: bool | None = Field(None, description="Notify subscribers on publish. Default true.")
    license: Literal["youtube", "creativeCommon"] | None = None
    embeddable: bool | None = Field(None, description="Allow embedding. Default true.")
    public_stats_viewable: bool | None = Field(
        None, description="Extended stats public. Default true. The view count and likes stay public anyway."
    )
    recording_date: dt.date | None = None
    default_language: str | None = Field(None, description="Language of the title and description.")
    default_audio_language: str | None = Field(
        None, description="Spoken language. Can't be changed through the API after upload."
    )
    localizations: dict[str, YouTubeLocalization] | None = Field(
        None, description="Translated title/description per language. Needs ``default_language``."
    )

    def as_settings_data(self) -> dict:
        """Only the fields the caller sent (explicit nulls included), JSON-native."""
        return self.model_dump(mode="json", exclude_unset=True)


class PlatformOverride(Schema):
    """Per-account override of the post's title/caption/first_comment.

    Mirrors the three form fields the cookie-authenticated UI accepts
    (see [apps/composer/views.py:85-96]). Maps to the model's
    ``platform_specific_*`` columns on ``PlatformPost``.

    Each field is independent: omit a field (or send ``null``) to keep
    the post's default for that platform. Send a string (including ``""``
    to explicitly blank out the value just for this platform) to apply
    the override.
    """

    social_account_id: uuid.UUID = Field(
        ...,
        description="Must reference an account that is a child of this post.",
    )
    title: str | None = Field(None, max_length=255)
    caption: str | None = Field(None, max_length=10_000)
    first_comment: str | None = Field(None, max_length=10_000)


_POST_TYPE_DESCRIPTION = (
    "How the account publishes the post, when not left to the media: a post type the account's platform "
    "supports, e.g. ``reel`` to publish a Facebook Page video as a Reel (3-90 s) instead of a regular video, "
    "or ``story`` for an Instagram story. Values: " + ", ".join(post_type.value for post_type in PostType) + "; "
    "anything the platform doesn't support is refused with 422. At publish time it is ignored when the media "
    "can't take it (a Reel needs exactly one video), and the media decides."
)
_COVER_FRAME_MS_DESCRIPTION = (
    "Instagram accounts only (422 otherwise): the frame shown as the Reel's cover, in milliseconds from the "
    "start of the video (Instagram's ``thumb_offset``). Unset, Instagram uses the first frame."
)


class GoogleBusinessSettings(Schema):
    """A Google Business Profile post's type and button (the composer's "Post settings" panel).

    An update can carry a button; an event adds a title and dates; an offer
    has a title, dates and optionally a coupon code, a redeem link and terms,
    but no button. A field that does not apply to the type is refused (422).
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["update", "event", "offer"] | None = Field(None, description="Default ``update``.")
    button: Literal["book", "order", "shop", "learn_more", "sign_up", "call"] | None = Field(
        None,
        description="The button under an update or event; ``shop`` is shown as Buy. null: no button.",
    )
    button_url: str | None = Field(
        None, description="The full http(s) link the button opens. Required unless the button is ``call``."
    )
    title: str | None = Field(None, description="Event or offer title (required for those): up to 58 characters.")
    start_date: str | None = Field(None, description="Event or offer start, ``YYYY-MM-DD`` (required for those).")
    start_time: str | None = Field(None, description="``HH:MM``; default 00:00.")
    end_date: str | None = Field(None, description="Event or offer end, ``YYYY-MM-DD`` (required for those).")
    end_time: str | None = Field(None, description="``HH:MM``; default 23:59.")
    coupon_code: str | None = Field(None, description="Offer only: up to 58 characters.")
    redeem_url: str | None = Field(None, description="Offer only: the full http(s) link where it is redeemed.")
    terms: str | None = Field(None, description="Offer only: terms and conditions.")

    def as_settings_data(self) -> dict:
        return self.model_dump(exclude_none=True)


class CreatePostRequest(Schema):
    """Create a draft or directly schedule a post against one account.

    ``social_account_id`` MUST be in the key's allowlist; the auth class
    raises 403 otherwise.
    """

    social_account_id: uuid.UUID = Field(
        ...,
        description="ID of the SocialAccount to target. Must be in the key's allowlist.",
    )
    caption: str = Field(..., max_length=10_000)
    title: str = Field(
        "",
        max_length=255,
        description="Required on platforms where ``needs_title=true`` (YouTube, Pinterest). Ignored otherwise.",
    )
    first_comment: str = Field(
        "",
        max_length=10_000,
        description=(
            "Auto-posted as a reply ~120s after the main post lands. "
            "Silently dropped at publish time when the target account's "
            "``supports_first_comment`` is false (TikTok, Pinterest, "
            "Bluesky, Google Business; LinkedIn Personal in OIDC mode)."
        ),
    )
    internal_notes: str = Field(
        "",
        max_length=10_000,
        description=(
            "Private team-only note. Never published to any platform; surfaced only "
            "to your team via the API and the composer."
        ),
    )
    media_asset_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="MediaAsset IDs already uploaded to the workspace's media library. Position-ordered.",
    )
    platform_overrides: list[PlatformOverride] = Field(
        default_factory=list,
        description=(
            "Optional per-platform overrides of title / caption / first_comment. "
            "Each entry's social_account_id must equal the post's social_account_id "
            "in the current single-account API. Sending a field as ``null`` (or "
            "omitting it) leaves the post's default in place for that platform."
        ),
    )
    action: PostAction = Field(
        "draft",
        description=(
            "``draft`` parks the post for later editing/scheduling; "
            "``schedule`` requires ``scheduled_at`` and queues for publishing."
        ),
    )
    scheduled_at: dt.datetime | None = Field(
        None,
        description="UTC timestamp. Required when ``action='schedule'``.",
    )
    proposed_publish_at: dt.datetime | None = Field(
        None,
        description=(
            "Optional draft-stage suggested publish time (UTC), independent of "
            "``scheduled_at``. Stored as-is — not validated against the future and "
            "never queued for publishing; cleared automatically if the post is scheduled."
        ),
    )
    idempotency_key: str | None = Field(
        None,
        max_length=128,
        description="Optional client-chosen retry key. Same key + same body → replay first response.",
    )
    youtube: YouTubeSettings | None = Field(
        None,
        description="YouTube settings; only for a YouTube ``social_account_id``.",
    )
    post_type: str | None = Field(None, description=_POST_TYPE_DESCRIPTION)
    cover_frame_ms: int | None = Field(None, ge=0, strict=True, description=_COVER_FRAME_MS_DESCRIPTION)
    google_business: GoogleBusinessSettings | None = Field(
        None,
        description=(
            "Post type and button; only for a Google Business Profile ``social_account_id``. "
            'A "Learn more" button: ``{"button": "learn_more", "button_url": "https://…"}``.'
        ),
    )

    def post_settings_data(self) -> dict:
        """``post_type`` / ``cover_frame_ms`` when given; on create ``null`` means not set."""
        from apps.composer.post_settings import API_FIELDS

        return {name: getattr(self, name) for name in API_FIELDS if getattr(self, name) is not None}


class UpdatePostRequest(Schema):
    caption: str | None = Field(None, max_length=10_000)
    title: str | None = Field(None, max_length=255)
    first_comment: str | None = Field(None, max_length=10_000)
    internal_notes: str | None = Field(
        None,
        max_length=10_000,
        description="Private team-only note. Omit (or send null) to leave it unchanged.",
    )
    media_asset_ids: list[uuid.UUID] | None = None
    scheduled_at: dt.datetime | None = Field(
        None,
        description="If the post is currently scheduled, this re-times it. Ignored for drafts.",
    )
    proposed_publish_at: dt.datetime | None = Field(
        None,
        description="Set a draft's suggested publish time (UTC). Sending null is a no-op (cannot clear via PATCH).",
    )
    youtube: YouTubeSettings | None = Field(
        None,
        description=(
            "Change the YouTube settings of the post's YouTube account: omitted fields stay, null unsets. "
            "For a published post use POST /posts/{id}/youtube/sync instead."
        ),
    )
    post_type: str | None = Field(
        None,
        description=(
            _POST_TYPE_DESCRIPTION + " Applies to every account of the post (an API post has one), and each "
            "must support it. Omit to leave it as it is; null removes it."
        ),
    )
    cover_frame_ms: int | None = Field(
        None,
        ge=0,
        strict=True,
        description=(
            _COVER_FRAME_MS_DESCRIPTION + " Applies to the post's Instagram accounts; 422 when it has none. "
            "Omit to leave it as it is; null removes it (first frame)."
        ),
    )
    google_business: GoogleBusinessSettings | None = Field(
        None,
        description=(
            "Replace the type and button of the post's Google Business Profile accounts (422 when it has "
            'none). The object replaces the stored settings as a whole: ``{"type": "update"}`` removes a '
            "button. Omit (or send null) to leave them as they are. A post that is already published is "
            "not changed on Google."
        ),
    )

    def post_settings_data(self) -> dict:
        """``post_type`` / ``cover_frame_ms`` the caller sent, explicit nulls included (null unsets)."""
        from apps.composer.post_settings import API_FIELDS

        return {name: getattr(self, name) for name in API_FIELDS if name in self.model_fields_set}


class ScheduleRequest(Schema):
    scheduled_at: dt.datetime = Field(..., description="UTC timestamp at which the publisher should fire the post.")


class YouTubeSyncRequest(Schema):
    """Edit a post's YouTube video and push the edits (explicit; never automatic)."""

    model_config = ConfigDict(extra="forbid")

    youtube: YouTubeSettings | None = Field(
        None, description="Settings to change first (omitted fields stay, null unsets). Saved unless dry_run."
    )
    title: str | None = Field(
        None, max_length=100, description="New YouTube title (this account only): up to 100 characters, no < or >."
    )
    description: str | None = Field(
        None, max_length=10_000, description="New YouTube description: up to 5,000 bytes (not characters), no < or >."
    )
    dry_run: bool = Field(
        False, description="Compare with YouTube and report what would change; nothing is saved or sent (1 unit)."
    )


class YouTubeDeleteRequest(Schema):
    model_config = ConfigDict(extra="forbid")

    confirm: bool = Field(..., description="Must be true: deleting a YouTube video can't be undone.")


class YouTubeSyncResult(Schema):
    platform_post_id: uuid.UUID
    video_id: str
    changed: list[str] = Field(
        default_factory=list,
        description=(
            "What differed and was sent (or would be, with dry_run): title, description, tags, category_id, "
            "default_language, privacy_status, made_for_kids, contains_synthetic_media, license, embeddable, "
            "public_stats_viewable, localizations.<lang>, recording_date, has_paid_product_placement, thumbnail."
        ),
    )
    not_updatable: list[str] = Field(
        default_factory=list, description="Different on YouTube but not changeable through the API after upload."
    )
    dry_run: bool = False


# ---------------------------------------------------------------------------
# /posts — read
# ---------------------------------------------------------------------------


class YouTubeSettingsResponse(Schema):
    """A YouTube post's stored settings: every field of ``YouTubeSettings``, ``null`` when unset."""

    privacy_status: str | None = None
    made_for_kids: bool | None = None
    tags: list[str] = Field(default_factory=list)
    thumbnail_asset_id: str | None = None
    category_id: str | None = None
    schedule_mode: str | None = None
    contains_synthetic_media: bool | None = None
    has_paid_product_placement: bool | None = None
    notify_subscribers: bool | None = None
    license: str | None = None
    embeddable: bool | None = None
    public_stats_viewable: bool | None = None
    recording_date: str | None = None
    default_language: str | None = None
    default_audio_language: str | None = None
    localizations: dict[str, dict] | None = None


class YouTubeLastAction(Schema):
    action: str = Field("", description="``push``, ``unlist`` or ``delete``.")
    at: str = Field("", description="ISO 8601 time of the action.")
    changed: list[str] = Field(default_factory=list)
    error: str = ""


class YouTubeLiveState(Schema):
    """The video's state on YouTube, from the latest read-back (or BrightBean's record before one)."""

    state: str = Field(
        "",
        description=(
            "``processing``, ``scheduled`` (private, YouTube makes it public at ``publish_at``), "
            "``unlisted_until_launch`` (unlisted, BrightBean makes it public at ``publish_at``), ``private``, "
            "``unlisted``, ``public``, ``failed``, ``rejected`` or ``deleted``."
        ),
    )
    label: str = Field("", description='What the badge says, e.g. "Uploaded · private · public at 3 Dec, 18:00 UTC".')
    detail: str = Field("", description="Why it failed or was rejected, time left processing, ….")
    privacy_status: str = ""
    upload_status: str = Field("", description="YouTube's status.uploadStatus: uploaded, processed, failed, ….")
    processing_status: str = Field("", description="processingDetails.processingStatus.")
    processing_percent: int | None = None
    time_left: str = Field("", description="processingProgress.timeLeftMs, as text.")
    publish_at: str | None = Field(None, description="When YouTube makes it public (RFC 3339, UTC).")
    live: bool = Field(False, description="True when read from YouTube; false = BrightBean's record only.")
    synced_at: str | None = Field(None, description="When it was last read from YouTube.")
    sync_error: str = ""


class YouTubeVideoInfo(Schema):
    """What BrightBean knows about this post's video on YouTube."""

    settings: YouTubeSettingsResponse
    video_id: str = Field("", description="The YouTube video id, once uploaded (early with upload_now).")
    video_url: str = Field("", description="https://www.youtube.com/watch?v=<id>, as soon as the video exists.")
    short_url: str = Field("", description="https://youtu.be/<id>")
    studio_url: str = Field("", description="https://studio.youtube.com/video/<id>/edit")
    embed_html: str = Field("", description="The <iframe> embed code (YouTube's player.embedHtml when read).")
    status: YouTubeLiveState | None = Field(None, description="Live state; GET /posts/{id}/youtube/video has the rest.")
    uploaded_for_publish_at: str | None = Field(
        None,
        description=(
            "upload_now: the time YouTube will make the private video public (RFC 3339, UTC). "
            "Null for upload_unlisted, which BrightBean makes public at the post's scheduled time."
        ),
    )
    deleted: bool = Field(False, description="The video was deleted from YouTube through BrightBean.")
    thumbnail_status: str = Field("", description="``set``, ``pending`` (a Short, after processing), ``failed``.")
    thumbnail_error: str = ""
    last_action: YouTubeLastAction | None = None

    @classmethod
    def from_platform_post(cls, pp: PlatformPost) -> YouTubeVideoInfo:
        from apps.composer.youtube_settings import api_settings
        from apps.publisher import youtube_video

        extra = pp.platform_extra or {}
        settings = api_settings(extra)
        settings["thumbnail_asset_id"] = str(settings["thumbnail_asset_id"]) if settings["thumbnail_asset_id"] else None
        settings["category_id"] = str(settings["category_id"]) if settings["category_id"] else None
        settings["recording_date"] = str(settings["recording_date"]) if settings["recording_date"] else None
        from apps.publisher.youtube_readback import video_state

        vid = youtube_video.video_id(pp)
        state = youtube_video.remote_state(pp)
        thumb = state.get("thumbnail") or {}
        last = state.get("last_action") or None
        owner_ok = extra.get("publish_at_platform_post") == str(pp.id)
        live = video_state(pp, tz="UTC")
        # A video deleted from YouTube keeps its id as the record, but no links.
        linked = "" if youtube_video.is_deleted(pp) else vid
        return cls(
            settings=YouTubeSettingsResponse(**settings),
            video_id=vid or "",
            video_url=youtube_video.watch_url(linked),
            short_url=(live or {}).get("short_url") or "",
            studio_url=youtube_video.studio_url(linked),
            embed_html=(live or {}).get("embed_html") or "",
            status=YouTubeLiveState(
                state=live["state"],
                label=live["label"],
                detail=live["detail"],
                privacy_status=live["privacy_status"] or "",
                upload_status=live["upload_status"] or "",
                processing_status=live["processing_status"] or "",
                processing_percent=live["processing_percent"],
                time_left=live["time_left"] or "",
                publish_at=_serialize_utc_z(live["publish_at"]) if live["publish_at"] else None,
                live=live["live"],
                synced_at=_serialize_utc_z(live["synced_at"]) if live["synced_at"] else None,
                sync_error=live["sync_error"] or "",
            )
            if live
            else None,
            uploaded_for_publish_at=(extra.get("uploaded_for_publish_at") or None) if owner_ok else None,
            deleted=youtube_video.is_deleted(pp),
            thumbnail_status=str(thumb.get("status") or ""),
            thumbnail_error=str(thumb.get("error") or ""),
            last_action=YouTubeLastAction(
                action=str(last.get("action") or ""),
                at=str(last.get("at") or ""),
                changed=[str(c) for c in last.get("changed") or []],
                error=str(last.get("error") or ""),
            )
            if isinstance(last, dict)
            else None,
        )


class PlatformPostSummary(Schema):
    id: uuid.UUID
    social_account_id: uuid.UUID
    platform: str
    status: str
    scheduled_at: dt.datetime | None
    published_at: dt.datetime | None
    platform_post_id: str = ""
    publish_error: str = ""
    permalink: str = Field("", description="The published post's public URL, when the platform gave one.")
    post_type: str | None = Field(
        None,
        description="The post type this account was told to publish as (e.g. ``reel``); null lets the media decide.",
    )
    cover_frame_ms: int | None = Field(
        None, description="Instagram only: the Reel cover frame in ms from the start; null is the first frame."
    )
    youtube: YouTubeVideoInfo | None = Field(None, description="YouTube accounts only: settings and video state.")
    google_business: GoogleBusinessSettings | None = Field(
        None, description="Google Business Profile accounts only: the post's type and button."
    )

    @field_serializer("scheduled_at", "published_at")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)

    @classmethod
    def from_platform_post(cls, pp: PlatformPost) -> PlatformPostSummary:
        from apps.composer.google_business import api_google_business_settings
        from apps.composer.post_settings import api_post_settings

        return cls(
            **api_post_settings(pp.social_account.platform, pp.platform_extra),
            id=pp.id,
            social_account_id=pp.social_account_id,
            platform=pp.social_account.platform,
            status=pp.status,
            scheduled_at=pp.scheduled_at,
            published_at=pp.published_at,
            platform_post_id=pp.platform_post_id or "",
            publish_error=pp.publish_error or "",
            permalink=pp.permalink or "",
            youtube=YouTubeVideoInfo.from_platform_post(pp) if pp.social_account.platform == "youtube" else None,
            google_business=GoogleBusinessSettings(**api_google_business_settings(pp.platform_extra))
            if pp.social_account.platform == "google_business"
            else None,
        )


class PostResponse(Schema):
    id: uuid.UUID
    workspace_id: uuid.UUID
    title: str
    caption: str
    first_comment: str
    internal_notes: str
    scheduled_at: dt.datetime | None
    published_at: dt.datetime | None
    proposed_publish_at: dt.datetime | None
    status: str  # derived aggregate
    platform_posts: list[PlatformPostSummary]
    created_at: dt.datetime
    updated_at: dt.datetime

    @field_serializer("scheduled_at", "published_at", "proposed_publish_at", "created_at", "updated_at")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)

    @classmethod
    def from_post(cls, post: Post, *, include_internal_notes: bool = False) -> PostResponse:
        """Single source of truth for Post → API response shape.

        Used by both the REST router and MCP handlers so the two surfaces
        cannot drift. ``post.platform_posts`` should be prefetched with
        ``social_account`` to avoid an N+1.

        ``internal_notes`` is a team-only field. The composer hides it from
        ``client`` / ``viewer`` workspace roles, so the API/MCP mirror that by
        redacting it to ``""`` unless ``include_internal_notes`` is set. Call
        sites derive that flag from the caller's ``create_posts`` permission
        (see ``_can_view_internal_notes`` in the REST router and MCP handlers).
        It defaults to ``False`` so a new, unconverted call site fails closed —
        redacted — rather than leaking notes.
        """
        # ``.select_related()`` builds a *new* queryset, which discards any
        # prefetch cache and re-queries once per post — an N+1 on list views.
        # Use the cache when the caller prefetched, and fall back otherwise so
        # an un-prefetched single fetch still avoids a query per child.
        if "platform_posts" in getattr(post, "_prefetched_objects_cache", {}):
            children = post.platform_posts.all()
        else:
            children = post.platform_posts.select_related("social_account")
        platform_posts = [PlatformPostSummary.from_platform_post(pp) for pp in children]
        return cls(
            id=post.id,
            workspace_id=post.workspace_id,
            title=post.title,
            caption=post.caption,
            first_comment=post.first_comment,
            internal_notes=post.internal_notes if include_internal_notes else "",
            scheduled_at=post.scheduled_at,
            published_at=post.published_at,
            proposed_publish_at=post.proposed_publish_at,
            status=post.status,
            platform_posts=platform_posts,
            created_at=post.created_at,
            updated_at=post.updated_at,
        )


class YouTubeSyncResponse(Schema):
    results: list[YouTubeSyncResult]
    post: PostResponse


# ---------------------------------------------------------------------------
# /media — write + read
# ---------------------------------------------------------------------------


class MediaAssetResponse(Schema):
    """Single MediaAsset as exposed to the API.

    ``url`` is whatever ``MediaAsset.file.url`` resolves to — a presigned
    URL with a configurable TTL on S3/R2, or a local ``/media/...`` path
    on local storage. Agents should treat it as short-lived and always
    reference the asset by ``id`` in subsequent calls.

    ``last_used_at`` is the max ``created_at`` across every Post that
    references this asset via ``PostMedia``. It is populated only on
    list/detail responses, never on the upload 201.
    """

    id: uuid.UUID
    # ``organization`` is a nullable FK on ``MediaAsset`` (see
    # [apps/media_library/models.py:93-99]). Pre-migration legacy rows can
    # exist with org=NULL, and Pydantic rejects them at response time if
    # this isn't optional. Staging hit this on 2026-06-01 with the agent
    # API media list endpoint.
    organization_id: uuid.UUID | None
    workspace_id: uuid.UUID | None
    filename: str
    media_type: str
    mime_type: str
    file_size: int
    file_size_display: str
    width: int
    height: int
    aspect_ratio: float
    duration: float
    title: str
    alt_text: str
    tags: list[str]
    folder_id: uuid.UUID | None
    is_starred: bool
    is_shared: bool
    processing_status: str
    url: str
    thumbnail_url: str | None
    last_used_at: dt.datetime | None = None
    created_at: dt.datetime
    updated_at: dt.datetime

    @field_serializer("last_used_at", "created_at", "updated_at")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)

    @classmethod
    def from_asset(cls, asset, *, last_used_at: dt.datetime | None = None) -> MediaAssetResponse:
        return cls(
            id=asset.id,
            organization_id=asset.organization_id,
            workspace_id=asset.workspace_id,
            filename=asset.filename,
            media_type=asset.media_type,
            mime_type=asset.mime_type or "",
            file_size=int(asset.file_size or 0),
            file_size_display=asset.file_size_display,
            width=int(asset.width or 0),
            height=int(asset.height or 0),
            aspect_ratio=float(asset.aspect_ratio or 0),
            duration=float(asset.duration or 0),
            title=asset.title or "",
            alt_text=asset.alt_text or "",
            tags=list(asset.tags or []),
            folder_id=asset.folder_id,
            is_starred=bool(asset.is_starred),
            is_shared=bool(asset.is_shared),
            processing_status=asset.processing_status,
            url=_safe_file_url(asset.file),
            thumbnail_url=_safe_file_url(asset.thumbnail) or None,
            last_used_at=last_used_at,
            created_at=asset.created_at,
            updated_at=asset.updated_at,
        )


def _safe_file_url(file_field) -> str:
    """Return ``file_field.url`` if the field is set, else ``""``.

    ``FileField.url`` raises ``ValueError`` when the field is blank, which
    happens for ``thumbnail`` on every asset before async processing
    finishes.
    """
    if not file_field:
        return ""
    try:
        return file_field.url or ""
    except (ValueError, AttributeError):
        return ""


class MediaAssetListResponse(Schema):
    items: list[MediaAssetResponse]
    next_cursor: str | None = None
    limit: int


# ---------------------------------------------------------------------------
# /analytics — read
# ---------------------------------------------------------------------------


class DerivedMetricResponse(Schema):
    """A single derived metric over a rolling window.

    Mirrors ``apps.analytics.derive.DerivedMetric`` but with a stable wire
    shape: agents can rely on every metric carrying the same fields.
    The dataclass itself isn't a Pydantic model, so we route through
    :meth:`from_derived` rather than letting Ninja convert it implicitly.
    """

    key: str = Field(..., description="Metric identifier (e.g. ``views``, ``likes``, ``engagement``).")
    label: str = Field(..., description="Human-readable label for the metric (e.g. ``Views``).")
    kind: str = Field(..., description="Format hint: ``count`` | ``percent`` | ``minutes``.")
    value: float = Field(
        ...,
        description=(
            "Aggregate value over the current window. Sum for ``count`` metrics, "
            "YouTube uses the native whole-period report for every metric, including watch-time totals "
            "and averageViewPercentage. Other platforms may average daily percent/minute values."
        ),
    )
    delta: float = Field(
        ...,
        description=(
            "Percent change vs. the previous equal-length window, calculated by BrightBean. "
            "``0.0`` when there is no prior baseline."
        ),
    )
    series: list[float | None] = Field(
        default_factory=list,
        description=(
            "Daily values for the current window, oldest first. ``null`` for a day the platform "
            "hasn't reported yet (for example YouTube Analytics' 2-3 day lag), which is not a zero."
        ),
    )
    calculated_by_brightbean: bool = Field(
        False,
        description=(
            "``true`` when BrightBean calculated ``value`` rather than the platform reporting it: the "
            "engagement rate, daily averages, and estimates on supported platforms. "
            "Disclosure does not permit prohibited derived metrics. YouTube values are native reports."
        ),
    )
    averaged: bool = Field(False, description="``value`` is BrightBean's average of the platform's daily figures.")
    estimated: bool = Field(
        False,
        description=(
            "``value`` was estimated by BrightBean from other counts — summed per-post deltas when the "
            "platform's account-level analytics weren't available or were older, or differences between "
            "follower totals."
        ),
    )
    comparison_available: bool = Field(True, description="Whether delta has a complete, nonzero comparison baseline.")

    @classmethod
    def from_derived(
        cls, key: str, label: str, derived: DerivedMetric, *, calculated: bool = False
    ) -> DerivedMetricResponse:
        """``calculated`` marks a value BrightBean always computes (the
        engagement rate), on top of what ``derived`` records about itself."""
        return cls(
            key=key,
            label=label,
            kind=derived.kind,
            value=derived.value,
            delta=derived.delta,
            series=list(derived.series),
            calculated_by_brightbean=calculated or derived.averaged or derived.estimated,
            averaged=derived.averaged,
            estimated=derived.estimated,
            comparison_available=derived.comparison_available,
        )


class EngagementCardResponse(Schema):
    rate: DerivedMetricResponse = Field(
        ...,
        description=(
            "Engagement rate = sum(parts) / denom * 100, calculated by BrightBean. The denom is the "
            "first of ``views, reach, impressions, plays`` with data, falling back to the follower count."
        ),
    )
    parts: list[DerivedMetricResponse] = Field(
        default_factory=list,
        description="The component metrics that feed the rate's numerator (likes, comments, shares, …).",
    )
    formula: str | None = Field(
        None,
        description=(
            "How the rate was calculated, e.g. ``(Likes + Comments + Shares) ÷ Views``. "
            "``null`` when there was nothing to divide by yet."
        ),
    )


class ReportingPeriodResponse(Schema):
    start: dt.date
    end: dt.date
    timezone: str
    latest_reported_day: dt.date | None = None


class AccountAnalyticsResponse(Schema):
    """Channel-level analytics summary over a rolling window of days."""

    account_id: uuid.UUID
    platform: str
    account_name: str
    connection_status: str = Field(
        ...,
        description=(
            "``connected``, ``token_expiring``, ``disconnected``, or ``error``. "
            "Disconnected accounts still return historical analytics, but new data may not be flowing."
        ),
    )
    days: int = Field(..., description="Window size (in days) used for derivation. One of 7, 30, or 90.")
    reporting_period: ReportingPeriodResponse | None = None
    analytics_available: bool = Field(
        ...,
        description=(
            "``false`` for platforms whose APIs don't expose aggregate analytics "
            "(currently LinkedIn Personal, Bluesky, Mastodon). Metric arrays are empty when false."
        ),
    )
    unavailable_reason: str | None = Field(
        None,
        description="Human-readable reason the analytics surface is unavailable, when ``analytics_available`` is false.",
    )
    hero_metrics: list[DerivedMetricResponse] = Field(
        default_factory=list,
        description="Top-line per-channel KPIs. YouTube includes separate likes, comments and shares here.",
    )
    engagement: EngagementCardResponse | None = Field(
        None,
        description="Engagement-rate card, or ``null`` when the platform lacks a reach-like denominator.",
    )
    follower_growth: DerivedMetricResponse | None = Field(
        None,
        description="New followers / subscribers gained over the window, when the platform reports it.",
    )
    captured_at: dt.datetime | None = Field(
        None,
        description="Most recent ``captured_at`` across the account's snapshots. ``null`` if no rows yet.",
    )
    next_sync_eta: dt.datetime | None = Field(
        None,
        description=(
            "Approximate next time the background sync will refresh this account. "
            "``null`` for platforms without analytics. Use it to pick a polling delay."
        ),
    )

    @field_serializer("captured_at", "next_sync_eta")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)


class PostMetricTileResponse(Schema):
    """One metric tile in the per-post analytics drawer."""

    key: str
    label: str
    kind: str
    value: float = Field(..., description="Most recent snapshot value for this metric on this post.")
    series: list[float] = Field(
        default_factory=list,
        description="Daily sparkline since publish — one entry per day with a recorded snapshot.",
    )
    is_primary: bool = Field(
        False,
        description="True for the platform's default headline metric (e.g. ``views`` for YouTube).",
    )


class PlatformPostAnalyticsResponse(Schema):
    """Analytics for a single per-platform child of a Post."""

    platform_post_id: uuid.UUID
    social_account_id: uuid.UUID
    platform: str
    status: str
    published_at: dt.datetime | None
    analytics_available: bool = Field(
        ...,
        description=(
            "``false`` for platforms without analytics. ``true`` for everything else — including "
            "drafts and scheduled posts, which simply return empty metric tiles until publish."
        ),
    )
    unavailable_reason: str | None = None
    metric_tiles: list[PostMetricTileResponse] = Field(
        default_factory=list,
        description="One tile per metric this platform reports. Empty until the first snapshot lands.",
    )
    captured_at: dt.datetime | None = Field(
        None,
        description="Most recent ``captured_at`` across this platform-post's snapshots.",
    )
    next_sync_eta: dt.datetime | None = Field(
        None,
        description=(
            "Approximate next sync time based on the post's age: <24h→+1h, 1-7d→+6h, 7-30d→+1d, "
            "30-90d→+7d, >90d→null (syncs have stopped)."
        ),
    )

    @field_serializer("published_at", "captured_at", "next_sync_eta")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)


class PostAnalyticsResponse(Schema):
    """Analytics for a Post, with per-platform breakdown.

    Mirrors ``PostResponse``'s parent-Post-with-platform-children shape so
    agents that already track ``post_id`` from ``schedule_post`` /
    ``create_draft`` can poll analytics without learning new IDs.
    """

    post_id: uuid.UUID
    workspace_id: uuid.UUID
    title: str
    caption: str
    platform_posts: list[PlatformPostAnalyticsResponse]


# ---------------------------------------------------------------------------
# /inbox — read + reply drafting
# ---------------------------------------------------------------------------


class InboxReplyResponse(Schema):
    """One outbound reply to an inbox message.

    A reply is created as ``draft``, then a send step delivers it to the
    platform and moves it to ``sent`` (or ``failed`` with a human-readable
    ``send_error`` if the platform refused it). ``sent_at`` /
    ``platform_reply_id`` are populated only once ``status == "sent"``.
    """

    id: uuid.UUID
    inbox_message_id: uuid.UUID
    status: str
    body: str
    author_email: str = ""
    platform_reply_id: str = ""
    send_error: str = ""
    created_at: dt.datetime
    updated_at: dt.datetime
    sent_at: dt.datetime | None = None

    @field_serializer("created_at", "updated_at", "sent_at")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)

    @classmethod
    def from_reply(cls, reply) -> InboxReplyResponse:
        author = getattr(reply, "author", None)
        return cls(
            id=reply.id,
            inbox_message_id=reply.inbox_message_id,
            status=reply.status,
            body=reply.body,
            author_email=(getattr(author, "email", "") or ""),
            platform_reply_id=reply.platform_reply_id or "",
            send_error=reply.send_error or "",
            created_at=reply.created_at,
            updated_at=reply.updated_at,
            sent_at=reply.sent_at,
        )


class InboxAttachmentResponse(Schema):
    type: str
    url: str = ""


class InboxReplyEligibilityResponse(Schema):
    can_send: bool
    reason: str = ""
    window: str
    standard_reply_until: dt.datetime | None = None
    human_reply_until: dt.datetime | None = None
    human_agent: bool = False

    @field_serializer("standard_reply_until", "human_reply_until")
    def _serialize_deadline(self, value):
        return _serialize_utc_z(value)


class InboxMessageResponse(Schema):
    """An inbound comment / mention / DM / review in the unified inbox."""

    id: uuid.UUID
    workspace_id: uuid.UUID
    social_account_id: uuid.UUID
    platform: str
    message_type: str
    status: str
    sentiment: str
    sender_name: str
    sender_handle: str = ""
    body: str
    related_post_id: uuid.UUID | None = None
    received_at: dt.datetime
    created_at: dt.datetime
    replies: list[InboxReplyResponse] = Field(default_factory=list)
    attachments: list[InboxAttachmentResponse] = Field(default_factory=list)
    reply_eligibility: InboxReplyEligibilityResponse = Field(
        description="Platform and reply-window eligibility for REST/MCP. Sending also requires reply_from_inbox permission."
    )

    @field_serializer("received_at", "created_at")
    def _serialize_dt(self, value: dt.datetime | None) -> str | None:
        return _serialize_utc_z(value)

    @classmethod
    def from_message(cls, message, *, include_replies: bool = False) -> InboxMessageResponse:
        from apps.inbox.reply_policy import reply_eligibility

        replies: list[InboxReplyResponse] = []
        if include_replies:
            if "replies" in getattr(message, "_prefetched_objects_cache", {}):
                rows = message.replies.all()
            else:
                rows = message.replies.select_related("author")
            replies = [InboxReplyResponse.from_reply(r) for r in rows]
        return cls(
            id=message.id,
            workspace_id=message.workspace_id,
            social_account_id=message.social_account_id,
            platform=message.social_account.platform,
            message_type=message.message_type,
            status=message.status,
            sentiment=message.sentiment,
            sender_name=message.sender_name,
            sender_handle=message.sender_handle or "",
            body=message.body or "",
            related_post_id=message.related_post_id,
            received_at=message.received_at,
            created_at=message.created_at,
            replies=replies,
            attachments=message.attachments,
            reply_eligibility=reply_eligibility(message),
        )


class InboxMessagesListResponse(Schema):
    messages: list[InboxMessageResponse]
    limit: int
    next_cursor: str | None = None


class CreateReplyRequest(Schema):
    body: str = Field(..., min_length=1, max_length=10_000, description="The reply text.")
    idempotency_key: str | None = Field(
        None,
        max_length=128,
        description="Optional client-chosen retry key. Same key + same body → replay first response.",
    )
    send: bool = Field(
        False,
        description=(
            "When true, immediately deliver the reply to the platform instead of "
            "leaving it as a draft. Requires the ``reply_from_inbox`` permission."
        ),
    )


class UpdateReplyRequest(Schema):
    body: str = Field(..., min_length=1, max_length=10_000, description="Replacement reply text.")


# ---------------------------------------------------------------------------
# Error envelope (used by the exception handler in api.py)
# ---------------------------------------------------------------------------


class ErrorResponse(Schema):
    error: str
    detail: str | None = None
    tier: str | None = None
    limit: int | None = None
    remaining: int | None = None
    retry_after: int | None = None
    reset_at: dt.datetime | None = None
