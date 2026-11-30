"""Google Business Profile listing photos: list, upload and delete.

The photos of the business listing itself (cover, logo, interior …), not of a
post. Kept apart from ``views`` so it stays self-contained. The bytes go to
Google directly (``media:startUpload``), so nothing has to be publicly
reachable and nothing is stored in BrightBean.
"""

from __future__ import annotations

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django_ratelimit.decorators import ratelimit
from PIL import Image, UnidentifiedImageError

from apps.members.decorators import require_permission
from providers.exceptions import ProviderError
from providers.google_business import PHOTO_CATEGORIES, normalize_photo_category

from .models import SocialAccount

logger = logging.getLogger(__name__)

#: Google's limits for a listing photo.
PHOTO_MIN_BYTES = 10 * 1024
PHOTO_MAX_BYTES = 5 * 1024 * 1024
PHOTO_MIN_SIDE = 250
_FORMAT_MIME = {"JPEG": "image/jpeg", "PNG": "image/png"}

CATEGORY_LABELS = {
    "COVER": "Cover",
    "PROFILE": "Logo / profile",
    "EXTERIOR": "Exterior",
    "INTERIOR": "Interior",
    "PRODUCT": "Product",
    "ADDITIONAL": "Additional",
}


def _check_photo(upload) -> tuple[str | None, str]:
    """Return ``(error, mime type)`` for an uploaded listing photo."""
    if upload.size < PHOTO_MIN_BYTES:
        return "Google needs a photo of at least 10 KB.", ""
    if upload.size > PHOTO_MAX_BYTES:
        return "Google accepts photos up to 5 MB.", ""
    try:
        with Image.open(upload) as image:
            fmt = image.format or ""
            width, height = image.size
    except (UnidentifiedImageError, OSError):
        return "That file is not a JPG or PNG image.", ""
    finally:
        upload.seek(0)
    if fmt not in _FORMAT_MIME:
        return "Upload a JPG or PNG image.", ""
    if min(width, height) < PHOTO_MIN_SIDE:
        return f"Google needs photos at least {PHOTO_MIN_SIDE} px on the short side.", ""
    return None, _FORMAT_MIME[fmt]


def _media_rows(items: list[dict]) -> list[dict]:
    rows = []
    for item in items:
        if item.get("mediaFormat", "PHOTO") != "PHOTO":
            continue
        category = (item.get("locationAssociation") or {}).get("category", "")
        rows.append(
            {
                "name": item.get("name", ""),
                "thumbnail_url": item.get("thumbnailUrl") or item.get("googleUrl") or "",
                "google_url": item.get("googleUrl") or "",
                "category": CATEGORY_LABELS.get(category, category.replace("_", " ").title() or "Uncategorised"),
            }
        )
    return rows


@login_required
@require_permission("manage_social_accounts")
@ratelimit(key="user", rate="20/m", method="POST", block=True)
def gbp_photos(request, workspace_id, account_id):
    """List the listing's photos; POST ``action=upload`` or ``action=delete``."""
    account = get_object_or_404(
        SocialAccount.objects.for_workspace(workspace_id),
        id=account_id,
        platform="google_business",
    )
    # Imported here: the engine imports the social_accounts models.
    from apps.publisher.engine import _provider_and_access_token

    if request.method == "POST":
        provider, access_token = _provider_and_access_token(account)
        action = request.POST.get("action")
        try:
            if action == "upload":
                upload = request.FILES.get("photo")
                try:
                    category = normalize_photo_category(request.POST.get("category", ""))
                except ValueError:
                    category = ""
                if not upload:
                    messages.error(request, "Choose a photo to upload.")
                elif category not in PHOTO_CATEGORIES:
                    messages.error(request, "Choose a category for the photo.")
                else:
                    error, mime = _check_photo(upload)
                    if error:
                        messages.error(request, error)
                    else:
                        provider.upload_location_photo(access_token, category, data=upload.read(), content_type=mime)
                        messages.success(request, "Photo uploaded. Google may take a while to show it.")
            elif action == "delete":
                provider.delete_location_media(access_token, request.POST.get("media_name", ""))
                messages.success(request, "Photo deleted.")
            else:
                messages.error(request, "Unknown action.")
        except ValueError as exc:
            messages.error(request, str(exc))
        except ProviderError as exc:
            logger.warning("GBP listing photo %s failed for %s: %s", action, account, exc)
            messages.error(request, f"Google refused the request: {exc}")
        return redirect("social_accounts:gbp_photos", workspace_id=workspace_id, account_id=account.id)

    photos: list[dict] = []
    load_error = ""
    try:
        provider, access_token = _provider_and_access_token(account)
        photos = _media_rows(provider.list_location_media(access_token))
    except ProviderError as exc:
        logger.warning("Listing GBP photos failed for %s: %s", account, exc)
        load_error = str(exc)

    return render(
        request,
        "social_accounts/gbp_photos.html",
        {
            "account": account,
            "workspace_id": workspace_id,
            "photos": photos,
            "load_error": load_error,
            "categories": [(value, CATEGORY_LABELS[value]) for value in PHOTO_CATEGORIES],
            "settings_active": "social_accounts",
        },
    )
