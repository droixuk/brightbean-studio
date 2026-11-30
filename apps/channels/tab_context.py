"""Context for the Posts / Analytics / Audience tabs (OWNED BY: channel-tabs slice).

Contract with the channel-page view:

    TAB_TEMPLATES = {"posts": "...", "analytics": "...", "audience": "..."}
    build(tab, request, account) -> dict   # extra template context for the tab

The page view renders ``TAB_TEMPLATES[tab]`` inside the page shell with the
shell context plus ``build(...)``. Each tab partial must work when loaded as
a full page and as an HTMX fragment (``partial=1``) of the same URL.
"""

from __future__ import annotations

from typing import Any

TAB_TEMPLATES: dict[str, str] = {
    "posts": "channels/tabs/_posts.html",
    "analytics": "channels/tabs/_analytics.html",
    "audience": "channels/tabs/_audience.html",
}


def build(tab: str, request, account) -> dict[str, Any]:
    return {}
