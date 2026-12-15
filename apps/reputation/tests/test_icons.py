"""Finding the icon a watched domain's own site declares."""

from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest

from apps.reputation import icons
from apps.reputation.models import BrandMonitor

from .conftest import NOW


@pytest.fixture
def site(monkeypatch):
    """Serve ``{address: httpx.Response}`` in place of the internet; returns the addresses asked for."""

    def serve(pages, unsafe=()):
        asked = []

        def handler(request):
            asked.append(str(request.url))
            return pages.get(str(request.url), httpx.Response(404))

        client = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(icons.httpx, "stream", client.stream)
        monkeypatch.setattr(icons, "is_safe_url", lambda url: httpx.URL(url).host not in unsafe)
        return asked

    return serve


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        # The smallest that is big enough.
        (
            '<link rel="icon" sizes="16x16" href="/16.png"><link rel="icon" sizes="512x512" href="/512.png">'
            '<link rel="icon" sizes="192x192" href="/192.png">',
            "https://acme.example/192.png",
        ),
        (
            '<link rel="icon" href="/favicon.ico"><link rel="apple-touch-icon" href="/touch.png">',
            "https://acme.example/touch.png",
        ),
        ('<link rel="shortcut icon" href="//cdn.example/i.png">', "https://cdn.example/i.png"),
        ('<link rel="mask-icon" href="/mask.svg"><link rel="icon" href="data:image/png;base64,AA">', ""),
        ('<link rel="icon" href="http://acme.example/plain.png">', ""),
    ],
)
def test_the_icon_is_the_one_the_page_declares(site, head, expected):
    site({"https://acme.example/": httpx.Response(200, html=f"<html><head>{head}</head></html>")})
    assert icons.find_icon("acme.example") == expected


def test_favicon_ico_is_the_fallback_when_it_is_a_picture(site):
    page = httpx.Response(200, html="<html></html>")
    icon = "https://acme.example/favicon.ico"
    site({"https://acme.example/": page, icon: httpx.Response(200, headers={"content-type": "image/x-icon"})})
    assert icons.find_icon("acme.example") == icon
    site({"https://acme.example/": page, icon: httpx.Response(200, html="not found, politely")})
    assert icons.find_icon("acme.example") == ""


def test_a_redirect_to_a_private_address_is_not_followed(site):
    asked = site(
        {"https://acme.example/": httpx.Response(302, headers={"location": "https://internal.example/"})},
        unsafe={"internal.example"},
    )
    assert icons.find_icon("acme.example") == ""
    assert not any("internal" in address for address in asked)


def test_icons_are_looked_up_once_and_refreshed_in_time(monitor):
    with patch.object(icons, "find_icon", return_value="https://acme.example/i.png") as find:
        icons.refresh_due_icons(NOW)
        icons.refresh_due_icons(NOW + timedelta(days=29))
        assert find.call_count == 1
        icons.refresh_due_icons(NOW + timedelta(days=31))
        assert find.call_count == 2
        # A site that is down keeps its icon, and is asked again the next day.
        find.return_value = ""
        icons.refresh_due_icons(NOW + timedelta(days=70))
    monitor.refresh_from_db()
    assert monitor.domain_icons["acme.example"]["url"] == "https://acme.example/i.png"


def test_a_site_without_an_icon_is_asked_again_the_next_day(monitor):
    with patch.object(icons, "find_icon", return_value="") as find:
        icons.refresh_due_icons(NOW)
        icons.refresh_due_icons(NOW + timedelta(hours=6))
        assert find.call_count == 1
        icons.refresh_due_icons(NOW + timedelta(days=1))
        assert find.call_count == 2


def test_a_keyword_borrows_the_icon_of_the_domain_called_the_same(monitor):
    entry = {"url": "https://acme.example/i.png", "checked_at": NOW.isoformat()}
    named = BrandMonitor(
        keywords=["Acme", "ACME Store", "Other"],
        domains=["acme.example", "acme-store.example"],
        domain_icons={"acme.example": entry, "acme-store.example": {**entry, "url": "https://s.example/i.png"}},
    )
    assert named.term_icons == {
        "acme.example": "https://acme.example/i.png",
        "acme-store.example": "https://s.example/i.png",
        "Acme": "https://acme.example/i.png",
        "ACME Store": "https://s.example/i.png",
    }
