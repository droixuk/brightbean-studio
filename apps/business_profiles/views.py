"""The per-location "Business profile" page and its edit endpoints.

Any workspace member can view; edits need ``manage_social_accounts``. Every
POST answers with the whole page: HTMX swaps the ``#business-profile``
container (``hx-select``), and a browser without HTMX gets a redirect.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.decorators import ratelimit

from apps.members.decorators import membership_permissions, require_permission
from providers.google_business_profile import BusinessProfileError

from . import services
from .hours import HoursError, long_closure_warnings, parse_more_hours, parse_regular_hours
from .models import ProfileChange

logger = logging.getLogger(__name__)

TABS = ("hours", "holidays", "info", "attributes", "sync")
RECENT_CHANGES = 20


def _account(workspace_id, account_id):
    return get_object_or_404(services.location_accounts(workspace_id), pk=account_id)


def _json_field(request, name: str, default: Any) -> Any:
    raw = request.POST.get(name)
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise services.ProfileUpdateError("The form was not submitted correctly. Reload the page and retry.") from exc


def _page(request, account, *, tab="hours", notice="", error="", warnings=None, status=200) -> HttpResponse:
    snapshot = services.get_snapshot(account)
    location = snapshot.location or {}
    attributes, skipped_attributes = services.attribute_fields(snapshot)
    categories = location.get("categories") or {}
    can_edit = bool(membership_permissions(request).get("manage_social_accounts"))
    context = {
        "account": account,
        "workspace_id": account.workspace_id,
        "snapshot": snapshot,
        "location": location,
        "metadata": location.get("metadata") or {},
        "can_edit": can_edit,
        "active_tab": tab if tab in TABS else "hours",
        "notice": notice,
        "error": error,
        "warnings": warnings or [],
        "settings_active": "social_accounts",
        "regular_days": parse_regular_hours(location.get("regularHours")),
        "more_hours": parse_more_hours(location.get("moreHours")),
        "more_hours_types": snapshot.more_hours_types or [],
        "open_status": (location.get("openInfo") or {}).get("status", "OPEN"),
        "open_statuses": services.OPEN_STATUSES,
        "holiday_rows": services.holiday_rows(snapshot),
        "closure_warnings": long_closure_warnings(location.get("specialHours")),
        "has_regular_hours": bool((location.get("regularHours") or {}).get("periods")),
        "other_locations": list(services.location_accounts(account.workspace_id).exclude(pk=account.pk))
        if can_edit
        else [],
        "description": (location.get("profile") or {}).get("description", ""),
        "primary_phone": (location.get("phoneNumbers") or {}).get("primaryPhone", ""),
        "website": location.get("websiteUri", ""),
        "primary_category": categories.get("primaryCategory") or {},
        "additional_categories": categories.get("additionalCategories") or [],
        "max_description": services.MAX_DESCRIPTION_LENGTH,
        "attribute_groups": attributes,
        "skipped_attributes": skipped_attributes,
        "bool_choices": (("true", "Yes"), ("false", "No"), ("", "Not set")),
        "attributes_set": sum(g["set_count"] for g in attributes),
        "attributes_total": sum(g["total"] for g in attributes),
        "field_rows": services.field_status_rows(snapshot),
        "changes": ProfileChange.objects.for_workspace(account.workspace_id)
        .filter(social_account=account)
        .select_related("user")[:RECENT_CHANGES],
    }
    return render(request, "business_profiles/profile.html", context, status=status)


def _respond(request, account, *, tab, notice="", error="", warnings=None) -> HttpResponse:
    if request.htmx:
        return _page(request, account, tab=tab, notice=notice, error=error, warnings=warnings)
    if error:
        messages.error(request, error)
    elif notice:
        messages.success(request, notice)
    for warning in warnings or []:
        messages.warning(request, warning)
    url = reverse("business_profiles:profile", kwargs={"workspace_id": account.workspace_id, "account_id": account.pk})
    return redirect(f"{url}?tab={tab}")


def _change_notice(change: ProfileChange | None) -> str:
    if change is None:
        return "Nothing changed, so nothing was sent to Google."
    if change.status == ProfileChange.Status.PENDING:
        return "Saved. Google is reviewing the change; it shows as pending until approved."
    if change.status == ProfileChange.Status.REJECTED:
        return "Sent, but Google's current value differs. See Sync status."
    return "Saved and live on Google."


@login_required
@require_GET
def profile(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    snapshot = services.get_snapshot(account)
    error = ""
    if snapshot.last_synced_at is None:
        try:
            services.sync_location(account)
        except (services.ProfileUpdateError, BusinessProfileError) as exc:
            error = str(exc)
    return _page(request, account, tab=request.GET.get("tab", "hours"), error=error)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def sync_now(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    tab = request.POST.get("tab", "sync")
    try:
        services.sync_location(account, force_metadata=True)
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return _respond(request, account, tab=tab, error=str(exc))
    return _respond(request, account, tab=tab, notice="Synced with Google.")


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def save_hours(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    try:
        snapshot = services.ensure_synced(account)
        valid_types = {t["hoursTypeId"] for t in snapshot.more_hours_types or []}
        more_hours = _json_field(request, "more_hours", None)
        changes = services.build_hours_changes(
            snapshot.location,
            regular_days=_json_field(request, "regular_hours", []),
            more_hours=more_hours,
            open_status=request.POST.get("open_status", ""),
            valid_more_hours_types=valid_types or None,
        )
        change = services.apply_location_changes(account, request.user, changes, kind=ProfileChange.Kind.HOURS)
    except HoursError as exc:
        return _respond(request, account, tab="hours", error=str(exc))
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return _respond(request, account, tab="hours", error=str(exc))
    warnings = []
    if request.POST.get("open_status") == "CLOSED_PERMANENTLY":
        warnings.append("The business is marked permanently closed on Google.")
    return _respond(request, account, tab="hours", notice=_change_notice(change), warnings=warnings)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def save_holidays(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    try:
        entries = _json_field(request, "entries", [])
        if not isinstance(entries, list):
            raise services.ProfileUpdateError("The form was not submitted correctly.")
        change, warnings = services.apply_holiday_hours(account, request.user, entries)
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return _respond(request, account, tab="holidays", error=str(exc))

    notice = _change_notice(change)
    target_ids = request.POST.getlist("targets")
    if target_ids:
        targets = services.location_accounts(workspace_id).filter(pk__in=target_ids).exclude(pk=account.pk)
        results = services.apply_holiday_hours_bulk(targets, request.user, entries)
        done = [r.account.account_name for r in results if not r.error]
        failed = [f"{r.account.account_name}: {r.error}" for r in results if r.error]
        if done:
            notice += f" Also applied to: {', '.join(done)}."
        for result in results:
            warnings.extend(f"{result.account.account_name}: {w}" for w in result.warnings)
        if failed:
            return _respond(
                request,
                account,
                tab="holidays",
                notice=notice,
                error="Not applied to " + "; ".join(failed),
                warnings=warnings,
            )
    return _respond(request, account, tab="holidays", notice=notice, warnings=warnings)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def save_info(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    try:
        snapshot = services.ensure_synced(account)
        additional = _json_field(request, "additional_categories", [])
        if not isinstance(additional, list):
            raise services.ProfileUpdateError("The form was not submitted correctly.")
        changes = services.build_info_changes(
            snapshot.location,
            description=request.POST.get("description", ""),
            primary_phone=request.POST.get("primary_phone", ""),
            website=request.POST.get("website", ""),
            primary_category=request.POST.get("primary_category", ""),
            additional_categories=[str(c) for c in additional],
        )
        change = services.apply_location_changes(account, request.user, changes, kind=ProfileChange.Kind.INFO)
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return _respond(request, account, tab="info", error=str(exc))
    return _respond(request, account, tab="info", notice=_change_notice(change))


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def save_attributes(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    # Every field is read as a list: repeatable URLs and multi-choice
    # attributes post several values; the service keeps the last one for the
    # single-value types.
    submitted: dict[str, services.AttributeValue] = {
        key[len("attr:") :]: request.POST.getlist(key) for key in request.POST if key.startswith("attr:")
    }
    try:
        change = services.apply_attributes(account, request.user, submitted)
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return _respond(request, account, tab="attributes", error=str(exc))
    if change:
        count = len(change.fields)
        notice = f"Saved {count} attribute{'s' if count != 1 else ''} on Google."
    else:
        notice = "Nothing changed, so nothing was sent to Google."
    return _respond(request, account, tab="attributes", notice=notice)


@login_required
@require_permission("manage_social_accounts")
@require_POST
@ratelimit(key="user", rate="30/m", method="POST", block=True)
def resolve_update(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    field_name = request.POST.get("field", "")
    action = request.POST.get("action", "")
    try:
        change = services.resolve_google_update(account, request.user, field_name, action)
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return _respond(request, account, tab="sync", error=str(exc))
    label = services.FIELD_LABELS.get(field_name, field_name)
    verb = "Accepted Google's" if action == "accept" else "Kept our"
    return _respond(request, account, tab="sync", notice=f"{verb} {label.lower()}. {_change_notice(change)}")


@login_required
@require_permission("manage_social_accounts")
@require_GET
@ratelimit(key="user", rate="60/m", block=True)
def category_search(request, workspace_id, account_id):
    account = _account(workspace_id, account_id)
    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})
    try:
        results = services.search_categories(account, query)
    except (services.ProfileUpdateError, BusinessProfileError) as exc:
        return JsonResponse({"results": [], "error": str(exc)}, status=502)
    return JsonResponse({"results": results})
