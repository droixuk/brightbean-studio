"""YouTube Data API v3 provider."""

from __future__ import annotations

import csv
import gzip
import html
import io
import itertools
import logging
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from typing import IO
from urllib.parse import urlencode, urlsplit

import httpx

from .base import SocialProvider
from .exceptions import APIError, OAuthError, ProviderError, PublishError, QuotaExceededError, TokenExpiredError
from .google_errors import (
    AUTH_REASONS,
    QUOTA_REASONS,
    THROTTLE_REASONS,
    google_error_reasons,
    next_google_quota_reset,
)
from .text import html_to_text
from .types import (
    AccountMetrics,
    AccountProfile,
    AuthType,
    CommentResult,
    InboxMessage,
    MediaType,
    OAuthTokens,
    PostMetrics,
    PostType,
    PublishContent,
    PublishResult,
    RateLimitConfig,
    ReplyResult,
)

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API_BASE = "https://www.googleapis.com/youtube/v3"
UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"
ANALYTICS_BASE = "https://youtubeanalytics.googleapis.com/v2"
# The bulk Reporting API (DROIX): reporting jobs, their daily report files and
# the file downloads (``downloadUrl`` lives under ``/v1/media/``).
REPORTING_BASE = "https://youtubereporting.googleapis.com/v1"
_REPORTING_HOST = urlsplit(REPORTING_BASE).hostname
# A safety bound on any paged Reporting list; a channel has a handful of jobs
# and at most ~60 days of reports per job.
_REPORTING_MAX_PAGES = 50
# A combined report for a busy channel is a few MB; allow a slow link.
_REPORT_DOWNLOAD_TIMEOUT = 120.0

# ``videos.insert``: both the resumable-session POST and the PUT that carries
# the bytes, whose Location URL keeps this path and adds an ``upload_id``.
# Matched on the path rather than the whole upload host, because
# ``thumbnails.set`` lives under ``/upload/`` too but is charged to the regular
# pool.
_VIDEOS_INSERT_PATH = urlsplit(f"{UPLOAD_BASE}/videos").path

# YouTube Analytics caps a ``filters=video==<id>,<id>,...`` list at 500 IDs
# per request. Larger inputs to :meth:`YouTubeProvider.get_post_analytics`
# are split into multiple requests transparently.
_ANALYTICS_VIDEO_FILTER_CHUNK = 500

# ``videos.list`` accepts up to 50 ids in one ``id=a,b,c`` request and charges
# the same 1 quota unit as a single-id call, so batching is a straight 50x
# reduction in quota spend for the per-post metrics sweep.
_DATA_API_VIDEO_ID_CHUNK = 50

# How long to stand down after a per-second throttle (as opposed to a spent
# daily quota). Long enough for a burst to clear, short enough that a momentary
# spike doesn't cost the rest of the day's syncing.
_THROTTLE_COOLDOWN = timedelta(minutes=5)

# Bounds on a routine comment poll. Both exist because ``commentThreads.list``
# charges a quota unit per page against a budget the whole deployment shares,
# and an unbounded walk of a channel's history repeated all day is what spends
# it. See :meth:`YouTubeProvider.get_messages`.
#
# The lookback is the width of the early exit, not a guess at clock skew: a
# comment thread sorts by its *top-level* comment, so a thread answered a minute
# ago can sit behind threads published hours later. Two hours buys several pages
# of slack on a busy channel; anything a reply older than that needs is the
# weekly deep sweep's job, because no finite lookback catches a reply to a
# year-old video.
_COMMENT_LOOKBACK = timedelta(hours=2)

# The backstop for a channel busy enough that even its recent traffic runs past
# the lookback. Five pages is 500 threads — far more than a 30-minute window
# produces on any real channel, so hitting it means something unusual.
_MAX_COMMENT_PAGES = 5

# The deep sweep's ceiling. Larger, because walking further back is its whole
# job — but not absent: without a cap a channel with 50,000 threads spends 500
# units in one synchronous call inside a 5-minute cycle, which is the exact
# failure the bounds above exist to prevent. 50 pages reaches 5,000 threads,
# deep enough that anything past it is history no comment poll should be
# reconstructing.
_MAX_DEEP_COMMENT_PAGES = 50


# The writable fields of a video's ``status`` part. ``videos.update`` resets any
# of these left out of the request, so a status change sends them all back.
_WRITABLE_VIDEO_STATUS_KEYS = (
    "privacyStatus",
    "publishAt",
    "embeddable",
    "license",
    "publicStatsViewable",
    "selfDeclaredMadeForKids",
    "containsSyntheticMedia",
)

# The snippet fields a read-modify-write sends back. ``videos.update`` lists
# title, description, tags, categoryId and defaultLanguage as modifiable;
# ``defaultAudioLanguage`` is not, and is echoed unchanged so it can't be lost.
_SNIPPET_ROUND_TRIP_KEYS = ("title", "description", "tags", "categoryId", "defaultLanguage", "defaultAudioLanguage")

# Limits from the ``videos`` resource reference: a title is at most 100
# characters, a description (and each localized one) at most 5,000 *bytes*,
# neither may contain ``<`` or ``>``, and the tag list is at most 500
# characters counting the commas between tags and the quotation marks YouTube
# puts around a tag that contains a space.
TITLE_MAX_CHARS = 100
DESCRIPTION_MAX_BYTES = 5000
TAGS_MAX_CHARS = 500

VALID_PRIVACY_STATUSES = ("public", "unlisted", "private")
VALID_LICENSES = ("youtube", "creativeCommon")

# YouTube's default for an upload that names no category ("People & Blogs").
DEFAULT_CATEGORY_ID = "22"

_RECORDING_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def strip_angle_brackets(text) -> str:
    """``text`` without ``<`` and ``>``, which YouTube refuses in titles and descriptions."""
    return str(text or "").replace("<", "").replace(">", "")


def truncate_utf8(text: str, max_bytes: int) -> str:
    """``text`` cut to at most ``max_bytes`` UTF-8 bytes, never mid-character."""
    encoded = (text or "").encode("utf-8")
    if len(encoded) <= max_bytes:
        return text or ""
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def youtube_title(text) -> str:
    """A title YouTube accepts: no ``<``/``>``, at most 100 characters."""
    return strip_angle_brackets(text).strip()[:TITLE_MAX_CHARS]


def youtube_description(text) -> str:
    """A description YouTube accepts: no ``<``/``>``, at most 5,000 UTF-8 bytes."""
    return truncate_utf8(strip_angle_brackets(text), DESCRIPTION_MAX_BYTES)


def youtube_tag_cost(tag: str) -> int:
    """Characters one tag spends of the 500: its length, plus 2 quotes if it has a space."""
    return len(tag) + (2 if any(ch.isspace() for ch in tag) else 0)


def youtube_tags_length(tags) -> int:
    """How YouTube counts a tag list against its 500-character limit."""
    tags = [str(t) for t in tags or []]
    return sum(youtube_tag_cost(t) for t in tags) + max(0, len(tags) - 1)


def fit_youtube_tags(tags, *, max_tag_chars: int | None = None) -> list[str]:
    """Clean, de-duplicate and cut a tag list to what YouTube accepts.

    Tags are kept in order until the next one would take the list past 500
    characters (as :func:`youtube_tags_length` counts them); the rest are
    dropped, because one over-long list fails the whole upload with
    ``invalidTags``.
    """
    out: list[str] = []
    seen: set[str] = set()
    total = 0
    for raw in tags or []:
        tag = strip_angle_brackets(raw).strip()
        if max_tag_chars:
            tag = tag[:max_tag_chars].strip()
        if not tag or tag in seen:
            continue
        cost = youtube_tag_cost(tag) + (1 if out else 0)
        if total + cost > TAGS_MAX_CHARS:
            break
        seen.add(tag)
        out.append(tag)
        total += cost
    return out


def youtube_recording_date(value) -> str:
    """``recordingDetails.recordingDate`` for a ``YYYY-MM-DD`` date, or ""."""
    value = str(value or "").strip()[:10]
    if not _RECORDING_DATE_RE.match(value):
        return ""
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return ""
    return f"{value}T00:00:00Z"


def youtube_localizations(localizations, *, default_language: str) -> dict:
    """The ``localizations`` map YouTube accepts, from ``{lang: {title, description}}``.

    A language without a title, or equal to the video's default language, is
    left out (YouTube takes the default language's text from the snippet).
    """
    out: dict = {}
    for lang, loc in (localizations or {}).items():
        if not isinstance(loc, dict) or lang == default_language:
            continue
        title = youtube_title(loc.get("title"))
        if not title:
            continue
        out[str(lang)] = {"title": title, "description": youtube_description(loc.get("description"))}
    return out


def build_video_resource(extra: Mapping, *, title: str, description: str, publish_at: str = "") -> tuple:
    """The ``videos.insert`` body, its ``part`` list and extra query parameters.

    ``extra`` is the post's YouTube settings (``platform_extra``). Optional
    settings are sent only when set, so a post that never uses one keeps
    YouTube's own default for it:

    - ``category_id`` (else ``DEFAULT_CATEGORY_ID``)
    - ``contains_synthetic_media``: the "altered or synthetic content" disclosure
    - ``has_paid_product_placement``: paid promotion. Since 2026-11-16 YouTube
      reads a missing value as "not declared", not "no"
    - ``license``, ``embeddable``, ``public_stats_viewable``
    - ``recording_date`` (``YYYY-MM-DD``)
    - ``default_language`` / ``default_audio_language``: i18nLanguages ids
    - ``localizations``: ``{lang: {"title", "description"}}``, only alongside
      ``default_language``
    - ``notify_subscribers``: ``False`` turns off the subscriber notification
    """
    privacy_status = extra.get("privacy_status") or "public"
    if privacy_status not in VALID_PRIVACY_STATUSES:
        privacy_status = "public"
    # YouTube only accepts publishAt on a private video, so it overrides the
    # privacy the post asked for.
    if publish_at:
        privacy_status = "private"

    snippet: dict = {
        "title": youtube_title(title),
        "description": youtube_description(description),
        "tags": fit_youtube_tags(extra.get("tags") or []),
        "categoryId": str(extra.get("category_id") or DEFAULT_CATEGORY_ID),
    }
    status: dict = {
        "privacyStatus": privacy_status,
        "selfDeclaredMadeForKids": bool(extra.get("self_declared_made_for_kids", False)),
    }
    metadata: dict = {"snippet": snippet, "status": status}
    parts = ["snippet", "status"]
    params: dict = {}

    if publish_at:
        status["publishAt"] = publish_at
    if extra.get("contains_synthetic_media") is not None:
        status["containsSyntheticMedia"] = bool(extra["contains_synthetic_media"])
    if extra.get("license") in VALID_LICENSES:
        status["license"] = extra["license"]
    if extra.get("embeddable") is not None:
        status["embeddable"] = bool(extra["embeddable"])
    if extra.get("public_stats_viewable") is not None:
        status["publicStatsViewable"] = bool(extra["public_stats_viewable"])

    default_language = str(extra.get("default_language") or "").strip()
    if default_language:
        snippet["defaultLanguage"] = default_language
    default_audio_language = str(extra.get("default_audio_language") or "").strip()
    if default_audio_language:
        snippet["defaultAudioLanguage"] = default_audio_language
    localizations = youtube_localizations(extra.get("localizations"), default_language=default_language)
    if localizations and default_language:
        metadata["localizations"] = localizations
        parts.append("localizations")

    if extra.get("has_paid_product_placement") is not None:
        metadata["paidProductPlacementDetails"] = {"hasPaidProductPlacement": bool(extra["has_paid_product_placement"])}
        parts.append("paidProductPlacementDetails")

    recording_date = youtube_recording_date(extra.get("recording_date"))
    if recording_date:
        metadata["recordingDetails"] = {"recordingDate": recording_date}
        parts.append("recordingDetails")

    if extra.get("notify_subscribers") is False:
        params["notifySubscribers"] = "false"
    return metadata, parts, params


def thumbnail_error_message(exc: Exception) -> str:
    """A sentence for the team about a failed ``thumbnails.set``, free of response bodies."""
    if isinstance(exc, QuotaExceededError):
        return "YouTube's daily API quota ran out before the custom thumbnail could be set."
    if isinstance(exc, TokenExpiredError):
        return "YouTube rejected the channel's access token; reconnect the channel, then set the thumbnail again."
    if isinstance(exc, OSError):
        return "The thumbnail image couldn't be read from the media library."
    status_code = getattr(exc, "status_code", None)
    if status_code == 403:
        return (
            "YouTube refused the custom thumbnail. The channel may not be allowed custom thumbnails yet "
            "(it needs to be verified in YouTube Studio)."
        )
    if status_code in (400, 413):
        return "YouTube refused the thumbnail image. It must be a JPEG or PNG under 50 MB."
    if status_code:
        return f"YouTube couldn't set the custom thumbnail (HTTP {status_code})."
    return "YouTube couldn't set the custom thumbnail."


def youtube_publish_at(value) -> str:
    """``value`` as the RFC 3339 UTC timestamp YouTube's ``publishAt`` takes, or "".

    Accepts an aware datetime or an ISO-8601 string; a naive value is read as UTC.
    """
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if not isinstance(value, datetime):
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quota_scope_for(url: str) -> str:
    """Which of YouTube's separately metered budgets a request to ``url`` spends.

    Read off the request because the response cannot say: Google refuses a
    spent budget with the same ``quotaExceeded`` / ``youtube.quota`` whichever
    one it is. The request can — only the Analytics host spends the Analytics
    quota, and only ``videos.insert`` spends the upload bucket.

    Each is kept apart because a block is keyed on this name, and a refusal
    filed under the wrong one stops calls that still have budget: the
    Analytics sync because the Data API ran dry, or the inbox, analytics and
    health checks for the rest of the day because 100 uploads went out.

    ``search.list`` has its own bucket too, but nothing here calls it. The
    Reporting API (DROIX) is a separate API with its own per-project limits, so
    its refusals are filed under "reporting" and stop nothing else.
    """
    if url.startswith(ANALYTICS_BASE):
        return "analytics"
    if url.startswith(REPORTING_BASE):
        return "reporting"
    if urlsplit(url).path.rstrip("/") == _VIDEOS_INSERT_PATH:
        return "upload"
    return "data"


