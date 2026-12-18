"""``/api/v1/posts/*`` — create, read, update, schedule, cancel.

Every write path:

1. Enforces HTTP-level rate limits (per-key, per-workspace, global).
2. Replays the response if an idempotency key matches an earlier request.
3. Checks workspace permission via the shared ``@require_permission`` helper.
4. Validates the target ``SocialAccount`` is in the key's allowlist.
5. Checks per-platform 24h quota.
6. Calls the composer service layer (single source of truth for state).
7. Writes an audit log row.
8. Persists the response under the idempotency key if one was passed.

This ordering means an expensive operation (the create) can't run until
both the cheap rate-limit check and the issuer-permission check pass —
defence against spending DB cycles for unauthorized callers.
"""

from __future__ import annotations

import uuid

from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Router
from ninja.errors import HttpError

from apps.api.limits import check_platform_quota, enforce_http_rate_limits
from apps.api.middleware import (
    claim_idempotency_slot,
    finalize_idempotent_response,
    fingerprint_request,
    log_audit_entry,
    release_idempotent_claim,
)
from apps.api.schemas import (
    CreatePostRequest,
    PostResponse,
    ScheduleRequest,
    UpdatePostRequest,
    YouTubeDeleteRequest,
    YouTubeSyncRequest,
    YouTubeSyncResponse,
    YouTubeSyncResult,
)
from apps.composer.google_business import GoogleBusinessSettingsError, updated_google_business_extra
from apps.composer.models import Post
from apps.composer.post_settings import INSTAGRAM_PLATFORMS, PostSettingsError, updated_post_settings
from apps.composer.services import (
    create_post,
    media_change_blocker,
    sync_post_scheduled_at,
    transition_platform_post,
    usable_media_types,
)
from apps.composer.youtube_settings import YouTubeSettingsError, title_description_errors, updated_settings
from apps.social_accounts.models import SocialAccount

