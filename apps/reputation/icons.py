"""The small logo shown beside a watched domain: the icon its own site declares.

Only the address is kept; the browser loads the picture from the site itself,
so no icon service learns which domains a workspace watches.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx
from django.utils import timezone

from apps.common.validators import is_safe_url

from .models import BrandMonitor

logger = logging.getLogger(__name__)

REFRESH_AFTER = timedelta(days=30)
RETRY_AFTER = timedelta(days=1)

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BrightBean)", "Accept": "text/html,image/*;q=0.9,*/*;q=0.5"}
_MAX_BYTES = 512 * 1024
_MAX_REDIRECTS = 4
_MAX_URL_LENGTH = 2000
# Shown at 14px: the smallest icon that is still sharp on a dense screen.
_WANTED_SIZE = 32


class _IconLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.icons: list[tuple[int, str]] = []  # (size in pixels, 0 when not stated; href)
        self.base = ""

    def handle_starttag(self, tag, attrs):
        values = {name: value or "" for name, value in attrs}
        if tag == "base" and not self.base:
            self.base = values.get("href", "")
        if tag != "link" or not values.get("href"):
            return
        rel = values.get("rel", "").lower().split()
        touch = "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel
        if "icon" not in rel and not touch:
            return
        size = re.match(r"(\d+)x\d+", values.get("sizes", "").strip().lower())
        self.icons.append((int(size.group(1)) if size else (180 if touch else 0), values["href"].strip()))


def _fetch(url: str) -> tuple[str, str, bytes] | None:
    """``(final address, content type, start of the body)``, or ``None``.

    The domain was typed by a user, so every hop is checked to be a public
    address before it is requested.
    """
    for _hop in range(_MAX_REDIRECTS + 1):
        if not url.startswith("https://") or not is_safe_url(url):
            return None
        try:
            with httpx.stream("GET", url, headers=_HEADERS, timeout=8.0, follow_redirects=False) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                if response.status_code != 200:
                    return None
                body = b""
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) >= _MAX_BYTES:
                        break
                return url, response.headers.get("content-type", "").lower(), body[:_MAX_BYTES]
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            return None
    return None


def find_icon(domain: str) -> str:
    """The address of ``domain``'s icon, or ``""`` when it has none we can use."""
    page = _fetch(f"https://{domain}/")
    if page is not None and "html" in page[1]:
        address, _content_type, body = page
        links = _IconLinks()
        links.feed(body.decode("utf-8", errors="replace"))
        base = urljoin(address, links.base)
        # Big enough first, the smallest of those; then unstated sizes; then too small.
        ranked = sorted(
            links.icons, key=lambda icon: (0, icon[0]) if icon[0] >= _WANTED_SIZE else (1 if icon[0] == 0 else 2, 0)
        )
        for _size, href in ranked:
            url = urljoin(base, href)
            if url.startswith("https://") and len(url) <= _MAX_URL_LENGTH:
                return url
    fallback = _fetch(f"https://{domain}/favicon.ico")
    return fallback[0] if fallback is not None and fallback[1].startswith("image/") else ""


def refresh_icons(monitor: BrandMonitor, now: datetime | None = None) -> bool:
    """Look up the icons ``monitor`` lacks or has had for long. Returns whether it looked."""
    now = now or timezone.now()
    known = monitor.domain_icons or {}
    icons = {}
    looked = False
    for domain in monitor.domains:
        entry = known.get(domain)
        if entry and now - datetime.fromisoformat(entry["checked_at"]) < (
            REFRESH_AFTER if entry["url"] else RETRY_AFTER
        ):
            icons[domain] = entry
            continue
        looked = True
        # A site that is down for a moment keeps the icon it had.
        url = find_icon(domain) or (entry["url"] if entry else "")
        icons[domain] = {"url": url, "checked_at": now.isoformat()}
    if icons != known:
        monitor.domain_icons = icons
        BrandMonitor.objects.filter(pk=monitor.pk).update(domain_icons=icons)
    return looked


def refresh_due_icons(now: datetime | None = None) -> None:
    for monitor in BrandMonitor.objects.filter(is_enabled=True, workspace__is_archived=False):
        try:
            refresh_icons(monitor, now)
        except Exception:
            # Decoration: never let it take the mention checks down with it.
            logger.exception("Could not look up icons for brand monitor %s", monitor.pk)