def comment_text(snippet: dict) -> str:
    """A comment's text as the author typed it.

    ``textOriginal`` when YouTube returns it (only guaranteed for the
    channel's own comments), else ``textDisplay`` — plain text when asked for
    with ``textFormat=plainText``. ``html_to_text`` is the safety net for a
    response that still carries HTML or entities.
    """
    return html_to_text(snippet.get("textOriginal") or snippet.get("textDisplay") or "")


class YouTubeMessageBatch(list[InboxMessage]):
    """Messages plus the cursor left by a page cap, if the walk is incomplete."""

    def __init__(self, messages: list[InboxMessage], next_page_token: str | None = None):
        super().__init__(messages)
        self.next_page_token = next_page_token


class YouTubeProvider(SocialProvider):
    """YouTube Data API v3 provider using Google OAuth 2.0."""

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    @property
    def platform_name(self) -> str:
        return "YouTube"

    @property
    def auth_type(self) -> AuthType:
        return AuthType.OAUTH2

    @property
    def max_caption_length(self) -> int:
        return 5000

    @property
    def supported_post_types(self) -> list[PostType]:
        return [PostType.VIDEO, PostType.SHORT]

    @property
    def supported_media_types(self) -> list[MediaType]:
        return [MediaType.MP4, MediaType.MOV]

    @property
    def required_scopes(self) -> list[str]:
        scopes = [
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.readonly",
            "https://www.googleapis.com/auth/youtube.force-ssl",
        ]
        if self.include_analytics_scopes:
            scopes.extend(self.analytics_only_scopes)
        return scopes

    @property
    def analytics_only_scopes(self) -> list[str]:
        # Required for the YouTube Analytics API (watch time, retention,
        # demographics). Only requested when analytics is enabled so the
        # Google OAuth consent screen doesn't list it when not needed.
        return ["https://www.googleapis.com/auth/yt-analytics.readonly"]

    @property
    def rate_limits(self) -> RateLimitConfig:
        # Since 2026-06-01 the Data API meters three daily budgets, each per
        # Google Cloud project (so shared by every channel on this deployment)
        # and each reset at midnight US/Pacific: ``videos.insert`` and
        # ``search.list`` get 100 calls apiece at 1 unit a call, and every other
        # method shares the regular 10,000 units. An upload therefore no longer
        # spends the pool the inbox, analytics and health check live on — its
        # custom thumbnail (``thumbnails.set``, 50 units) and first comment
        # (``commentThreads.insert``, 50) still do.
        return RateLimitConfig(
            requests_per_hour=600,
            requests_per_day=10000,
            publish_per_day=100,
            extra={"quota_units_per_day": 10000, "videos_insert_per_day": 100, "search_list_per_day": 100},
        )

    # ------------------------------------------------------------------
    # OAuth
    # ------------------------------------------------------------------

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = {
            "client_id": self.credentials["client_id"],
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(self.required_scopes),
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            data={
                "code": code,
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"YouTube token exchange failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        return OAuthTokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token"),
            expires_in=body.get("expires_in"),
            scope=body.get("scope"),
            raw_response=body,
        )

    def refresh_token(self, refresh_token: str) -> OAuthTokens:
        resp = self._request(
            "POST",
            TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "grant_type": "refresh_token",
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"YouTube token refresh failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        return OAuthTokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token", refresh_token),
            expires_in=body.get("expires_in"),
            scope=body.get("scope"),
            raw_response=body,
        )

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    def get_profile(self, access_token: str, *, channel_id: str | None = None) -> AccountProfile:
        resp = self._request(
            "GET",
            f"{API_BASE}/channels",
            access_token=access_token,
            params={"part": "snippet,statistics", "mine": "true"},
        )
        body = resp.json()
        items = body.get("items", [])
        if not items:
            return AccountProfile(platform_id="", name="Unknown")

        if channel_id:
            while not any(item.get("id") == channel_id for item in items) and body.get("nextPageToken"):
                resp = self._request(
                    "GET",
                    f"{API_BASE}/channels",
                    access_token=access_token,
                    params={"part": "snippet,statistics", "mine": "true", "pageToken": body["nextPageToken"]},
                )
                body = resp.json()
                items = body.get("items", [])
            channel = next((item for item in items if item.get("id") == channel_id), None)
            if channel is None:
                return AccountProfile(platform_id="", name="Unknown")
        else:
            channel = items[0]
        snippet = channel.get("snippet", {})
        stats = channel.get("statistics", {})
        thumbnails = snippet.get("thumbnails", {})
        avatar = thumbnails.get("default", {}).get("url") or thumbnails.get("medium", {}).get("url")
        return AccountProfile(
            platform_id=channel["id"],
            name=snippet.get("title", ""),
            handle=snippet.get("customUrl"),
            avatar_url=avatar,
            follower_count=int(stats.get("subscriberCount", 0)),
            extra={
                "view_count": int(stats.get("viewCount", 0)),
                "video_count": int(stats.get("videoCount", 0)),
            },
        )

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish_post(self, access_token: str, content: PublishContent) -> PublishResult:
        if content.post_type not in (PostType.VIDEO, PostType.SHORT):
            raise PublishError(
                "YouTube only supports VIDEO and SHORT post types",
                platform=self.platform_name,
                retryable=False,
            )

        title = content.title or content.text or ""
        description = content.description or content.text or ""

        # Shorts: add #Shorts tag if not already present
        if content.post_type == PostType.SHORT and "#Shorts" not in title:
            title = f"{title} #Shorts".strip()

        # "Upload now, go public later": YouTube's own scheduling. The video is
        # uploaded private and YouTube itself makes it public at ``publishAt``.
        # Set by the engine, never by the composer.
        publish_at = youtube_publish_at(content.extra.get("publish_at"))
        metadata, parts, extra_params = build_video_resource(
            content.extra, title=title, description=description, publish_at=publish_at
        )

        # Step 1: Initiate resumable upload
        init_resp = self._request(
            "POST",
            f"{UPLOAD_BASE}/videos",
            access_token=access_token,
            params={"uploadType": "resumable", "part": ",".join(parts), **extra_params},
            json=metadata,
        )
        upload_uri = init_resp.headers.get("Location")
        if not upload_uri:
            raise PublishError(
                "YouTube did not return a resumable upload URI",
                platform=self.platform_name,
            )

        # Step 2: Upload video binary. Streamed from disk — reading it into a
        # bytes object first put the entire video in RSS, which on a small
        # worker dyno is the difference between publishing and an OOM kill.
        if content.media_files:
            video_path = content.media_files[0]
            video_size = os.path.getsize(video_path)

            with open(video_path, "rb") as video:
                upload_resp = self._request(
                    "PUT",
                    upload_uri,
                    headers={
                        "Content-Type": "video/*",
                        "Content-Length": str(video_size),
                    },
                    data=video,
                    timeout=300.0,
                )
            upload_body = upload_resp.json()
            video_id = upload_body.get("id", "")

            # Step 3 (optional): the custom thumbnail. Its outcome goes back to
            # the engine as ``youtube_thumbnail`` (never the resource itself —
            # persisting that copies it into composer settings, clones and
            # history), so a failure reaches the team instead of only a log.
            # A Short's thumbnail only takes once YouTube has processed the
            # video (2026-11-03), so the engine asks for it to be deferred.
            extra: dict = {}
            thumbnail_path = content.extra.get("thumbnail_file")
            if video_id and thumbnail_path:
                if content.extra.get("defer_thumbnail") or content.post_type == PostType.SHORT:
                    extra["youtube_thumbnail"] = {"status": "pending"}
                else:
                    try:
                        self.set_thumbnail(access_token, video_id, thumbnail_path)
                        extra["youtube_thumbnail"] = {"status": "set"}
                    except Exception as exc:
                        logger.warning("Custom thumbnail upload failed for video %s: %s", video_id, exc)
                        extra["youtube_thumbnail"] = {"status": "failed", "error": thumbnail_error_message(exc)}

            return PublishResult(
                platform_post_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
                extra=extra,
            )

        raise PublishError(
            "No video file provided (media_files required)",
            platform=self.platform_name,
            retryable=False,
        )

    def get_video_status(self, access_token: str, video_id: str) -> dict:
        """The ``status`` part of one of the channel's videos (``videos.list``, 1 unit).

        Raises :class:`PublishError` when YouTube no longer has the video.
        """
        resp = self._request(
            "GET",
            f"{API_BASE}/videos",
            access_token=access_token,
            params={"part": "status", "id": video_id},
        )
        items = (self._safe_json(resp) or {}).get("items") or []
        if not items:
            raise PublishError(
                f"YouTube video {video_id} was not found",
                platform=self.platform_name,
                retryable=False,
            )
        return items[0].get("status") or {}

    def update_video_status(
        self,
        access_token: str,
        video_id: str,
        *,
        privacy_status: str,
        publish_at=None,
    ) -> dict:
        """Change a video's privacy and scheduled publish time (``videos.update``, part=status).

        ``videos.update`` replaces the whole ``status`` part: a writable field
        left out is reset to its default, which would silently undo the AI
        disclosure or the made-for-kids answer given at upload. So the current
        status is read first and sent back with only the privacy and
        ``publishAt`` changed. ``publish_at=None`` clears any scheduled time.
        """
        current = self.get_video_status(access_token, video_id)
        status = {key: current[key] for key in _WRITABLE_VIDEO_STATUS_KEYS if key in current}
        status["privacyStatus"] = privacy_status
        status.pop("publishAt", None)
        when = youtube_publish_at(publish_at)
        if when:
            status["privacyStatus"] = "private"
            status["publishAt"] = when
        resp = self._request(
            "PUT",
            f"{API_BASE}/videos",
            access_token=access_token,
            params={"part": "status"},
            json={"id": video_id, "status": status},
        )
        return (self._safe_json(resp) or {}).get("status") or status

    # ------------------------------------------------------------------
    # Editing an uploaded video (DROIX)
    # ------------------------------------------------------------------

    def set_thumbnail(self, access_token: str, video_id: str, path: str) -> None:
        """``thumbnails.set`` (50 units) from a JPEG or PNG file."""
        with open(path, "rb") as tf:
            thumb_data = tf.read()
        ext = path.lower().rsplit(".", 1)[-1]
        thumb_ct = "image/png" if ext == "png" else "image/jpeg"
        self._request(
            "POST",
            f"{UPLOAD_BASE}/thumbnails/set",
            access_token=access_token,
            params={"videoId": video_id, "uploadType": "media"},
            headers={"Content-Type": thumb_ct, "Content-Length": str(len(thumb_data))},
            data=thumb_data,
            timeout=60.0,
        )

    def get_video(self, access_token: str, video_id: str, parts: str) -> dict:
        """One of the channel's videos with ``parts`` (``videos.list``, 1 unit).

        Raises :class:`PublishError` when YouTube no longer has the video.
        """
        resp = self._request(
            "GET",
            f"{API_BASE}/videos",
            access_token=access_token,
            params={"part": parts, "id": video_id},
        )
        items = (self._safe_json(resp) or {}).get("items") or []
        if not items:
            raise PublishError(
                f"YouTube video {video_id} was not found",
                platform=self.platform_name,
                retryable=False,
            )
        return items[0]

    def video_processed(self, access_token: str, video_id: str) -> str:
        """``"succeeded"``, ``"processing"`` or ``"failed"`` for an uploaded video (1 unit)."""
        item = self.get_video(access_token, video_id, "status,processingDetails")
        processing = ((item.get("processingDetails") or {}).get("processingStatus") or "").lower()
        upload = ((item.get("status") or {}).get("uploadStatus") or "").lower()
        if processing == "succeeded" or upload == "processed":
            return "succeeded"
        if processing in ("failed", "terminated") or upload in ("failed", "rejected", "deleted"):
            return "failed"
        return "processing"

    def update_video(self, access_token: str, video_id: str, desired: Mapping, *, dry_run: bool = False) -> dict:
        """Bring an uploaded video in line with ``desired``; return what differed.

        ``desired`` holds only what BrightBean manages, in YouTube's names:
        ``snippet`` (``title``, ``description``, ``tags``, ``categoryId``,
        ``defaultLanguage``, ``defaultAudioLanguage``), ``status`` (any of
        ``_WRITABLE_VIDEO_STATUS_KEYS``), ``localizations``
        (``{lang: {title, description}}``), ``recordingDate`` and
        ``hasPaidProductPlacement``. A key left out is left as it is on YouTube.

        ``videos.update`` deletes a mutable property the request leaves out, so
        the video is read first (``videos.list``, 1 unit) and every touched part
        is sent back whole with only the differences applied; snippet updates
        always carry ``categoryId``. Translations are merged, never replaced: a
        language added in YouTube Studio stays. Nothing is written when nothing
        differs, and nothing at all with ``dry_run`` (50 units otherwise).

        Returns ``{"changed": [field, ...], "not_updatable": [field, ...]}``.
        ``defaultAudioLanguage`` can't be changed after upload through the API,
        so a difference there is reported, not sent.
        """
        parts_read = "snippet,status,localizations,recordingDetails,paidProductPlacementDetails"
        current = self.get_video(access_token, video_id, parts_read)
        changed: list[str] = []
        not_updatable: list[str] = []
        body: dict = {"id": video_id}
        send_parts: list[str] = []

        # snippet ---------------------------------------------------------
        cur_snippet = current.get("snippet") or {}
        want_snippet = dict(desired.get("snippet") or {})
        snippet = {key: cur_snippet[key] for key in _SNIPPET_ROUND_TRIP_KEYS if cur_snippet.get(key) not in (None, "")}
        snippet.setdefault("title", "")
        snippet.setdefault("categoryId", DEFAULT_CATEGORY_ID)
        if "tags" not in snippet:
            snippet["tags"] = []
        snippet_changed = False
        for key in ("title", "description", "tags", "categoryId", "defaultLanguage"):
            if key not in want_snippet:
                continue
            new = want_snippet[key]
            if key == "tags":
                new = list(new or [])
                old = list(cur_snippet.get("tags") or [])
            else:
                new = str(new or "")
                old = str(cur_snippet.get(key) or "")
            if key == "defaultLanguage" and not new:
                continue  # never clear it: translations depend on it
            if new != old:
                snippet[key] = new
                changed.append({"categoryId": "category_id", "defaultLanguage": "default_language"}.get(key, key))
                snippet_changed = True
        want_audio = str(want_snippet.get("defaultAudioLanguage") or "")
        if want_audio and want_audio != str(cur_snippet.get("defaultAudioLanguage") or ""):
            not_updatable.append("default_audio_language")
        if snippet_changed:
            body["snippet"] = snippet
            send_parts.append("snippet")

        # status ----------------------------------------------------------
        cur_status = current.get("status") or {}
        want_status = dict(desired.get("status") or {})
        status = {key: cur_status[key] for key in _WRITABLE_VIDEO_STATUS_KEYS if key in cur_status}
        status_changed = False
        names = {
            "privacyStatus": "privacy_status",
            "embeddable": "embeddable",
            "license": "license",
            "publicStatsViewable": "public_stats_viewable",
            "selfDeclaredMadeForKids": "made_for_kids",
            "containsSyntheticMedia": "contains_synthetic_media",
        }
        for key, name in names.items():
            if key not in want_status or want_status[key] is None:
                continue
            new = want_status[key]
            if key in cur_status and cur_status.get(key) == new:
                continue
            if key not in cur_status and new is False and key in ("selfDeclaredMadeForKids", "containsSyntheticMedia"):
                # Absent reads as "no" for these two; restating it changes nothing.
                continue
            status[key] = new
            changed.append(name)
            status_changed = True
        if status.get("privacyStatus") != "private":
            # YouTube only keeps publishAt on a private video.
            status.pop("publishAt", None)
        if status_changed:
            body["status"] = status
            send_parts.append("status")

        # localizations ---------------------------------------------------
        want_locs = desired.get("localizations") or {}
        if want_locs:
            cur_locs = current.get("localizations") or {}
            default_language = str(
                (body.get("snippet") or {}).get("defaultLanguage") or cur_snippet.get("defaultLanguage") or ""
            )
            if not default_language:
                not_updatable.append("localizations")
            else:
                merged = {lang: dict(loc) for lang, loc in cur_locs.items() if isinstance(loc, dict)}
                locs_changed = False
                for lang, loc in want_locs.items():
                    if lang == default_language:
                        continue
                    new = {"title": loc.get("title") or "", "description": loc.get("description") or ""}
                    old = cur_locs.get(lang) or {}
                    if new != {"title": old.get("title") or "", "description": old.get("description") or ""}:
                        merged[lang] = new
                        changed.append(f"localizations.{lang}")
                        locs_changed = True
                if locs_changed:
                    body["localizations"] = merged
                    send_parts.append("localizations")

        # recordingDetails --------------------------------------------------
        want_date = desired.get("recordingDate") or ""
        if want_date:
            cur_date = str((current.get("recordingDetails") or {}).get("recordingDate") or "")
            if cur_date[:10] != want_date[:10]:
                body["recordingDetails"] = {"recordingDate": want_date}
                send_parts.append("recordingDetails")
                changed.append("recording_date")

        # paidProductPlacementDetails ---------------------------------------
        want_paid = desired.get("hasPaidProductPlacement")
        if want_paid is not None:
            cur_paid = (current.get("paidProductPlacementDetails") or {}).get("hasPaidProductPlacement")
            if cur_paid is None or bool(cur_paid) != bool(want_paid):
                body["paidProductPlacementDetails"] = {"hasPaidProductPlacement": bool(want_paid)}
                send_parts.append("paidProductPlacementDetails")
                changed.append("has_paid_product_placement")

        if send_parts and not dry_run:
            self._request(
                "PUT",
                f"{API_BASE}/videos",
                access_token=access_token,
                params={"part": ",".join(send_parts)},
                json=body,
            )
        return {"changed": changed, "not_updatable": not_updatable}

    def delete_video(self, access_token: str, video_id: str) -> None:
        """``videos.delete`` (50 units). A video YouTube no longer has counts as deleted."""
        try:
            self._request("DELETE", f"{API_BASE}/videos", access_token=access_token, params={"id": video_id})
        except APIError as exc:
            if exc.status_code != 404:
                raise

    # ------------------------------------------------------------------
    # Composer options (DROIX): categories and languages
    # ------------------------------------------------------------------

    def list_video_categories(self, access_token: str, *, region_code: str = "US", hl: str = "en_GB") -> list[dict]:
        """Assignable categories for ``region_code`` (``videoCategories.list``, 1 unit)."""
        body = self._request(
            "GET",
            f"{API_BASE}/videoCategories",
            access_token=access_token,
            params={"part": "snippet", "regionCode": region_code or "US", "hl": hl},
        ).json()
        out = []
        for item in body.get("items") or []:
            snippet = item.get("snippet") or {}
            if item.get("id") and snippet.get("assignable"):
                out.append({"id": str(item["id"]), "title": html.unescape(snippet.get("title") or "")})
        return out

    def list_i18n_languages(self, access_token: str, *, hl: str = "en_GB") -> list[dict]:
        """YouTube's language ids and names (``i18nLanguages.list``, 1 unit)."""
        body = self._request(
            "GET",
            f"{API_BASE}/i18nLanguages",
            access_token=access_token,
            params={"part": "snippet", "hl": hl},
        ).json()
        out = []
        for item in body.get("items") or []:
            snippet = item.get("snippet") or {}
            code = snippet.get("hl") or item.get("id")
            if code:
                out.append({"id": str(code), "name": html.unescape(snippet.get("name") or str(code))})
        return out

    def get_channel_country(self, access_token: str, channel_id: str) -> str:
        """The channel's country (``snippet.country``), or "" when unset (1 unit)."""
        params = {"part": "snippet"}
        if channel_id:
            params["id"] = channel_id
        else:
            params["mine"] = "true"
        body = self._request("GET", f"{API_BASE}/channels", access_token=access_token, params=params).json()
        items = body.get("items") or []
        return str(((items[0].get("snippet") or {}).get("country") or "") if items else "").upper()

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------

    def publish_comment(self, access_token: str, post_id: str, text: str) -> CommentResult:
        resp = self._request(
            "POST",
            f"{API_BASE}/commentThreads",
            access_token=access_token,
            params={"part": "snippet"},
            json={
                "snippet": {
                    "videoId": post_id,
                    "topLevelComment": {
                        "snippet": {
                            "textOriginal": text,
                        }
                    },
                }
            },
        )
        body = resp.json()
        comment_id = body.get("id", "")
        return CommentResult(
            platform_comment_id=comment_id,
            extra=body,
        )

    # ------------------------------------------------------------------
    # Inbox
    # ------------------------------------------------------------------

    def get_messages(
        self,
        access_token: str,
        since: datetime | None = None,
        *,
        deep: bool = False,
        page_token: str | None = None,
        channel_id: str | None = None,
        stored_reply_counts: Callable[[list[str]], Mapping[str, int]] | None = None,
    ) -> YouTubeMessageBatch:
        """Comment threads on this channel, newest first.

        ``commentThreads.list`` costs a quota unit per page, and the Data API
        grants 10,000 units a day to the whole OAuth client — every account
        connected to this deployment, not each one. So walking a channel's
        entire comment history on a poll that repeats all day is the one thing
        this must not do: ten channels deep-paging every five minutes spend the
        day's budget before noon, and then nearly everything YouTube stops —
        the inbox, analytics, reconnecting the accounts, and the thumbnail and
        first comment on each new video — until the quota rolls over at
        midnight US/Pacific. Only the upload itself carries on, because
        ``videos.insert`` draws on a bucket of its own.

        A normal poll therefore stops early. ``order=time`` returns threads
        newest first, so once a page ends older than ``since`` there is nothing
        newer behind it. ``_COMMENT_LOOKBACK`` widens that edge, because a
        thread sorts by its *top-level* comment: one answered today can sit
        pages deep behind its original publish date. ``_MAX_COMMENT_PAGES`` is
        the backstop for a channel whose recent traffic alone runs long.

        ``deep=True`` drops the early exit for the weekly sweep and raises the
        per-call page cap. A capped batch returns ``next_page_token`` so the
        caller can resume later without spending an unbounded number of units
        in one cycle. It still honours ``since`` when deciding what to emit.

        The two ``since`` filters below are deliberately separate. A thread
        whose top-level comment predates ``since`` can still carry a reply
        posted seconds ago, so skipping the whole thread — as this did — lost
        the reply with it.

        ``channel_id`` is the channel stored at connect time. Passing it skips
        the ``channels.list`` lookup, which was half of every routine poll's
        cost for an answer that never changes. Without it the lookup still
        runs, for a row that predates the stored id.

        ``stored_reply_counts`` is asked, once per page, how many replies are
        already stored for the threads on that page that YouTube only partly
        embeds. A history walk otherwise fetches every reply page of every such
        thread, even one the previous sweep imported in full. A thread is
        skipped only when the stored count *equals* ``totalReplyCount``: a
        higher stored count means replies were deleted upstream and may hide a
        new one, so it is fetched. Embedded replies are always read.
        """
        if not channel_id:
            # Counted before the call, not after, so a request that raises
            # still shows up in the tally — and counted with ``+=`` so an auth
            # retry adds to what the first attempt bought instead of replacing
            # it. A refusal on quota is not charged upstream, so this is a
            # ceiling on the real spend, which is the safe direction to be
            # wrong in. See SocialProvider.last_call_quota_units.
            self.last_call_quota_units += 1
            ch_resp = self._request(
                "GET",
                f"{API_BASE}/channels",
                access_token=access_token,
                params={"part": "id", "mine": "true"},
            )
            ch_items = ch_resp.json().get("items", [])
            if not ch_items:
                return YouTubeMessageBatch([])
            channel_id = ch_items[0]["id"]

        # How far back a page may reach before paging stops. ``None`` means "no
        # floor" — a first sync (no ``since``) and the deep sweep both want the
        # page cap, or nothing at all, to be what ends the walk.
        cutoff = None if (since is None or deep) else since - _COMMENT_LOOKBACK
        max_pages = _MAX_DEEP_COMMENT_PAGES if deep else _MAX_COMMENT_PAGES

        messages: list[InboxMessage] = []
        pages = 0
        continuation: str | None = None

        while True:
            params: dict = {
                "part": "snippet,replies",
                "allThreadsRelatedToChannelId": channel_id,
                "maxResults": 100,
                "order": "time",
                # Without it bodies arrive as HTML (escaped entities, <br>,
                # <a> tags) and the inbox shows "&#39;" to the team.
                "textFormat": "plainText",
            }
            if page_token:
                params["pageToken"] = page_token

            self.last_call_quota_units += 1
            resp = self._request(
                "GET",
                f"{API_BASE}/commentThreads",
                access_token=access_token,
                params=params,
            )
            body = resp.json()
            pages += 1

            # The oldest thread on this page, for the early exit below. Read
            # from the response rather than tracked through the loop so a
            # thread skipped for emission still counts toward how far back the
            # page reached.
            oldest_on_page: datetime | None = None

            # Threads YouTube only partly embedded. Looked up per page so a
            # walk capped at a few pages never loads the whole history's counts.
            stored_counts: Mapping[str, int] = {}
            if (deep or since is None) and stored_reply_counts is not None:
                partial = [
                    thread["snippet"]["topLevelComment"]["id"]
                    for thread in body.get("items", [])
                    if thread["snippet"].get("totalReplyCount", 0) > len(thread.get("replies", {}).get("comments", []))
                ]
                if partial:
                    stored_counts = stored_reply_counts(partial)

            for thread in body.get("items", []):
                top_snippet = thread["snippet"]["topLevelComment"]["snippet"]
                published = datetime.fromisoformat(top_snippet["publishedAt"].replace("Z", "+00:00"))
                if oldest_on_page is None or published < oldest_on_page:
                    oldest_on_page = published

                top_comment_id = thread["snippet"]["topLevelComment"]["id"]
                video_id = top_snippet["videoId"]

                if not since or published >= since:
                    messages.append(
                        self._comment_message(top_comment_id, top_snippet, published, video_id=video_id, parent_id="")
                    )

                # YouTube embeds only a subset for threads with many replies.
                # A full history walk must fetch the rest or its new replies to
                # old threads can remain invisible despite reaching the thread.
                replies = thread.get("replies", {}).get("comments", [])
                total_replies = thread["snippet"].get("totalReplyCount", 0)
                already_stored = stored_counts.get(top_comment_id) == total_replies
                if (deep or since is None) and total_replies > len(replies) and not already_stored:
                    replies = self._all_comment_replies(access_token, top_comment_id)
                for reply in replies:
                    r_snippet = reply["snippet"]
                    r_published = datetime.fromisoformat(r_snippet["publishedAt"].replace("Z", "+00:00"))
                    if since and r_published < since:
                        continue
                    messages.append(
                        self._comment_message(
                            reply["id"], r_snippet, r_published, video_id=video_id, parent_id=top_comment_id
                        )
                    )

            page_token = body.get("nextPageToken")
            if not page_token:
                break

            # Newest-first ordering means a page that already reaches past the
            # cutoff has nothing newer behind it.
            if cutoff is not None and oldest_on_page is not None and oldest_on_page < cutoff:
                break

            if pages >= max_pages:
                # Not an error — a busy channel legitimately runs long. Worth
                # saying out loud because a channel that caps every poll is one
                # whose older comments only ever reach the inbox via the weekly
                # deep sweep, and one that caps the *sweep* has history no
                # comment poll will ever reach.
                logger.warning(
                    "YouTube comment poll hit the %d-page cap for channel %s (deep=%s)",
                    max_pages,
                    channel_id,
                    deep,
                )
                continuation = page_token
                break

        return YouTubeMessageBatch(messages, continuation)

    @staticmethod
    def _comment_message(
        comment_id: str, snippet: dict, published: datetime, *, video_id: str, parent_id: str
    ) -> InboxMessage:
        """One comment resource as an inbox message.

        ``post_id`` repeats the video id so ``resolve_related_posts`` links
        comments on videos published from Brightbean. ``sender_handle`` is the
        display name (YouTube's ``@handle``), not the opaque channel id, which
        is kept as ``author_channel_id``.
        """
        author_channel_id = (snippet.get("authorChannelId") or {}).get("value", "")
        display_name = snippet.get("authorDisplayName", "")
        extra = {
            "video_id": video_id,
            "post_id": video_id,
            "comment_id": comment_id,
            "author_channel_id": author_channel_id,
            "sender_handle": display_name or author_channel_id,
            "sender_avatar_url": snippet.get("authorProfileImageUrl", ""),
        }
        if parent_id:
            extra["parent_id"] = parent_id
        return InboxMessage(
            platform_message_id=comment_id,
            sender_id=author_channel_id,
            sender_name=display_name,
            text=comment_text(snippet),
            timestamp=published,
            message_type="comment",
            extra=extra,
        )

    def _all_comment_replies(self, access_token: str, parent_id: str) -> list[dict]:
        """Fetch every reply when ``commentThreads.list`` embeds only a subset.

        This is used for initial imports and deep sweeps, not the frequent
        routine poll. The latter stays bounded by its thread-page allowance.
        """
        replies: list[dict] = []
        page_token: str | None = None
        while True:
            params = {"part": "snippet", "parentId": parent_id, "maxResults": 100, "textFormat": "plainText"}
            if page_token:
                params["pageToken"] = page_token
            self.last_call_quota_units += 1
            body = self._request("GET", f"{API_BASE}/comments", access_token=access_token, params=params).json()
            replies.extend(body.get("items", []))
            page_token = body.get("nextPageToken")
            if not page_token:
                return replies

    def reply_to_comment(self, access_token: str, comment_id: str, text: str, extra: dict | None = None) -> ReplyResult:
        """Reply to a comment. YouTube answers on the comments endpoint, so this is the same call.

        YouTube threads one level deep: a reply can only be posted under a
        TOP-LEVEL comment. Answering a reply therefore targets its parent,
        the thread's top-level comment.
        """
        parent_id = str((extra or {}).get("parent_id") or "")
        return self.reply_to_message(access_token, parent_id or comment_id, text, extra)

    def reply_to_message(
        self,
        access_token: str,
        message_id: str,
        text: str,
        extra: dict | None = None,
        *,
        human_agent: bool = False,
    ) -> ReplyResult:
        resp = self._request(
            "POST",
            f"{API_BASE}/comments",
            access_token=access_token,
            params={"part": "snippet"},
            json={
                "snippet": {
                    "parentId": message_id,
                    "textOriginal": text,
                }
            },
        )
        body = resp.json()
        return ReplyResult(platform_message_id=body.get("id", ""), extra=body)

    # ------------------------------------------------------------------
    # Captions and playlists (DROIX)
    #
    # Called after the video exists, by apps.publisher.youtube_followups.
    # All of them accept the youtube.force-ssl scope requested at connect.
    # Quota (regular 10,000-unit pool): captions.insert 400, captions.update
    # 450, captions.list 50, captions.delete 50, playlists.list 1 per page,
    # playlistItems.list 1, playlistItems.insert 50.
    # ------------------------------------------------------------------

    def _caption_upload(
        self, method: str, access_token: str, metadata: dict, content: bytes, *, filename: str = ""
    ) -> dict:
        """One ``multipart/related`` request to the captions upload endpoint.

        The metadata part is the caption resource, the media part the file.
        A random boundary, checked against the file, keeps a caption line from
        ever ending the part early.
        """
        import json

        boundary = f"bb-caption-{os.urandom(12).hex()}"
        while boundary.encode() in content:
            boundary = f"bb-caption-{os.urandom(12).hex()}"
        media_type = "text/vtt" if filename.lower().endswith(".vtt") else "application/octet-stream"
        body = b"".join(
            [
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
                json.dumps(metadata).encode(),
                f"\r\n--{boundary}\r\nContent-Type: {media_type}\r\n\r\n".encode(),
                content,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        resp = self._request(
            method,
            f"{UPLOAD_BASE}/captions",
            access_token=access_token,
            params={"uploadType": "multipart", "part": "snippet"},
            headers={
                "Content-Type": f"multipart/related; boundary={boundary}",
                "Content-Length": str(len(body)),
            },
            data=body,
            timeout=120.0,
        )
        return self._safe_json(resp) or {}

    def upload_caption(
        self,
        access_token: str,
        video_id: str,
        *,
        language: str,
        name: str,
        content: bytes,
        filename: str = "",
        is_draft: bool = False,
    ) -> dict:
        """Add a caption track to a video (``captions.insert``, 400 units). Returns the caption resource."""
        self.last_call_quota_units += 400
        metadata = {"snippet": {"videoId": video_id, "language": language, "name": name, "isDraft": is_draft}}
        return self._caption_upload("POST", access_token, metadata, content, filename=filename)

    def update_caption(
        self,
        access_token: str,
        caption_id: str,
        *,
        content: bytes,
        filename: str = "",
        is_draft: bool = False,
    ) -> dict:
        """Replace a caption track's file (``captions.update``, 450 units). Returns the caption resource."""
        self.last_call_quota_units += 450
        metadata = {"id": caption_id, "snippet": {"isDraft": is_draft}}
        return self._caption_upload("PUT", access_token, metadata, content, filename=filename)

    def list_captions(self, access_token: str, video_id: str) -> list[dict]:
        """The video's caption tracks, ASR included (``captions.list``, 50 units)."""
        self.last_call_quota_units += 50
        resp = self._request(
            "GET",
            f"{API_BASE}/captions",
            access_token=access_token,
            params={"part": "snippet", "videoId": video_id},
        )
        return list((self._safe_json(resp) or {}).get("items") or [])

    def delete_caption(self, access_token: str, caption_id: str) -> None:
        """Remove a caption track (``captions.delete``, 50 units)."""
        self.last_call_quota_units += 50
        self._request("DELETE", f"{API_BASE}/captions", access_token=access_token, params={"id": caption_id})

    def list_playlists(self, access_token: str, *, max_pages: int = 10) -> list[dict]:
        """The channel's own playlists (``playlists.list?mine=true``, 1 unit per 50).

        Returns ``[{"id", "title", "privacy_status", "item_count"}]`` in
        YouTube's order. ``max_pages`` bounds the walk (500 playlists).
        """
        playlists: list[dict] = []
        page_token = None
        for _ in range(max_pages):
            params = {"part": "snippet,status,contentDetails", "mine": "true", "maxResults": 50}
            if page_token:
                params["pageToken"] = page_token
            self.last_call_quota_units += 1
            body = self._safe_json(
                self._request("GET", f"{API_BASE}/playlists", access_token=access_token, params=params)
            )
            for item in (body or {}).get("items") or []:
                if not item.get("id"):
                    continue
                playlists.append(
                    {
                        "id": item["id"],
                        "title": (item.get("snippet") or {}).get("title", ""),
                        "privacy_status": (item.get("status") or {}).get("privacyStatus", ""),
                        "item_count": (item.get("contentDetails") or {}).get("itemCount"),
                    }
                )
            page_token = (body or {}).get("nextPageToken")
            if not page_token:
                break
        return playlists

    def find_playlist_item(self, access_token: str, playlist_id: str, video_id: str) -> str | None:
        """The id of ``video_id``'s entry in ``playlist_id``, or None (``playlistItems.list``, 1 unit)."""
        self.last_call_quota_units += 1
        resp = self._request(
            "GET",
            f"{API_BASE}/playlistItems",
            access_token=access_token,
            params={"part": "id", "playlistId": playlist_id, "videoId": video_id, "maxResults": 1},
        )
        items = (self._safe_json(resp) or {}).get("items") or []
        return items[0].get("id") if items else None

    def add_to_playlist(self, access_token: str, playlist_id: str, video_id: str) -> str:
        """Add a video to a playlist (``playlistItems.insert``, 50 units). Returns the playlist item id."""
        self.last_call_quota_units += 50
        resp = self._request(
            "POST",
            f"{API_BASE}/playlistItems",
            access_token=access_token,
            params={"part": "snippet"},
            json={
                "snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )
        return (self._safe_json(resp) or {}).get("id", "")

    # ------------------------------------------------------------------
    # Error classification
    # ------------------------------------------------------------------

    def _error_for_response(self, response: httpx.Response, *, now: datetime | None = None) -> ProviderError:
        """Tell Google's 403s apart.

        Google answers a spent daily quota with **403**, not 429, so the base
        class's status-code check never recognised it and every quota failure
        arrived as a generic :class:`APIError` — indistinguishable from a
        permission refusal. That is how an exhausted quota came to tell healthy
        accounts to reconnect, and how the analytics sync kept hammering an API
        that had already said "not until tomorrow".

        A genuine permission 403 (``reason: "forbidden"`` /
        ``"insufficientPermissions"``) deliberately falls through to ``super()``
        and stays an ``APIError``, because that is what
        ``apps.analytics.tasks._is_insufficient_scope`` reads to flag the
        account for reconnect.

        ``now`` exists so both deadline branches below share one clock read.
        Two live reads can straddle Pacific midnight and land a day apart, and
        a caller that needs a pinned moment (a test, say) can supply it instead
        of patching this module's imports.
        """
        body = self._safe_json(response)
        reasons = google_error_reasons(body)
        now = now or datetime.now(UTC)
        scope = _quota_scope_for(str(response.url))

        if reasons & QUOTA_REASONS:
            return QuotaExceededError(
                f"{self.platform_name} daily quota exhausted ({scope} quota)",
                resets_at=next_google_quota_reset(now),
                quota_scope=scope,
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )

        if reasons & THROTTLE_REASONS:
            return QuotaExceededError(
                f"{self.platform_name} request rate throttled ({scope} quota)",
                resets_at=now + _THROTTLE_COOLDOWN,
                quota_scope=scope,
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )

        if response.status_code == 401 or (reasons & AUTH_REASONS):
            return TokenExpiredError(
                f"{self.platform_name} rejected the access token",
                status_code=response.status_code,
                platform=self.platform_name,
                raw_response=body,
            )

        return super()._error_for_response(response)

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    post_metrics_batch_size = _DATA_API_VIDEO_ID_CHUNK

    def get_post_metrics(self, access_token: str, post_id: str) -> PostMetrics:
        """Per-video counts from the YouTube Data API ``videos.list?part=statistics``.

        Only the counts the Data API exposes: views, likes, comments. Watch
        time, average view percentage, and shares are intentionally absent
        — those live on the Analytics API and are batched per channel by
        :meth:`get_post_analytics`.

        A video the API doesn't return — deleted, private, or never ours —
        yields an empty :class:`PostMetrics`, which is the contract callers of
        the single-post path have always relied on. The batch path reports the
        same situation by *omitting* the id instead; see
        :meth:`get_post_metrics_batch`.
        """
        return self.get_post_metrics_batch(access_token, [post_id]).get(post_id, PostMetrics())

    def get_post_metrics_batch(
        self, access_token: str, post_ids: list[str], *, video_meta: dict[str, dict] | None = None
    ) -> dict[str, PostMetrics]:
        """Per-video counts for many videos, 50 ids per request.

        ``video_meta``, when given, is filled with ``{video_id: {"title",
        "thumbnail_url"}}`` from the same requests: ``part=snippet`` rides
        along for free, because ``videos.list`` costs 1 unit whatever parts
        it returns.

        ``videos.list`` charges 1 quota unit whether it is asked for one id or
        fifty, so asking one at a time spent 50x the quota it needed to. That
        overspend is what put the daily budget within reach of a single bad
        sync loop.

        Videos the API omits (deleted, made private, not on this channel) are
        absent from the returned dict — never present with zeros, which would
        overwrite a real history with a flat line.
        """
        if not post_ids:
            return {}

        result: dict[str, PostMetrics] = {}
        for offset in range(0, len(post_ids), _DATA_API_VIDEO_ID_CHUNK):
            chunk = post_ids[offset : offset + _DATA_API_VIDEO_ID_CHUNK]
            resp = self._request(
                "GET",
                f"{API_BASE}/videos",
                access_token=access_token,
                params={
                    "part": "snippet,statistics" if video_meta is not None else "statistics",
                    "id": ",".join(chunk),
                },
            )
            for item in resp.json().get("items", []) or []:
                video_id = item.get("id")
                if not video_id:
                    continue
                result[video_id] = self._post_metrics_from_statistics(item.get("statistics", {}) or {})
                if video_meta is not None:
                    video_meta[video_id] = self._video_meta_from_snippet(item.get("snippet") or {})
        return result

    def get_video_snippets(self, access_token: str, video_ids: list[str]) -> dict[str, dict]:
        """Title and thumbnail for up to 50 videos in ONE ``videos.list`` call (1 unit).

        Ids beyond the first 50 are ignored: the caller bounds what it asks
        for so a poll never spends more than one unit here. Videos the API
        omits are absent from the result.
        """
        ids = [v for v in video_ids if v][:_DATA_API_VIDEO_ID_CHUNK]
        if not ids:
            return {}
        self.last_call_quota_units += 1
        resp = self._request(
            "GET",
            f"{API_BASE}/videos",
            access_token=access_token,
            params={"part": "snippet", "id": ",".join(ids)},
        )
        return {
            item["id"]: self._video_meta_from_snippet(item.get("snippet") or {})
            for item in resp.json().get("items", []) or []
            if item.get("id")
        }

    @staticmethod
    def _video_meta_from_snippet(snippet: dict) -> dict:
        thumbnails = snippet.get("thumbnails") or {}
        thumb = next(
            (
                (thumbnails.get(size) or {}).get("url")
                for size in ("medium", "high", "default")
                if (thumbnails.get(size) or {}).get("url")
            ),
            "",
        )
        return {"title": html.unescape(snippet.get("title") or ""), "thumbnail_url": thumb or ""}

    @staticmethod
    def _post_metrics_from_statistics(stats: dict) -> PostMetrics:
        """Build :class:`PostMetrics` from one ``videos.list`` ``statistics`` block."""
        views = int(stats.get("viewCount", 0))
        likes = int(stats.get("likeCount", 0))
        comments = int(stats.get("commentCount", 0))
        return PostMetrics(
            video_views=views,
            likes=likes,
            comments=comments,
            engagements=likes + comments,
            extra={
                "favorite_count": int(stats.get("favoriteCount", 0)),
                "reported_metrics": {
                    key: float(stats[api_key])
                    for api_key, key in (("viewCount", "views"), ("likeCount", "likes"), ("commentCount", "comments"))
                    if api_key in stats
                },
            },
        )

    def get_comments_by_id(self, access_token, comment_ids):
        """Refresh retained comments, including replies and edited text."""
        result = {}
        for offset in range(0, len(comment_ids), 50):
            ids = comment_ids[offset : offset + 50]
            try:
                response = self._request(
                    "GET",
                    f"{API_BASE}/comments",
                    access_token=access_token,
                    params={"part": "snippet", "id": ",".join(ids), "textFormat": "plainText"},
                )
            except APIError as exc:
                if exc.status_code != 404:
                    raise
                # A single missing ID can fail the whole batch. Isolate it;
                # never delete every other comment based on that one 404.
                if len(ids) > 1:
                    split = len(ids) // 2
                    result.update(self.get_comments_by_id(access_token, ids[:split]))
                    result.update(self.get_comments_by_id(access_token, ids[split:]))
                continue
            result.update({item["id"]: item.get("snippet", {}) for item in response.json().get("items", [])})
        return result

    _CHANNEL_METRICS = {
        "views": "views",
        "likes": "likes",
        "comments": "comments",
        "shares": "shares",
        "estimatedMinutesWatched": "watch_time",
        "averageViewPercentage": "avg_view_pct",
        "subscribersGained": "subscribers",
    }

    def _channel_report(self, access_token, channel_id, start, end, *, daily=False):
        """Parse columns by name; only returned numeric cells are observations."""
        import math
        from datetime import date

        params = {
            "ids": f"channel=={channel_id}",
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            "metrics": ",".join(self._CHANNEL_METRICS),
        }
        if daily:
            params.update(dimensions="day", sort="day", maxResults=200)
        result = []
        while True:
            body = self._request("GET", f"{ANALYTICS_BASE}/reports", access_token=access_token, params=params).json()
            columns = [h.get("name") for h in body.get("columnHeaders", [])]
            rows = body.get("rows", [])
            for cells in rows:
                record = dict(zip(columns, cells, strict=False))
                metrics = {}
                for api_key, key in self._CHANNEL_METRICS.items():
                    value = record.get(api_key)
                    if value is not None:
                        try:
                            number = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(number):
                            metrics[key] = number
                if daily:
                    if record.get("day"):
                        day = date.fromisoformat(record["day"])
                        if start <= day <= end:
                            result.append({"date": day, "metrics": metrics})
                else:
                    return metrics
            if not daily or len(rows) < 200:
                return result if daily else {}
            params["startIndex"] = params.get("startIndex", 1) + len(rows)

    def get_channel_daily_metrics(self, access_token, channel_id, start, end):
        return self._channel_report(access_token, channel_id, start, end, daily=True)

    def get_channel_period_metrics(self, access_token, channel_id, start, end):
        return self._channel_report(access_token, channel_id, start, end)

    def get_account_metrics(self, access_token: str, date_range: tuple[datetime, datetime]) -> AccountMetrics:
        """Channel-level metrics from the YouTube Analytics API.

        Fetches the metrics the YouTube Data API can't provide per-video:
        watch time, average view %, subscribers gained, and shares.
        Views/likes/comments come from per-post snapshots so the main page
        stays consistent with the per-post drawer; shares is the exception
        because ``videos.list?part=statistics`` exposes no shareCount field.

        Per-video equivalents of the channel-level watch-time / avg-view-% /
        shares triple come from :meth:`get_post_analytics`, which calls the
        same ``/reports`` endpoint with ``dimensions=video`` and the video
        IDs as a filter.

        Callers must pass a single-day ``date_range`` — Analytics returns one
        aggregated row across [startDate, endDate], and the sync layer writes
        it as a single day's snapshot. Larger ranges would silently collapse
        into one cell.

        Requires the ``yt-analytics.readonly`` scope. The YouTube Analytics
        API typically lags 1–2 days behind real-time.
        """
        start_date = date_range[0].date().isoformat()
        end_date = date_range[1].date().isoformat()
        resp = self._request(
            "GET",
            f"{ANALYTICS_BASE}/reports",
            access_token=access_token,
            params={
                "ids": "channel==MINE",
                "startDate": start_date,
                "endDate": end_date,
                "metrics": "estimatedMinutesWatched,averageViewPercentage,subscribersGained,shares",
            },
        )
        body = resp.json()
        headers = body.get("columnHeaders", [])
        rows = body.get("rows", [])
        if not rows or not rows[0]:
            return AccountMetrics()

        index = {col.get("name", ""): i for i, col in enumerate(headers)}
        row = rows[0]

        def _value_or_none(name: str) -> float | None:
            """Return float value if Analytics returned the column (even 0), else None.

            Distinguishes "metric not in the response" (None) from "metric
            returned 0" (0.0). Falsy-zero guards downstream incorrectly drop
            real 0-value days otherwise.
            """
            i = index.get(name)
            if i is None or i >= len(row) or row[i] is None:
                return None
            try:
                return float(row[i])
            except (TypeError, ValueError):
                return None

        extra: dict = {}
        for api_key, catalog_key in (
            ("estimatedMinutesWatched", "watch_time"),
            ("averageViewPercentage", "avg_view_pct"),
            ("subscribersGained", "subscribers"),
            ("shares", "shares"),
        ):
            v = _value_or_none(api_key)
            if v is not None:
                extra[catalog_key] = v
        return AccountMetrics(extra=extra)

    def get_post_analytics(
        self,
        access_token: str,
        post_ids: list[str],
        date_range: tuple[datetime, datetime],
        *,
        deadline: datetime | None = None,
    ) -> dict[str, PostMetrics]:
        """Per-video metrics from the YouTube Analytics API, batched.

        Returns ``{video_id: PostMetrics}`` populated with ``extra``:
        ``watch_time`` (estimatedMinutesWatched), ``avg_view_pct``
        (averageViewPercentage), and ``shares``. These are the per-video
        metrics the Data API v3 ``statistics`` part can't provide — the
        catalog keys match the ones :func:`apps.analytics.tasks._post_metrics_to_dict`
        reads from ``PostMetrics.extra`` via ``_GENERIC_POST_EXTRA_KEYS``.

        One ``/reports`` request covers every video in ``post_ids`` via
        ``dimensions=video`` and ``filters=video==<id>,<id>,...``. The
        endpoint caps the filter at 500 IDs per request, so longer inputs
        are split into multiple calls and merged.

        Videos that have no activity in the window are omitted from the
        Analytics response and will be absent from the returned dict —
        callers should treat that as "no data" rather than "all zeros".

        Requires the ``yt-analytics.readonly`` scope (same as
        :meth:`get_account_metrics`). The Analytics API typically lags
        1–2 days behind real-time.

        ``deadline`` stops between 500-video filter chunks and returns the
        partial result collected so far, allowing the hourly worker to resume
        the remaining videos on its next pass.
        """
        if not post_ids:
            return {}

        start_date = date_range[0].date().isoformat()
        end_date = date_range[1].date().isoformat()
        result: dict[str, PostMetrics] = {}

        for offset in range(0, len(post_ids), _ANALYTICS_VIDEO_FILTER_CHUNK):
            if deadline is not None and datetime.now(UTC) >= deadline:
                logger.warning("YouTube Analytics post metrics stopped at the task deadline")
                break
            chunk = post_ids[offset : offset + _ANALYTICS_VIDEO_FILTER_CHUNK]
            resp = self._request(
                "GET",
                f"{ANALYTICS_BASE}/reports",
                access_token=access_token,
                params={
                    "ids": "channel==MINE",
                    "startDate": start_date,
                    "endDate": end_date,
                    "metrics": "estimatedMinutesWatched,averageViewPercentage,shares",
                    "dimensions": "video",
                    "filters": f"video=={','.join(chunk)}",
                },
            )
            body = resp.json()
            headers = body.get("columnHeaders", []) or []
            rows = body.get("rows", []) or []
            index = {col.get("name", ""): i for i, col in enumerate(headers)}
            video_idx = index.get("video")
            if video_idx is None:
                continue

            # API column → indexes used below. Pre-computed once per chunk so
            # the inner row loop is a flat lookup. Same semantics as the
            # closure in ``get_account_metrics``: missing column → key
            # omitted; present column with a 0 → 0 is preserved (not dropped
            # as falsy).
            watch_idx = index.get("estimatedMinutesWatched")
            avp_idx = index.get("averageViewPercentage")
            shares_idx = index.get("shares")

            for row in rows:
                if video_idx >= len(row):
                    continue
                video_id = row[video_idx]
                if not video_id:
                    continue

                extra: dict = {}
                for catalog_key, i in (("watch_time", watch_idx), ("avg_view_pct", avp_idx)):
                    if i is None or i >= len(row) or row[i] is None:
                        continue
                    try:
                        extra[catalog_key] = float(row[i])
                    except (TypeError, ValueError):
                        continue

                # ``shares`` has a dedicated ``PostMetrics`` field; the catalog
                # mapper (``_post_metrics_to_dict``) reads it from there, not
                # from ``extra``. Cast to int to match the field type.
                shares_value: int | None = None
                if shares_idx is not None and shares_idx < len(row) and row[shares_idx] is not None:
                    try:
                        shares_value = int(float(row[shares_idx]))
                    except (TypeError, ValueError):
                        shares_value = None

                if extra or shares_value is not None:
                    if shares_value is not None:
                        extra["reported_metrics"] = {"shares": shares_value}
                    result[video_id] = PostMetrics(shares=shares_value or 0, extra=extra)
        return result

    # ------------------------------------------------------------------
    # Read-back of the channel's own videos (DROIX)
    #
    # ``videos.list`` with every part worth having, and the per-video
    # Analytics reports. Owner-only parts (fileDetails, processingDetails,
    # suggestions, statistics.dislikeCount, contentDetails.hasCustomThumbnail)
    # come back because the grant is the channel's own; ``youtube.readonly``,
    # which BrightBean always requests, covers ``videos.list``.
    # ------------------------------------------------------------------

    def get_videos_readback(self, access_token: str, video_ids: list[str]) -> dict[str, dict]:
        """``{video_id: raw videos.list item}`` with :data:`VIDEO_READBACK_PARTS`.

        Up to 50 ids share one request and its 1 quota unit. Videos the API
        doesn't return (deleted, or not this channel's) are absent. A 403 on a
        batch is bisected so one video the grant can't read in full (owner-only
        parts) can't hide the others; alone, that video is read again with the
        public parts only.
        """
        ids = list(dict.fromkeys(str(v) for v in video_ids if v))
        out: dict[str, dict] = {}
        for offset in range(0, len(ids), _DATA_API_VIDEO_ID_CHUNK):
            out.update(self._videos_readback_chunk(access_token, ids[offset : offset + _DATA_API_VIDEO_ID_CHUNK]))
        return out

    def _videos_readback_chunk(self, access_token: str, ids: list[str], parts: str = "") -> dict[str, dict]:
        parts = parts or VIDEO_READBACK_PARTS
        self.last_call_quota_units += 1
        try:
            resp = self._request(
                "GET",
                f"{API_BASE}/videos",
                access_token=access_token,
                params={"part": parts, "id": ",".join(ids)},
            )
        except APIError as exc:
            if exc.status_code != 403 or isinstance(exc, QuotaExceededError):
                raise
            if len(ids) > 1:
                half = len(ids) // 2
                return {
                    **self._videos_readback_chunk(access_token, ids[:half], parts),
                    **self._videos_readback_chunk(access_token, ids[half:], parts),
                }
            if parts == VIDEO_PUBLIC_PARTS:
                raise
            return self._videos_readback_chunk(access_token, ids, VIDEO_PUBLIC_PARTS)
        return {item["id"]: item for item in (self._safe_json(resp) or {}).get("items") or [] if item.get("id")}

    def get_video_analytics(self, access_token: str, video_id: str, start, end) -> dict:
        """Everything the Analytics API reports for one video between two dates (Pacific).

        One ``reports.query`` per kind (about a dozen, on the Analytics quota,
        which is separate from the Data API's 10,000 units). A kind that fails
        is recorded under ``errors`` and the others are kept; a spent quota or
        a rejected token raises, because it applies to every kind.

        Every metric/dimension pair here is one the "Channel reports" page
        lists with a ``video`` filter; audience retention takes exactly one
        video id. Traffic-source detail (``maxResults`` <= 25, sorted) is asked
        only for source types that brought views.
        """
        base = {"ids": "channel==MINE", "startDate": start.isoformat(), "endDate": end.isoformat()}
        video_filter = f"video=={video_id}"
        out: dict = {"video_id": video_id, "start": start.isoformat(), "end": end.isoformat(), "errors": {}}

        def query(kind: str, *, filters: str = "", **params) -> list[dict] | None:
            try:
                body = self._request(
                    "GET",
                    f"{ANALYTICS_BASE}/reports",
                    access_token=access_token,
                    params={**base, "filters": filters or video_filter, **params},
                ).json()
            except (QuotaExceededError, TokenExpiredError):
                raise
            except APIError as exc:
                out["errors"][kind] = _analytics_error_text(exc)
                return None
            columns = [header.get("name") for header in body.get("columnHeaders") or []]
            return [dict(zip(columns, cells, strict=False)) for cells in body.get("rows") or []]

        rows = query("totals", metrics=",".join(VIDEO_TOTAL_METRICS))
        if rows is not None:
            out["totals"] = _numeric_row(rows[0] if rows else {}, VIDEO_TOTAL_METRICS)
        rows = query("engagement", metrics=",".join(VIDEO_CARD_METRICS))
        if rows is not None:
            out["engagement"] = _numeric_row(rows[0] if rows else {}, VIDEO_CARD_METRICS)

        rows = query("daily", dimensions="day", metrics=",".join(VIDEO_DAILY_METRICS), sort="day")
        if rows is not None:
            out["daily"] = [
                {"date": str(row.get("day")), **_numeric_row(row, VIDEO_DAILY_METRICS)}
                for row in rows
                if row.get("day")
            ]

        rows = query(
            "retention",
            dimensions="elapsedVideoTimeRatio",
            metrics="audienceWatchRatio,relativeRetentionPerformance,startedWatching,stoppedWatching",
            sort="elapsedVideoTimeRatio",
        )
        if rows is not None:
            out["retention"] = [
                {
                    "ratio": round(_as_float(row.get("elapsedVideoTimeRatio")), 4),
                    "watch_ratio": round(_as_float(row.get("audienceWatchRatio")), 4),
                    "relative": round(_as_float(row.get("relativeRetentionPerformance")), 4),
                    "started": _as_float(row.get("startedWatching")),
                    "stopped": _as_float(row.get("stoppedWatching")),
                }
                for row in rows
            ]

        rows = query(
            "traffic_sources",
            dimensions="insightTrafficSourceType",
            metrics="views,estimatedMinutesWatched",
            sort="-views",
        )
        if rows is not None:
            out["traffic_sources"] = _labelled_rows(rows, "insightTrafficSourceType", YOUTUBE_TRAFFIC_SOURCE_LABELS)
            details: dict[str, list[dict]] = {}
            with_views = {row["key"] for row in out["traffic_sources"] if row["views"] > 0}
            for source in TRAFFIC_DETAIL_SOURCES:
                if source not in with_views:
                    continue
                detail = query(
                    f"traffic_detail_{source}",
                    filters=f"{video_filter};insightTrafficSourceType=={source}",
                    dimensions="insightTrafficSourceDetail",
                    metrics="views,estimatedMinutesWatched",
                    sort="-views",
                    maxResults=25,
                )
                if detail is not None:
                    details[source] = _labelled_rows(detail, "insightTrafficSourceDetail", {})
            out["traffic_details"] = details

        rows = query(
            "playback_locations",
            dimensions="insightPlaybackLocationType",
            metrics="views,estimatedMinutesWatched",
            sort="-views",
        )
        if rows is not None:
            out["playback_locations"] = _labelled_rows(rows, "insightPlaybackLocationType", PLAYBACK_LOCATION_LABELS)

        rows = query("devices", dimensions="deviceType,operatingSystem", metrics="views,estimatedMinutesWatched")
        if rows is not None:
            out["devices"] = _labelled_rows(_summed(rows, "deviceType"), "deviceType", DEVICE_TYPE_LABELS)
            out["operating_systems"] = _labelled_rows(
                _summed(rows, "operatingSystem"), "operatingSystem", OPERATING_SYSTEM_LABELS
            )

        rows = query(
            "countries",
            dimensions="country",
            metrics="views,estimatedMinutesWatched,averageViewDuration",
            sort="-views",
            maxResults=50,
        )
        if rows is not None:
            out["countries"] = _labelled_rows(rows, "country", {})
            durations = {str(raw.get("country")): _as_float(raw.get("averageViewDuration")) for raw in rows}
            for row in out["countries"]:
                row["average_view_duration"] = durations.get(row["key"], 0.0)

        rows = query("demographics", dimensions="ageGroup,gender", metrics="viewerPercentage")
        if rows is not None:
            out["demographics"] = youtube_age_gender(rows)
        return out

    # ------------------------------------------------------------------
    # Reporting API (DROIX): bulk daily reports — impressions and CTR
    # ------------------------------------------------------------------
    #
    # https://developers.google.com/youtube/reporting/v1/reports
    # A *job* asks YouTube to generate one report type for the channel every
    # day; each *report* is one Pacific day's CSV, downloadable for 60 days.
    # Scope: ``yt-analytics.readonly`` (already requested with analytics on).
    # Its quota is the Reporting API's own, filed under "reporting".

    def _reporting_pages(self, access_token: str, url: str, key: str, params: dict | None = None) -> list[dict]:
        """Every item of a paged Reporting API list (``nextPageToken``)."""
        params = dict(params or {})
        items: list[dict] = []
        for _ in range(_REPORTING_MAX_PAGES):
            body = self._safe_json(self._request("GET", url, access_token=access_token, params=params or None))
            items.extend(item for item in body.get(key) or [] if isinstance(item, dict))
            token = body.get("nextPageToken")
            if not token:
                return items
            params["pageToken"] = token
        logger.warning("YouTube Reporting: %s stopped after %d pages", url, _REPORTING_MAX_PAGES)
        return items

    def list_report_types(self, access_token: str, *, include_system_managed: bool = False) -> list[dict]:
        """``reportTypes.list``: ``[{"id", "name", "deprecateTime"?, "systemManaged"?}]``."""
        params = {"includeSystemManaged": "true"} if include_system_managed else None
        return self._reporting_pages(access_token, f"{REPORTING_BASE}/reportTypes", "reportTypes", params)

    def list_reporting_jobs(self, access_token: str, *, include_system_managed: bool = False) -> list[dict]:
        """``jobs.list``: the channel's reporting jobs, ``[{"id", "reportTypeId", "name", "createTime", ...}]``."""
        params = {"includeSystemManaged": "true"} if include_system_managed else None
        return self._reporting_pages(access_token, f"{REPORTING_BASE}/jobs", "jobs", params)

    def create_reporting_job(self, access_token: str, report_type_id: str, name: str) -> dict:
        """``jobs.create``. YouTube answers 409 when the channel already has a job for the type."""
        response = self._request(
            "POST",
            f"{REPORTING_BASE}/jobs",
            access_token=access_token,
            json={"reportTypeId": report_type_id, "name": name[:100]},
        )
        return self._safe_json(response)

    def list_reports(
        self,
        access_token: str,
        job_id: str,
        *,
        created_after: datetime | None = None,
        start_time_at_or_after: datetime | None = None,
    ) -> list[dict]:
        """``jobs.reports.list``: ``[{"id", "jobId", "startTime", "endTime", "createTime", "downloadUrl"}]``.

        ``created_after`` is about when YouTube generated the report (so it
        also returns backfills for old days); ``start_time_at_or_after`` is
        about the data's day. 404 when the job no longer exists.
        """
        params = {}
        if created_after is not None:
            params["createdAfter"] = reporting_timestamp(created_after)
        if start_time_at_or_after is not None:
            params["startTimeAtOrAfter"] = reporting_timestamp(start_time_at_or_after)
        return self._reporting_pages(access_token, f"{REPORTING_BASE}/jobs/{job_id}/reports", "reports", params)

    @contextmanager
    def open_report(
        self, access_token: str, download_url: str, *, timeout: float = _REPORT_DOWNLOAD_TIMEOUT
    ) -> Iterator[Iterator[dict[str, str]]]:
        """Stream one report file (``media.download`` at its ``downloadUrl``) as CSV rows.

        Yields an iterator of ``{column: value}`` dicts read straight off the
        socket: gzip on the wire (``Accept-Encoding``) is undone by httpx, a
        gzip *file* is undone here, and nothing holds the whole file. Columns
        are found by the header row, as the docs ask (new ones may appear).
        The bearer token only goes to the Reporting API's own host.
        """
        parts = urlsplit(download_url or "")
        if parts.scheme != "https" or parts.hostname != _REPORTING_HOST:
            raise APIError(f"Refusing to download a report from {parts.hostname or 'nowhere'}", platform="YouTube")
        headers = {"Authorization": f"Bearer {access_token}", "Accept-Encoding": "gzip"}
        # A redirect is followed; httpx drops the Authorization header when it leaves the host.
        with (
            httpx.Client(timeout=timeout, follow_redirects=True) as client,
            client.stream("GET", download_url, headers=headers) as response,
        ):
            if response.status_code >= 400:
                response.read()
                raise self._error_for_response(response)
            yield report_csv_rows(response.iter_bytes())

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def revoke_token(self, access_token: str) -> bool:
        try:
            self._request(
                "POST",
                REVOKE_URL,
                data={"token": access_token},
                timeout=5,
            )
            return True
        except Exception:
            logger.warning("YouTube revocation deferred; retry via encrypted outbox")
            return False

    # ------------------------------------------------------------------
    # Channel insights (``apps.analytics.channel_sync``)
    #
    # Each method returns data in the ``apps.analytics.channel_insights``
    # contract shape (labels are finalized by the sync) and raises on a
    # failed request so the sync can store the error per kind. Analytics
    # reports spend the separate Analytics quota; the two Data API calls
    # (``channels.list``, ``videos.list``) cost 1 unit each.
    # ------------------------------------------------------------------

    def get_channel_profile_extras(self, access_token: str, channel_id: str | None = None) -> dict:
        """Description, banner, custom URL and lifetime counts (1 unit)."""
        body = self._request(
            "GET",
            f"{API_BASE}/channels",
            access_token=access_token,
            params={"part": "snippet,statistics,brandingSettings", "mine": "true"},
        ).json()
        items = body.get("items") or []
        channel = next((item for item in items if channel_id and item.get("id") == channel_id), None)
        if channel is None and items:
            channel = items[0]
        return youtube_profile_extras(channel or {})

    def _channel_insight_rows(self, access_token: str, channel_id: str | None, start, end, **params) -> list[dict]:
        """One Analytics ``reports.query``, each row as ``{column: value}``."""
        query = {
            "ids": f"channel=={channel_id}" if channel_id else "channel==MINE",
            "startDate": start.isoformat(),
            "endDate": end.isoformat(),
            **params,
        }
        body = self._request("GET", f"{ANALYTICS_BASE}/reports", access_token=access_token, params=query).json()
        columns = [header.get("name") for header in body.get("columnHeaders") or []]
        return [dict(zip(columns, cells, strict=False)) for cells in body.get("rows") or []]

    def get_channel_content_split(self, access_token: str, channel_id: str | None, start, end) -> dict:
        """Views and watch minutes per content type (Shorts, videos, live)."""
        rows = self._channel_insight_rows(
            access_token,
            channel_id,
            start,
            end,
            dimensions="creatorContentType",
            metrics="views,estimatedMinutesWatched",
        )
        out: list[dict] = []
        for row in rows:
            # The docs list SHORTS / VIDEO_ON_DEMAND, but the API answers in
            # camelCase ("shorts", "videoOnDemand", "liveStream"); normalise.
            raw = str(row.get("creatorContentType") or "UNSPECIFIED")
            key = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", raw).upper()
            out.append(
                {
                    "key": key,
                    "label": YOUTUBE_CONTENT_TYPE_LABELS.get(key, key.replace("_", " ").title()),
                    "views": _as_int(row.get("views")),
                    "watch_minutes": _as_int(row.get("estimatedMinutesWatched")),
                }
            )
        out.sort(key=lambda row: row["views"], reverse=True)
        return {"range_days": (end - start).days + 1, "metric": "views", "rows": out}

    def get_channel_traffic_sources(self, access_token: str, channel_id: str | None, start, end) -> dict:
        """Views per traffic source type, largest first."""
        rows = self._channel_insight_rows(
            access_token,
            channel_id,
            start,
            end,
            dimensions="insightTrafficSourceType",
            metrics="views",
            sort="-views",
        )
        out: list[dict] = []
        for row in rows:
            key = str(row.get("insightTrafficSourceType") or "")
            if not key:
                continue
            out.append(
                {
                    "key": key,
                    "label": YOUTUBE_TRAFFIC_SOURCE_LABELS.get(key, key.replace("_", " ").capitalize()),
                    "views": _as_int(row.get("views")),
                }
            )
        out.sort(key=lambda row: row["views"], reverse=True)
        return {"range_days": (end - start).days + 1, "rows": out}

    def get_channel_demographics(self, access_token: str, channel_id: str | None, start, end) -> dict:
        """Viewer age, gender and country, all as a percentage of views.

        Age and gender come from ``viewerPercentage`` (YouTube's own share of
        signed-in viewers); country views are turned into a share of the
        reported total so the whole kind keeps one ``unit``. One half failing
        keeps the other; both failing raises.
        """
        out: dict = {"source": "viewers", "unit": "percent"}
        first_error: APIError | None = None
        try:
            rows = self._channel_insight_rows(
                access_token, channel_id, start, end, dimensions="ageGroup,gender", metrics="viewerPercentage"
            )
            out.update(youtube_age_gender(rows))
        except APIError as exc:
            first_error = exc
        try:
            rows = self._channel_insight_rows(
                access_token,
                channel_id,
                start,
                end,
                dimensions="country",
                metrics="views",
                sort="-views",
                maxResults=250,
            )
            out["country"] = youtube_country_share(rows)
        except APIError:
            if first_error is not None:
                raise
        return out

    def get_channel_top_content(self, access_token: str, channel_id: str | None, start, end, *, limit=10) -> dict:
        """The most viewed videos of the window, with titles (1 Data API unit)."""
        rows = self._channel_insight_rows(
            access_token,
            channel_id,
            start,
            end,
            dimensions="video",
            metrics="views,likes,comments",
            sort="-views",
            maxResults=limit,
        )
        ids = [str(row.get("video")) for row in rows if row.get("video")]
        snippets = self.get_video_snippets(access_token, ids) if ids else {}
        out: list[dict] = []
        for row in rows:
            video_id = str(row.get("video") or "")
            if not video_id:
                continue
            meta = snippets.get(video_id) or {}
            out.append(
                {
                    "id": video_id,
                    "title": meta.get("title") or "",
                    "thumbnail_url": meta.get("thumbnail_url") or "",
                    "url": f"https://www.youtube.com/watch?v={video_id}",
                    "views": _as_int(row.get("views")),
                    "likes": _as_int(row.get("likes")),
                    "comments": _as_int(row.get("comments")),
                }
            )
        return {"range_days": (end - start).days + 1, "rows": out}


YOUTUBE_CONTENT_TYPE_LABELS = {
    "SHORTS": "Shorts",
    "VIDEO_ON_DEMAND": "Long videos",
    "LIVE_STREAM": "Live",
    "STORY": "Stories",
    "UNSPECIFIED": "Other",
}

# https://developers.google.com/youtube/analytics/dimensions#Traffic_Source_Dimensions
YOUTUBE_TRAFFIC_SOURCE_LABELS = {
    "ADVERTISING": "YouTube advertising",
    "ANNOTATION": "Annotations",
    "CAMPAIGN_CARD": "Campaign cards",
    "END_SCREEN": "End screens",
    "EXT_URL": "External",
    "HASHTAGS": "Hashtag pages",
    "IMMERSIVE_LIVE": "Immersive live",
    "LIVE_REDIRECT": "Live redirects",
    "NO_LINK_EMBEDDED": "Embedded players",
    "NO_LINK_OTHER": "Direct or unknown",
    "NOTIFICATION": "Notifications",
    "PLAYLIST": "Playlists",
    "PRODUCT_PAGE": "Product pages",
    "PROMOTED": "Promoted",
    "RELATED_VIDEO": "Suggested videos",
    "SHORTS": "Shorts feed",
    "SHORTS_CONTENT_LINKS": "Shorts related links",
    "SOUND_PAGE": "Sound pages",
    "SUBSCRIBER": "Browse features",
    "VIDEO_REMIXES": "Remixes",
    "YT_CHANNEL": "Channel pages",
    "YT_OTHER_PAGE": "Other YouTube features",
    "YT_PLAYLIST_PAGE": "Playlist pages",
    "YT_SEARCH": "YouTube search",
}

YOUTUBE_GENDER_LABELS = {"female": "Female", "male": "Male", "user_specified": "Other"}

# ---------------------------------------------------------------------------
# Read-back (DROIX): videos.list parts and the per-video Analytics reports
# ---------------------------------------------------------------------------

# Every videos.list part with something to show about one of our own videos.
# Not asked for: ``id`` (always returned), ``liveStreamingDetails`` (no live
# streams here) and ``brandPartner``.
VIDEO_READBACK_PARTS = (
    "snippet,status,contentDetails,statistics,processingDetails,fileDetails,suggestions,"
    "localizations,topicDetails,recordingDetails,player,paidProductPlacementDetails"
)
# The parts anyone may read, for the rare video the grant can't read in full.
VIDEO_PUBLIC_PARTS = "snippet,status,contentDetails,statistics,localizations,topicDetails,recordingDetails,player"

# "Basic user activity" with a video filter: the lifetime numbers.
VIDEO_TOTAL_METRICS = (
    "views",
    "estimatedMinutesWatched",
    "averageViewDuration",
    "averageViewPercentage",
    "likes",
    "dislikes",
    "comments",
    "shares",
    "subscribersGained",
    "subscribersLost",
    "videosAddedToPlaylists",
    "videosRemovedFromPlaylists",
)
# Same report, asked separately so a refusal of the newer metrics can't cost
# the totals above. YouTube's API has no end screen metrics.
VIDEO_CARD_METRICS = (
    "engagedViews",
    "cardImpressions",
    "cardClicks",
    "cardClickRate",
    "cardTeaserImpressions",
    "cardTeaserClicks",
    "cardTeaserClickRate",
)
VIDEO_DAILY_METRICS = ("views", "estimatedMinutesWatched", "likes", "subscribersGained", "subscribersLost")
# Traffic sources broken down further ("Traffic source detail", <= 25 rows):
# search terms, suggesting videos, external sites.
TRAFFIC_DETAIL_SOURCES = ("YT_SEARCH", "RELATED_VIDEO", "EXT_URL")

PLAYBACK_LOCATION_LABELS = {
    "BROWSE": "Browse features",
    "CHANNEL": "Channel page",
    "EMBEDDED": "Embedded on other sites",
    "EXTERNAL_APP": "External apps",
    "IMMERSIVE_LIVE_FEED": "Live feed",
    "MOBILE": "Mobile site",
    "SEARCH": "Search results",
    "SHORTS_FEED": "Shorts feed",
    "WATCH": "Watch page",
    "YT_OTHER": "Other YouTube pages",
}
DEVICE_TYPE_LABELS = {
    "DESKTOP": "Computer",
    "GAME_CONSOLE": "Game console",
    "MOBILE": "Phone",
    "TABLET": "Tablet",
    "TV": "TV",
    "AUTOMOTIVE": "Car",
    "WEARABLE": "Wearable",
    "UNKNOWN_PLATFORM": "Unknown",
}
OPERATING_SYSTEM_LABELS = {
    "ANDROID": "Android",
    "IOS": "iOS",
    "MACINTOSH": "macOS",
    "WINDOWS": "Windows",
    "LINUX": "Linux",
    "CHROMECAST": "Chromecast",
    "SMART_TV": "Smart TV",
    "PLAYSTATION": "PlayStation",
    "XBOX": "Xbox",
    "WEBOS": "webOS",
    "TIZEN": "Tizen",
    "OTHER": "Other",
}

# ---------------------------------------------------------------------------
# Reporting API (DROIX): bulk reach reports
# ---------------------------------------------------------------------------

# https://developers.google.com/youtube/reporting/v1/reports/channel_reports#reach-reports
# Basic: date, channel_id, video_id → video_thumbnail_impressions,
# video_thumbnail_impressions_ctr. Combined adds traffic_source_type,
# traffic_source_detail, operating_system and device_type.
REACH_BASIC_REPORT = "channel_reach_basic_a1"
REACH_COMBINED_REPORT = "channel_reach_combined_a1"
REACH_REPORT_TYPES = (REACH_BASIC_REPORT, REACH_COMBINED_REPORT)
REACH_IMPRESSIONS_COLUMN = "video_thumbnail_impressions"
REACH_CTR_COLUMN = "video_thumbnail_impressions_ctr"

# Every report covers 12:00 AM to 11:59 PM Pacific *Standard* Time (UTC-8),
# all year round, per the Reporting API docs.
REPORTING_DAY_TZ = timezone(timedelta(hours=-8), "PST")

# https://developers.google.com/youtube/reporting/v1/reports/dimensions
REPORTING_TRAFFIC_SOURCE_LABELS = {
    "0": "Direct or unknown",
    "1": "YouTube advertising",
    "3": "Browse features",
    "4": "Channel pages",
    "5": "YouTube search",
    "7": "Suggested videos",
    "8": "Other YouTube features",
    "9": "External",
    "11": "Cards and annotations",
    "14": "Playlists",
    "17": "Notifications",
    "18": "Playlist pages",
    "19": "Claimed content",
    "20": "End screens",
    "23": "Stories",
    "24": "Shorts feed",
    "25": "Product pages",
    "26": "Hashtag pages",
    "27": "Sound pages",
    "28": "Live redirects",
    "29": "Podcasts",
    "30": "Remixes",
    "31": "Vertical live feed",
    "32": "Related video",
}
REPORTING_DEVICE_LABELS = {
    "100": "Unknown",
    "101": "Computer",
    "102": "TV",
    "103": "Game console",
    "104": "Phone",
    "105": "Tablet",
}

_FRACTION_RE = re.compile(r"\.(\d+)")


def reporting_timestamp(value: datetime) -> str:
    """RFC 3339 UTC with microseconds, as the Reporting API writes and reads them."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_reporting_timestamp(value) -> datetime | None:
    """``2015-10-02T15:01:23.045678Z`` (or nanoseconds) → aware UTC datetime; None when unparseable."""
    text = str(value or "").strip()
    if not text:
        return None
    text = _FRACTION_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def reporting_day(moment: datetime) -> date:
    """The report day (UTC-8, as the Reporting API defines it) that ``moment`` falls in."""
    return moment.astimezone(REPORTING_DAY_TZ).date()


def parse_report_date(value) -> date | None:
    """A CSV ``date`` cell: ``20261130`` (the Reporting API's format) or ``2026-11-30``."""
    text = str(value or "").strip()
    try:
        if len(text) == 8 and text.isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:]))
        return date.fromisoformat(text)
    except ValueError:
        return None


class _ChunkReader(io.RawIOBase):
    """A read-only file over an iterator of byte chunks (an HTTP body)."""

    def __init__(self, chunks: Iterable[bytes]):
        self._chunks = iter(chunks)
        self._pending = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        while not self._pending:
            try:
                self._pending = next(self._chunks)
            except StopIteration:
                return 0
        size = min(len(buffer), len(self._pending))
        buffer[:size] = self._pending[:size]
        self._pending = self._pending[size:]
        return size


def report_csv_rows(chunks: Iterable[bytes]) -> Iterator[dict[str, str]]:
    """CSV rows (by header name) from a report body, gzip-compressed or not, read incrementally.

    Memory stays at a read buffer or two (gzip reads 128 KB of compressed data
    at a time) whatever the file's size.
    """
    source = iter(chunks)
    head = b""
    for chunk in source:
        head += chunk
        if len(head) >= 2:
            break
    stream: IO[bytes] = io.BufferedReader(_ChunkReader(itertools.chain([head], source)))
    if head[:2] == b"\x1f\x8b":
        stream = gzip.GzipFile(fileobj=stream, mode="rb")
    text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    yield from csv.DictReader(text)


# Human text for the codes in the status / processingDetails / suggestions
# parts (videos resource reference).
UPLOAD_FAILURE_REASONS = {
    "codec": "the file uses a codec YouTube doesn't support",
    "conversion": "YouTube couldn't convert the video",
    "emptyFile": "the file is empty",
    "invalidFile": "the file isn't a valid video",
    "tooSmall": "the file is too small",
    "uploadAborted": "the upload was cancelled",
}
REJECTION_REASONS = {
    "claim": "a copyright claim",
    "copyright": "copyright",
    "duplicate": "it duplicates another upload",
    "inappropriate": "inappropriate content",
    "legal": "a legal reason",
    "length": "its length",
    "termsOfUse": "a Terms of Service violation",
    "trademark": "trademark",
    "uploaderAccountClosed": "the channel was closed",
    "uploaderAccountSuspended": "the channel was suspended",
}
PROCESSING_FAILURE_REASONS = {
    "other": "processing failed",
    "streamingFailed": "streaming failed",
    "transcodeFailed": "transcoding failed",
    "uploadFailed": "the upload failed",
}
SUGGESTION_LABELS = {
    # processingErrors
    "archiveFile": "The file is an archive, not a video.",
    "audioFile": "The file is audio only.",
    "docFile": "The file is a document.",
    "imageFile": "The file is an image.",
    "notAVideoFile": "The file isn't a video.",
    "projectFile": "The file is a video project, not a rendered video.",
    # processingWarnings
    "hasEditlist": "The file has an edit list; YouTube may ignore it.",
    "inconsistentResolution": "The resolution changes during the video.",
    "problematicAudioCodec": "The audio codec may cause problems.",
    "problematicVideoCodec": "The video codec may cause problems.",
    "unknownAudioCodec": "YouTube doesn't recognise the audio codec.",
    "unknownContainer": "YouTube doesn't recognise the container.",
    "unknownVideoCodec": "YouTube doesn't recognise the video codec.",
    # processingHints
    "nonStreamableMov": "The MOV file isn't streamable (moov atom at the end).",
    "sendBestQualityVideo": "A higher quality original is available; upload it for the best result.",
    # editorSuggestions
    "audioQuietAudioSwap": "The audio is very quiet.",
    "videoAutoLevels": "Auto levels would improve the picture.",
    "videoCrop": "Cropping would remove black bars.",
    "videoStabilize": "Stabilisation would help.",
}

_ISO_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$")


def iso_duration_seconds(value) -> int | None:
    """``PT1H2M3S`` -> 3723; None when unparseable."""
    match = _ISO_DURATION_RE.match(str(value or ""))
    if not match or not any(match.groups()):
        return None
    days, hours, minutes, seconds = match.groups()
    return int(int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds or 0))


def _optional_int(value) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _optional_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    return None


def _best_thumbnail(thumbnails: dict) -> str:
    for size in ("maxres", "standard", "high", "medium", "default"):
        url = (thumbnails.get(size) or {}).get("url")
        if url:
            return url
    return ""


def youtube_embed_html(video_id: str, api_embed_html: str = "") -> str:
    """The ``<iframe>`` to paste into a blog post.

    YouTube's own ``player.embedHtml`` when we have it (its ``src`` is
    protocol-relative, so it is made ``https:``), else the standard embed.
    """
    if api_embed_html:
        return api_embed_html.replace('src="//', 'src="https://')
    if not video_id:
        return ""
    return (
        f'<iframe width="560" height="315" src="https://www.youtube.com/embed/{video_id}" '
        'title="YouTube video player" frameborder="0" allow="accelerometer; autoplay; clipboard-write; '
        'encrypted-media; gyroscope; picture-in-picture; web-share" '
        'referrerpolicy="strict-origin-when-cross-origin" allowfullscreen></iframe>'
    )


def youtube_video_readback(item: dict) -> dict:
    """A ``videos.list`` item as BrightBean stores and shows it.

    Every part is optional: a part YouTube left out (owner-only data not yet
    available, an unprocessed upload) simply has no key, never zeros.
    """
    snippet = item.get("snippet") or {}
    status = item.get("status") or {}
    content = item.get("contentDetails") or {}
    stats = item.get("statistics") or {}
    processing = item.get("processingDetails") or {}
    files = item.get("fileDetails") or {}
    suggestions = item.get("suggestions") or {}
    topics = item.get("topicDetails") or {}
    player = item.get("player") or {}
    paid = item.get("paidProductPlacementDetails") or {}
    out: dict = {"video_id": item.get("id") or "", "parts": sorted(key for key in item if key not in ("kind", "etag"))}

    if snippet:
        thumbnails = snippet.get("thumbnails") or {}
        out["snippet"] = {
            "title": html.unescape(snippet.get("title") or ""),
            "description": snippet.get("description") or "",
            "tags": list(snippet.get("tags") or []),
            "category_id": snippet.get("categoryId") or "",
            "default_language": snippet.get("defaultLanguage") or "",
            "default_audio_language": snippet.get("defaultAudioLanguage") or "",
            "published_at": snippet.get("publishedAt") or "",
            "channel_id": snippet.get("channelId") or "",
            "live_broadcast_content": snippet.get("liveBroadcastContent") or "",
            "thumbnail_url": _best_thumbnail(thumbnails),
            "thumbnails": {
                size: {"url": t.get("url", ""), "width": t.get("width"), "height": t.get("height")}
                for size, t in thumbnails.items()
                if isinstance(t, dict)
            },
        }
    if status:
        out["status"] = {
            "upload_status": status.get("uploadStatus") or "",
            "failure_reason": status.get("failureReason") or "",
            "rejection_reason": status.get("rejectionReason") or "",
            "privacy_status": status.get("privacyStatus") or "",
            "publish_at": status.get("publishAt") or "",
            "license": status.get("license") or "",
            "embeddable": status.get("embeddable"),
            "public_stats_viewable": status.get("publicStatsViewable"),
            "made_for_kids": status.get("madeForKids"),
            "self_declared_made_for_kids": status.get("selfDeclaredMadeForKids"),
            "contains_synthetic_media": status.get("containsSyntheticMedia"),
        }
    if content:
        rating = dict(content.get("contentRating") or {})
        restriction = content.get("regionRestriction") or {}
        out["content"] = {
            "duration": content.get("duration") or "",
            "duration_seconds": iso_duration_seconds(content.get("duration")),
            "dimension": content.get("dimension") or "",
            "definition": content.get("definition") or "",
            "caption": _optional_bool(content.get("caption")),
            "licensed_content": content.get("licensedContent"),
            "projection": content.get("projection") or "",
            "has_custom_thumbnail": content.get("hasCustomThumbnail"),
            "region_restriction": {
                key: list(restriction[key]) for key in ("allowed", "blocked") if isinstance(restriction.get(key), list)
            },
            "content_rating": rating,
            "age_restricted": rating.get("ytRating") == "ytAgeRestricted",
        }
    if stats:
        out["statistics"] = {
            key: _optional_int(stats[api_key])
            for api_key, key in (
                ("viewCount", "views"),
                ("likeCount", "likes"),
                ("dislikeCount", "dislikes"),
                ("favoriteCount", "favorites"),
                ("commentCount", "comments"),
            )
            if api_key in stats
        }
    if processing:
        progress = processing.get("processingProgress") or {}
        total = _optional_int(progress.get("partsTotal"))
        done = _optional_int(progress.get("partsProcessed"))
        out["processing"] = {
            "status": processing.get("processingStatus") or "",
            "parts_total": total,
            "parts_processed": done,
            "percent": max(0, min(100, int(done * 100 / total))) if total and done is not None else None,
            "time_left_ms": _optional_int(progress.get("timeLeftMs")),
            "failure_reason": processing.get("processingFailureReason") or "",
            "file_details_availability": processing.get("fileDetailsAvailability") or "",
            "processing_issues_availability": processing.get("processingIssuesAvailability") or "",
            "tag_suggestions_availability": processing.get("tagSuggestionsAvailability") or "",
            "editor_suggestions_availability": processing.get("editorSuggestionsAvailability") or "",
            "thumbnails_availability": processing.get("thumbnailsAvailability") or "",
        }
    if files:
        out["file"] = {
            "file_name": files.get("fileName") or "",
            "file_size": _optional_int(files.get("fileSize")),
            "file_type": files.get("fileType") or "",
            "container": files.get("container") or "",
            "duration_ms": _optional_int(files.get("durationMs")),
            "bitrate_bps": _optional_int(files.get("bitrateBps")),
            "creation_time": files.get("creationTime") or "",
            "video_streams": [
                {
                    "width": _optional_int(s.get("widthPixels")),
                    "height": _optional_int(s.get("heightPixels")),
                    "fps": s.get("frameRateFps"),
                    "aspect_ratio": s.get("aspectRatio"),
                    "codec": s.get("codec") or "",
                    "bitrate_bps": _optional_int(s.get("bitrateBps")),
                    "rotation": s.get("rotation") or "",
                    "vendor": s.get("vendor") or "",
                }
                for s in files.get("videoStreams") or []
            ],
            "audio_streams": [
                {
                    "channels": _optional_int(s.get("channelCount")),
                    "codec": s.get("codec") or "",
                    "bitrate_bps": _optional_int(s.get("bitrateBps")),
                    "vendor": s.get("vendor") or "",
                }
                for s in files.get("audioStreams") or []
            ],
        }
    if suggestions:
        out["suggestions"] = {
            key: list(suggestions.get(api_key) or [])
            for api_key, key in (
                ("processingErrors", "processing_errors"),
                ("processingWarnings", "processing_warnings"),
                ("processingHints", "processing_hints"),
                ("editorSuggestions", "editor_suggestions"),
            )
        }
        out["suggestions"]["tag_suggestions"] = [
            {"tag": t.get("tag") or "", "category_restricts": list(t.get("categoryRestricts") or [])}
            for t in suggestions.get("tagSuggestions") or []
            if t.get("tag")
        ]
    if "localizations" in item:
        out["localizations"] = {
            lang: {"title": (loc or {}).get("title") or "", "description": (loc or {}).get("description") or ""}
            for lang, loc in (item.get("localizations") or {}).items()
        }
    if topics:
        out["topic_categories"] = list(topics.get("topicCategories") or [])
    if "recordingDetails" in item:
        out["recording_date"] = (item.get("recordingDetails") or {}).get("recordingDate") or ""
    if player:
        out["player"] = {
            "embed_html": player.get("embedHtml") or "",
            "embed_width": _optional_int(player.get("embedWidth")),
            "embed_height": _optional_int(player.get("embedHeight")),
        }
    if paid:
        out["has_paid_product_placement"] = paid.get("hasPaidProductPlacement")
    return out


def youtube_caption_readback(items: list[dict]) -> list[dict]:
    """``captions.list`` items (ASR tracks included) as stored, auto tracks last."""
    out = []
    for item in items or []:
        snippet = item.get("snippet") or {}
        out.append(
            {
                "id": item.get("id") or "",
                "language": snippet.get("language") or "",
                "name": snippet.get("name") or "",
                "track_kind": snippet.get("trackKind") or "standard",
                "automatic": str(snippet.get("trackKind") or "").lower() == "asr",
                "audio_track_type": snippet.get("audioTrackType") or "",
                "is_cc": bool(snippet.get("isCC")),
                "is_draft": bool(snippet.get("isDraft")),
                "is_auto_synced": bool(snippet.get("isAutoSynced")),
                "is_large": bool(snippet.get("isLarge")),
                "is_easy_reader": bool(snippet.get("isEasyReader")),
                "status": snippet.get("status") or "",
                "failure_reason": snippet.get("failureReason") or "",
                "last_updated": snippet.get("lastUpdated") or "",
            }
        )
    out.sort(key=lambda t: (t["automatic"], t["language"], t["name"]))
    return out


def _analytics_error_text(exc: Exception) -> str:
    """The first Google error message of a failed report, short."""
    body = getattr(exc, "raw_response", None) or {}
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else ""
    return (message or str(exc) or type(exc).__name__)[:300]


def _numeric_row(row: dict, metrics) -> dict:
    """``{metric: float}`` for the metrics the row actually carries."""
    out = {}
    for metric in metrics:
        value = row.get(metric)
        if value is None:
            continue
        try:
            out[metric] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def _summed(rows: list[dict], dimension: str) -> list[dict]:
    """Collapse rows to one per ``dimension`` value, summing views and minutes."""
    totals: dict[str, dict] = {}
    for row in rows:
        key = str(row.get(dimension) or "")
        if not key:
            continue
        entry = totals.setdefault(key, {dimension: key, "views": 0.0, "estimatedMinutesWatched": 0.0})
        entry["views"] += _as_float(row.get("views"))
        entry["estimatedMinutesWatched"] += _as_float(row.get("estimatedMinutesWatched"))
    return list(totals.values())


def _labelled_rows(rows: list[dict], dimension: str, labels: dict) -> list[dict]:
    """``[{key, label, views, watch_minutes, share}]``, most viewed first."""
    out = []
    for row in rows:
        key = str(row.get(dimension) or "")
        if not key:
            continue
        out.append(
            {
                "key": key,
                "label": labels.get(key) or (key.replace("_", " ").capitalize() if labels else key),
                "views": _as_int(row.get("views")),
                "watch_minutes": _as_int(row.get("estimatedMinutesWatched")),
            }
        )
    out.sort(key=lambda r: r["views"], reverse=True)
    total = sum(r["views"] for r in out)
    for r in out:
        r["share"] = round(r["views"] * 100 / total, 1) if total else 0.0
    return out


def _as_int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _as_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def youtube_profile_extras(channel: dict) -> dict:
    """Map a ``channels.list`` item to ``profile_extras`` (+ ``follower_count``)."""
    out: dict = {}
    snippet = channel.get("snippet") or {}
    stats = channel.get("statistics") or {}
    custom_url = snippet.get("customUrl") or ""
    if custom_url:
        out["profile_url"] = f"https://www.youtube.com/{custom_url}"
    elif channel.get("id"):
        out["profile_url"] = f"https://www.youtube.com/channel/{channel['id']}"
    if snippet.get("description"):
        out["bio"] = snippet["description"]
    banner = ((channel.get("brandingSettings") or {}).get("image") or {}).get("bannerExternalUrl")
    if banner:
        out["banner_url"] = banner
    for src, key in (("viewCount", "view_count"), ("videoCount", "video_count")):
        if src in stats:
            out[key] = _as_int(stats[src])
    if "subscriberCount" in stats and not stats.get("hiddenSubscriberCount"):
        out["follower_count"] = _as_int(stats["subscriberCount"])
    return out


def youtube_age_gender(rows: list[dict]) -> dict:
    """Collapse ``ageGroup x gender`` viewer percentages into two lists.

    Each row's ``viewerPercentage`` is a share of all viewers, so an age
    group's share is the sum over genders and a gender's the sum over ages.
    """
    ages: dict[str, float] = {}
    genders: dict[str, float] = {}
    for row in rows:
        pct = _as_float(row.get("viewerPercentage"))
        age = str(row.get("ageGroup") or "")
        gender = str(row.get("gender") or "")
        if age:
            ages[age] = ages.get(age, 0.0) + pct
        if gender:
            genders[gender] = genders.get(gender, 0.0) + pct
    out: dict = {}
    if ages:
        out["age"] = sorted(
            ({"key": key, "label": _youtube_age_label(key), "value": round(value, 1)} for key, value in ages.items()),
            key=lambda row: row["value"],
            reverse=True,
        )
    if genders:
        out["gender"] = sorted(
            (
                {"key": key, "label": YOUTUBE_GENDER_LABELS.get(key, key.title()), "value": round(value, 1)}
                for key, value in genders.items()
            ),
            key=lambda row: row["value"],
            reverse=True,
        )
    return out


def _youtube_age_label(key: str) -> str:
    """``age18-24`` -> ``18-24``; ``age65-`` -> ``65+``."""
    label = key.removeprefix("age")
    return f"{label[:-1]}+" if label.endswith("-") else label


def youtube_country_share(rows: list[dict], *, top: int = 25) -> list[dict]:
    """Country views as a percentage of all reported views, top ``top``."""
    views = {str(row.get("country")): _as_int(row.get("views")) for row in rows if row.get("country")}
    total = sum(views.values())
    if not total:
        return []
    out: list[dict] = [
        {"key": key, "label": key, "value": round(value * 100 / total, 1)} for key, value in views.items()
    ]
    out.sort(key=lambda row: row["value"], reverse=True)
    return out[:top]