router = Router(tags=["posts"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_perm(request: HttpRequest, key: str) -> None:
    """Re-check a workspace permission inside a Ninja route body.

    We can't decorate Ninja routes with ``@require_permission`` because it
    expects a Django view signature; instead we inline the same check
    against the virtual membership shim.
    """
    membership = getattr(request, "workspace_membership", None)
    if membership is None or not membership.effective_permissions.get(key, False):
        raise HttpError(403, f"Permission denied: {key}")


def _resolve_account(request: HttpRequest, social_account_id: uuid.UUID) -> SocialAccount:
    """Resolve the target account and verify it is in the key's allowlist.

    Defence against confused-deputy attacks: even though the bearer is
    valid, the caller may only act on accounts the issuer explicitly
    listed at issuance time.
    """
    api_key = request.api_key  # type: ignore[attr-defined]  # set by ApiKeyAuth
    allowlist_ids = {sa.id for sa in api_key.social_accounts.all()}
    if social_account_id not in allowlist_ids:
        raise HttpError(403, "SocialAccount is not in this key's allowlist.")
    return SocialAccount.objects.get(id=social_account_id)


def _can_view_internal_notes(request: HttpRequest) -> bool:
    """Whether this caller may see a post's team-only ``internal_notes``.

    The composer hides ``internal_notes`` from the ``client`` / ``viewer``
    workspace roles ([views.py](apps/composer/views.py): ``can_view_internal_notes``).
    Those are exactly the builtin roles without ``create_posts`` (see
    ``BUILTIN_ROLE_PERMISSIONS``), so gating visibility on ``create_posts``
    reproduces that rule uniformly for both API keys and OAuth members. Reads
    (`GET /posts/{id}`) aren't otherwise permission-gated, so without this the
    shared serializer would leak notes to any read-capable client/viewer.
    """
    membership = getattr(request, "workspace_membership", None)
    return bool(membership and membership.effective_permissions.get("create_posts", False))


def _post_to_response(request: HttpRequest, post: Post) -> PostResponse:
    return PostResponse.from_post(post, include_internal_notes=_can_view_internal_notes(request))


def _get_workspace_post(request: HttpRequest, post_id: uuid.UUID) -> Post:
    """Fetch a Post that belongs to the key's workspace **and** whose every
    ``PlatformPost`` child targets a ``SocialAccount`` in the key's
    allowlist.

    The workspace filter alone is not enough — a key scoped to LinkedIn-A
    could otherwise read or mutate a Post whose only child is for
    Twitter-B in the same workspace if it happened to know the Post UUID.
    The "all children in allowlist" rule (rather than "any child") means
    schedule/cancel/update can freely iterate ``post.platform_posts``
    without us having to scope each operation sub-Post — there is no
    foreign child for them to touch.

    We intentionally don't distinguish "doesn't exist" from "exists in
    another workspace" from "exists but partially out of scope" — all
    three return 404 so the API doesn't leak the existence of foreign
    IDs to a partial-scope bearer.
    """
    from django.http import Http404

    post = get_object_or_404(
        Post.objects.prefetch_related("platform_posts__social_account"),
        id=post_id,
        workspace_id=request.api_key.workspace_id,  # type: ignore[attr-defined]
    )
    allowed_ids = {sa.id for sa in request.api_key.social_accounts.all()}  # type: ignore[attr-defined]
    pp_account_ids = {pp.social_account_id for pp in post.platform_posts.all()}
    # No platform_posts → nothing this key could legitimately act on.
    # Foreign child → leaking even via a read would be a confused-deputy.
    if not pp_account_ids or not pp_account_ids.issubset(allowed_ids):
        raise Http404()
    return post


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post("/", response={201: PostResponse, 200: PostResponse}, summary="Create a draft or scheduled post")
def create(request, payload: CreatePostRequest):
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    # Scheduling implies "ready to publish without further human review",
    # which is exactly what ``publish_directly`` gates in the composer
    # ([views.py:797](apps/composer/views.py)). The REST API must mirror
    # that contract — a key issued with only ``create_posts`` can park
    # drafts but cannot send them into the publisher's poll loop.
    if payload.action == "schedule":
        _require_perm(request, "publish_directly")

    # ---- Cheap validation runs BEFORE we touch the idempotency table.
    # The motivation: an early failure here (403, 422) would otherwise
    # leave a placeholder claim row that release-on-error has to clean
    # up — and forgetting one release path locks the agent out for 24h.
    # Doing all "can this request possibly succeed?" checks pre-claim
    # keeps the claim/release pair tight and confined to the post-claim
    # path (platform quota + create_post).
    social_account = _resolve_account(request, payload.social_account_id)
    if payload.action == "schedule" and payload.scheduled_at is None:
        raise HttpError(422, "scheduled_at is required when action='schedule'.")

    # Build the platform_overrides dict and validate that each override's
    # social_account_id matches one of the post's target accounts. In the
    # current single-account API that's only ``payload.social_account_id``;
    # anything else would silently no-op at publish time, so we reject up
    # front. The plan's [Gap 2] section calls this out explicitly.
    platform_overrides: dict = {}
    for ov in payload.platform_overrides:
        if ov.social_account_id != payload.social_account_id:
            raise HttpError(
                422,
                (
                    f"platform_overrides[*].social_account_id must match the post's "
                    f"social_account_id ({payload.social_account_id}); got {ov.social_account_id}."
                ),
            )
        platform_overrides[ov.social_account_id] = {
            "title": ov.title,
            "caption": ov.caption,
            "first_comment": ov.first_comment,
        }

    # YouTube settings: validated before the claim like the checks above, and
    # stored with the row in create_post's transaction.
    platform_extra = None
    if payload.youtube is not None:
        try:
            platform_extra = updated_settings(
                social_account,
                {},
                payload.youtube.as_settings_data(),
                workspace=request.api_key.workspace,
            )
        except YouTubeSettingsError as exc:
            raise HttpError(422, str(exc)) from exc

    # post_type / cover_frame_ms (DROIX): validated against the account, then
    # merged into the same platform_extra as the YouTube settings.
    post_settings = payload.post_settings_data()
    if post_settings:
        try:
            platform_extra = updated_post_settings(social_account, platform_extra, post_settings)
        except PostSettingsError as exc:
            raise HttpError(422, str(exc)) from exc

    # Google Business post type and button (DROIX): the composer panel's rules.
    if payload.google_business is not None:
        try:
            platform_extra = updated_google_business_extra(
                social_account, platform_extra, payload.google_business.as_settings_data()
            )
        except GoogleBusinessSettingsError as exc:
            raise HttpError(422, str(exc)) from exc

    # ---- Atomic claim-first idempotency. Three early-out branches
    # before we do *any* mutating work, so concurrent identical retries
    # can never both reach create_post:
    #   replay     — prior request already finished, return its response
    #   in_flight  — a concurrent peer holds the slot, return 409
    #   passthrough/claimed — caller proceeds; only the "claimed" path
    #                         must finalize or release before returning.
    fingerprint = fingerprint_request(request.method or "POST", request.path, payload.dict(by_alias=True))
    # Accept the canonical ``Idempotency-Key`` HTTP header (Stripe-style)
    # in addition to the body field. The header is the industry
    # convention — clients that retry on network timeout typically reuse
    # the header but can't easily re-send the same JSON body — so
    # ignoring it would silently break the "retry-safe" contract Codex
    # review (PR #53) flagged. The body field still wins when both are
    # present, so a deliberate caller can override.
    idempotency_key = payload.idempotency_key or request.headers.get("Idempotency-Key") or None
    try:
        disposition, replay_status, replay_body = claim_idempotency_slot(
            api_key=request.api_key,
            idempotency_key=idempotency_key,
            fingerprint=fingerprint,
        )
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    if disposition == "replay":
        return replay_status, replay_body
    if disposition == "in_flight":
        raise HttpError(
            409,
            "An identical request with this idempotency_key is still in flight; retry shortly.",
        )

    # Platform-quota check has to be inside the claim window because it
    # depends on database state that other concurrent claims could
    # change. Drafts are excluded from the count inside
    # ``check_platform_quota`` so creating drafts cannot exhaust the
    # platform's posting cap.
    if payload.action == "schedule":
        try:
            check_platform_quota(social_account)
        except HttpError:
            release_idempotent_claim(api_key=request.api_key, idempotency_key=idempotency_key)
            raise

    # Single try/except covers every step from create_post through
    # finalize_idempotent_response. Codex review found that earlier
    # code committed the Post + PlatformPost via create_post and then
    # built the response / wrote the audit / called finalize OUTSIDE
    # the release path — so a transient DB error during response build
    # or finalize left the idempotency slot wedged in PENDING forever
    # while the work had already succeeded. Folding everything under
    # one ``try / except / release`` closes that window: any exception
    # after the claim releases the slot, the agent can retry, and the
    # retry will reach create_post fresh (or replay if finalize did
    # commit before the failure).
    try:
        post = create_post(
            workspace=request.api_key.workspace,
            social_account=social_account,
            caption=payload.caption,
            media_asset_ids=payload.media_asset_ids,
            title=payload.title,
            first_comment=payload.first_comment,
            internal_notes=payload.internal_notes,
            scheduled_at=payload.scheduled_at,
            # A scheduled post carries a real time, not a proposal — ignore any
            # proposed_publish_at when scheduling so the two never coexist.
            proposed_publish_at=None if payload.action == "schedule" else payload.proposed_publish_at,
            author=request.user if not request.user.is_anonymous else None,
            status="scheduled" if payload.action == "schedule" else "draft",
            platform_overrides=platform_overrides,
            platform_extra=platform_extra,
        )
        body = _post_to_response(request, post)
        status_code = 201
        log_audit_entry(
            request,
            action=f"post.create.{payload.action}",
            target_id=post.id,
            status_code=status_code,
        )
        # ``model_dump(mode='json')`` yields JSON-safe primitives
        # (UUID→str, datetime→ISO-8601 str) so the response_body
        # JSONField round-trips cleanly through psycopg's jsonb adapter.
        finalize_idempotent_response(
            api_key=request.api_key,
            idempotency_key=idempotency_key,
            status_code=status_code,
            body=body.model_dump(mode="json"),
        )
    except ValueError as exc:
        # Use the *effective* idempotency key (header fallback applied)
        # so a header-only client's claim is released too — Codex PR #53
        # round-3 flagged that the previous ``payload.idempotency_key``
        # was None on header-only requests and left the claim wedged in
        # PENDING until the 24h sweep.
        release_idempotent_claim(api_key=request.api_key, idempotency_key=idempotency_key)
        raise HttpError(422, str(exc)) from exc
    except Exception:
        release_idempotent_claim(api_key=request.api_key, idempotency_key=idempotency_key)
        raise
    return status_code, body


@router.get("/{post_id}", response=PostResponse, summary="Read a single post")
def retrieve(request, post_id: uuid.UUID):
    enforce_http_rate_limits(request, is_write=False)
    post = _get_workspace_post(request, post_id)
    log_audit_entry(request, action="post.read", target_id=post.id, status_code=200)
    return _post_to_response(request, post)


@router.patch("/{post_id}", response=PostResponse, summary="Update draft fields")
def update(request, post_id: uuid.UUID, payload: UpdatePostRequest):
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")  # mirrors composer's create-or-edit perm
    post = _get_workspace_post(request, post_id)

    # Only allow updates while editable.
    if not post.is_editable:
        raise HttpError(409, f"Post is not editable in status {post.status}.")

    # Re-timing a scheduled post is publish-budget behaviour: pushing
    # ``scheduled_at`` into the past makes the publisher fire the post on
    # its very next poll (~15 s), and pushing it far into the future buries
    # admin-scheduled content. Either is a privilege escalation for a key
    # that doesn't hold ``publish_directly`` — the create / schedule routes
    # and every MCP transition tool gate this exact mutation on that
    # permission, and the PATCH route must do the same to stay consistent.
    # Codex PR #53 security review (round 4) caught this gap.
    if payload.scheduled_at is not None and post.platform_posts.filter(status="scheduled").exists():
        _require_perm(request, "publish_directly")

    # ---- Validate-everything-first.
    #
    # Codex review found two bugs in the previous implementation:
    #   (a) ``scheduled_children.update(scheduled_at=...)`` ran BEFORE
    #       media validation, so a 422 from a foreign media asset still
    #       committed the new schedule timestamp to the DB.
    #   (b) ``post.media_attachments.all().delete()`` + the create loop
    #       were not wrapped in a transaction, so a mid-loop failure
    #       deleted the originals and persisted only a partial new set.
    # Fix: resolve every required reference and reject every invalid
    # input before any database mutation, then perform all mutations
    # inside a single ``transaction.atomic()`` block. Either everything
    # commits or nothing does.
    from django.db import transaction

    from apps.composer.models import PostMedia
    from apps.media_library.models import MediaAsset

    wanted_media: list = []
    resolved_assets: dict = {}
    if payload.media_asset_ids is not None:
        wanted_media = list(payload.media_asset_ids)
        resolved_assets = {a.id: a for a in MediaAsset.objects.filter(id__in=wanted_media, workspace=post.workspace)}
        missing = [i for i in wanted_media if i not in resolved_assets]
        if missing:
            raise HttpError(422, f"Media asset(s) not in workspace: {missing}")
        # A scheduled post may be edited, but not into one it can't publish:
        # swapping a TikTok post's video for an image, or emptying a pin's
        # media, would leave it queued to fail after the schedule route had
        # checked it.
        reason = media_change_blocker(
            post, media_types_after=usable_media_types(resolved_assets[mid] for mid in wanted_media)
        )
        if reason:
            raise HttpError(422, reason)

    # YouTube settings, validated for every YouTube child before anything is
    # written (same rules as the composer; see apps.composer.youtube_settings).
    youtube_extras: dict = {}
    if payload.youtube is not None:
        youtube_children = [pp for pp in post.platform_posts.all() if pp.social_account.platform == "youtube"]
        if not youtube_children:
            raise HttpError(422, "youtube settings were sent, but this post has no YouTube account.")
        data = payload.youtube.as_settings_data()
        for pp in youtube_children:
            try:
                youtube_extras[pp.id] = (
                    pp,
                    updated_settings(pp.social_account, pp.platform_extra, data, workspace=post.workspace),
                )
            except YouTubeSettingsError as exc:
                raise HttpError(422, str(exc)) from exc

    # post_type / cover_frame_ms (DROIX): applied on top of each child's
    # extra (and of its new YouTube settings, if any), so no other key is lost.
    # post_type goes to every child; cover_frame_ms to the Instagram ones.
    new_extras: dict = dict(youtube_extras)
    post_settings = payload.post_settings_data()
    if post_settings:
        children = list(post.platform_posts.all())
        if "cover_frame_ms" in post_settings and not any(
            pp.social_account.platform in INSTAGRAM_PLATFORMS for pp in children
        ):
            raise HttpError(422, "cover_frame_ms was sent, but this post has no Instagram account.")
        for pp in children:
            data = dict(post_settings)
            if pp.social_account.platform not in INSTAGRAM_PLATFORMS:
                data.pop("cover_frame_ms", None)
            if not data:
                continue
            base = new_extras[pp.id][1] if pp.id in new_extras else pp.platform_extra
            try:
                new_extras[pp.id] = (pp, updated_post_settings(pp.social_account, base, data))
            except PostSettingsError as exc:
                raise HttpError(422, str(exc)) from exc

    # Google Business post type and button (DROIX): replaces the block on each
    # Google Business child, on top of whatever the steps above produced.
    if payload.google_business is not None:
        gbp_children = [pp for pp in post.platform_posts.all() if pp.social_account.platform == "google_business"]
        if not gbp_children:
            raise HttpError(
                422, "google_business settings were sent, but this post has no Google Business Profile account."
            )
        gbp_data = payload.google_business.as_settings_data()
        for pp in gbp_children:
            base = new_extras[pp.id][1] if pp.id in new_extras else pp.platform_extra
            try:
                new_extras[pp.id] = (pp, updated_google_business_extra(pp.social_account, base, gbp_data))
            except GoogleBusinessSettingsError as exc:
                raise HttpError(422, str(exc)) from exc

    with transaction.atomic():
        for pp, extra in new_extras.values():
            pp.platform_extra = extra
            pp.save(update_fields=["platform_extra", "updated_at"])
        update_fields: list[str] = []
        if payload.caption is not None:
            post.caption = payload.caption
            update_fields.append("caption")
        if payload.title is not None:
            post.title = payload.title
            update_fields.append("title")
        if payload.first_comment is not None:
            post.first_comment = payload.first_comment
            update_fields.append("first_comment")
        if payload.internal_notes is not None:
            post.internal_notes = payload.internal_notes
            update_fields.append("internal_notes")
        if payload.scheduled_at is not None:
            # Re-time any currently-scheduled child. Drafts are unaffected.
            # ``QuerySet.update()`` bypasses ``auto_now``, so we include
            # ``updated_at=timezone.now()`` explicitly. Otherwise each
            # child's ``updated_at`` would freeze at its creation time
            # despite an effective state change.
            from django.utils import timezone as _tz

            scheduled_children = post.platform_posts.filter(status="scheduled")
            scheduled_children.update(scheduled_at=payload.scheduled_at, updated_at=_tz.now())
            post.scheduled_at = payload.scheduled_at
            update_fields.append("scheduled_at")
        if payload.proposed_publish_at is not None:
            # Draft-stage suggestion; null is a no-op, consistent with the
            # other PATCH fields. Not gated on publish_directly — it never
            # reaches the publisher.
            post.proposed_publish_at = payload.proposed_publish_at
            update_fields.append("proposed_publish_at")
        if payload.media_asset_ids is not None:
            # Replace the attachment set in order. Validated above, so
            # the only remaining failure modes are DB-level — the atomic
            # block rolls back the whole route if any single
            # ``PostMedia.objects.create`` raises.
            post.media_attachments.all().delete()
            for position, mid in enumerate(wanted_media):
                PostMedia.objects.create(
                    post=post,
                    media_asset=resolved_assets[mid],
                    position=position,
                )

        if update_fields:
            post.save(update_fields=[*update_fields, "updated_at"])

        sync_post_scheduled_at(post)

    if youtube_extras:
        # "upload now" switched on (or off) for a scheduled post starts (or
        # stops) its early upload now rather than on the next sweep.
        from apps.publisher.youtube_publish_at import request_sync

        request_sync([pp for pp, _extra in youtube_extras.values()])

    post.refresh_from_db()
    log_audit_entry(request, action="post.update", target_id=post.id, status_code=200)
    return _post_to_response(request, post)


@router.post("/{post_id}/schedule", response=PostResponse, summary="Schedule a draft")
def schedule(request, post_id: uuid.UUID, payload: ScheduleRequest):
    enforce_http_rate_limits(request, is_write=True)
    # Same ``publish_directly`` contract as the create-with-schedule
    # branch: only keys that can publish-directly may push a post into
    # the SCHEDULED state. See ``create``.
    _require_perm(request, "create_posts")
    _require_perm(request, "publish_directly")
    post = _get_workspace_post(request, post_id)

    # Schedule every draft child; a single-account key produces one child,
    # but defensively we apply the transition to all draft children so we
    # don't half-schedule.
    drafts = list(post.platform_posts.filter(status="draft"))
    if not drafts:
        raise HttpError(409, "No draft platform posts to schedule.")

    # Quota check is per-account, so we evaluate it once per child before
    # we touch any state. Doing the checks first means an over-quota
    # account fails the whole route with 429 — no partial commit.
    for pp in drafts:
        check_platform_quota(pp.social_account)

    # Wrap the per-child transitions in a single outer atomic so a
    # mid-loop ValueError rolls back any earlier ``scheduled`` commits.
    # Without this, child 1 could be persisted as ``scheduled`` while
    # child 2's ``transition_to`` rejects the move (concurrent admin
    # edit, state-machine conflict) — the route 422s but the post is
    # left in a half-scheduled state.
    from django.db import transaction

    with transaction.atomic():
        for pp in drafts:
            try:
                transition_platform_post(pp, "scheduled", scheduled_at=payload.scheduled_at)
            except ValueError as exc:
                raise HttpError(422, str(exc)) from exc

    post.refresh_from_db()
    log_audit_entry(request, action="post.schedule", target_id=post.id, status_code=200)
    return _post_to_response(request, post)


@router.post("/{post_id}/cancel", response=PostResponse, summary="Cancel a scheduled post (back to draft)")
def cancel(request, post_id: uuid.UUID):
    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    post = _get_workspace_post(request, post_id)

    scheduled_children = list(post.platform_posts.filter(status="scheduled"))
    if not scheduled_children:
        raise HttpError(409, "No scheduled platform posts to cancel.")

    # Same atomic-loop reasoning as ``schedule``: any per-child transition
    # failure rolls back the whole cancellation. Half-cancelled posts
    # would otherwise leave the publisher with a mix of ``draft`` and
    # ``scheduled`` children, which is exactly the inconsistent state
    # the route was supposed to prevent.
    from django.db import transaction

    with transaction.atomic():
        for pp in scheduled_children:
            try:
                transition_platform_post(pp, "draft")
            except ValueError as exc:
                raise HttpError(422, str(exc)) from exc

    post.refresh_from_db()
    log_audit_entry(request, action="post.cancel", target_id=post.id, status_code=200)
    return _post_to_response(request, post)


# ---------------------------------------------------------------------------
# YouTube: the uploaded video (DROIX)
# ---------------------------------------------------------------------------


def _youtube_children_with_video(post: Post) -> list:
    from apps.publisher import youtube_video

    children = [
        pp
        for pp in post.platform_posts.select_related("social_account", "post__author")
        if pp.social_account.platform == "youtube"
    ]
    if not children:
        raise HttpError(409, "This post has no YouTube account.")
    with_video = [pp for pp in children if youtube_video.video_id(pp) and not youtube_video.is_deleted(pp)]
    if not with_video:
        raise HttpError(409, "This post has no video on YouTube.")
    return with_video


def _youtube_http_error(exc) -> HttpError:
    """409 for a refusal before YouTube was asked, 502 when YouTube failed."""
    return HttpError(409 if getattr(exc, "precondition", False) else 502, str(exc))


@router.post(
    "/{post_id}/youtube/sync",
    response=YouTubeSyncResponse,
    summary="Push the post's YouTube settings to its uploaded video",
)
def youtube_sync(request, post_id: uuid.UUID, payload: YouTubeSyncRequest):
    """Send the title, description, tags, category, languages, translations, status
    settings and thumbnail to the video with ``videos.update`` / ``thumbnails.set``,
    and report what changed.

    Explicit only: nothing reaches an uploaded video otherwise, because the team also
    edits in YouTube Studio. Fields BrightBean doesn't hold are left alone, and
    translations added in Studio are kept. ``youtube`` / ``title`` / ``description``
    are applied first (and saved), which is how a published post's YouTube settings
    change. ``dry_run`` compares only. Privacy is sent only once the post is
    published: an upload_now video keeps YouTube's private + publish time until then.
    Costs 1 unit (read) + 50 (update, when something differs) + 50 (thumbnail, when
    it changed).
    """
    from django.db import transaction

    from apps.publisher import youtube_video

    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    if not payload.dry_run:
        _require_perm(request, "publish_directly")
    post = _get_workspace_post(request, post_id)
    children = _youtube_children_with_video(post)

    errors = title_description_errors(payload.title, payload.description)
    if errors:
        raise HttpError(422, "; ".join(errors))
    data = payload.youtube.as_settings_data() if payload.youtube is not None else None
    for pp in children:
        if data is not None:
            try:
                pp.platform_extra = updated_settings(
                    pp.social_account, pp.platform_extra, data, workspace=post.workspace
                )
            except YouTubeSettingsError as exc:
                raise HttpError(422, str(exc)) from exc
        youtube_video.stage_title_description(pp, title=payload.title, description=payload.description)

    if not payload.dry_run and (data is not None or payload.title is not None or payload.description is not None):
        with transaction.atomic():
            for pp in children:
                pp.save(
                    update_fields=[
                        "platform_extra",
                        "platform_specific_title",
                        "platform_specific_caption",
                        "updated_at",
                    ]
                )

    results = []
    for pp in children:
        try:
            outcome = youtube_video.push_changes(pp, user=_acting_user(request), dry_run=payload.dry_run)
        except youtube_video.YouTubeVideoError as exc:
            raise _youtube_http_error(exc) from exc
        results.append(YouTubeSyncResult(platform_post_id=pp.id, **outcome.as_dict()))

    post.refresh_from_db()
    log_audit_entry(request, action="post.youtube.sync", target_id=post.id, status_code=200)
    return YouTubeSyncResponse(results=results, post=_post_to_response(request, post))


@router.post("/{post_id}/youtube/unlist", response=PostResponse, summary="Make the post's YouTube video unlisted")
def youtube_unlist(request, post_id: uuid.UUID):
    """``videos.update`` status: privacy becomes unlisted (published videos only).

    The post's stored privacy becomes unlisted too, so a later sync keeps it.
    """
    from apps.publisher import youtube_video

    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    _require_perm(request, "publish_directly")
    post = _get_workspace_post(request, post_id)
    for pp in _youtube_children_with_video(post):
        try:
            youtube_video.unlist_video(pp, user=_acting_user(request))
        except youtube_video.YouTubeVideoError as exc:
            raise _youtube_http_error(exc) from exc
    post.refresh_from_db()
    log_audit_entry(request, action="post.youtube.unlist", target_id=post.id, status_code=200)
    return _post_to_response(request, post)


@router.post("/{post_id}/youtube/delete", response=PostResponse, summary="Delete the post's video from YouTube")
def youtube_delete(request, post_id: uuid.UUID, payload: YouTubeDeleteRequest):
    """``videos.delete``. Needs ``{"confirm": true}``; can't be undone.

    The post stays in BrightBean as the record (``youtube.deleted`` is true). A
    scheduled post must be cancelled first.
    """
    from apps.publisher import youtube_video

    enforce_http_rate_limits(request, is_write=True)
    _require_perm(request, "create_posts")
    _require_perm(request, "publish_directly")
    if not payload.confirm:
        raise HttpError(422, 'Deleting a YouTube video needs {"confirm": true}.')
    post = _get_workspace_post(request, post_id)
    for pp in _youtube_children_with_video(post):
        try:
            youtube_video.delete_video(pp, user=_acting_user(request))
        except youtube_video.YouTubeVideoError as exc:
            raise _youtube_http_error(exc) from exc
    post.refresh_from_db()
    log_audit_entry(request, action="post.youtube.delete", target_id=post.id, status_code=200)
    return _post_to_response(request, post)


def _acting_user(request):
    user = getattr(request, "user", None)
    if user is not None and not getattr(user, "is_anonymous", True):
        return user
    api_key = getattr(request, "api_key", None)
    return getattr(api_key, "issued_by", None) if api_key is not None else None
