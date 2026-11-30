"""Fixtures: workspaces, GBP location accounts and a fake Google behind httpx."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.utils import timezone

from providers.google_business import GoogleBusinessProvider
from providers.google_business_profile import BUSINESS_INFO_API

_REAL_CLIENT = httpx.Client
TOKEN_URL = "https://oauth2.googleapis.com/token"

REGULAR = {
    "periods": [
        {"openDay": d, "openTime": {"hours": 9}, "closeDay": d, "closeTime": {"hours": 17}}
        for d in ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY")
    ]
}


def make_location(name="locations/1", **overrides) -> dict:
    location = {
        "name": name,
        "title": "DROIX Store",
        "phoneNumbers": {"primaryPhone": "020 7946 0000"},
        "websiteUri": "https://droix.ai",
        "profile": {"description": "Gadgets."},
        "categories": {
            "primaryCategory": {"name": "categories/gcid:electronics_store", "displayName": "Electronics store"},
            "additionalCategories": [],
        },
        "regularHours": copy.deepcopy(REGULAR),
        "openInfo": {"status": "OPEN", "canReopen": True},
        "metadata": {},
    }
    location.update(overrides)
    return location


class FakeGoogle:
    """In-memory Business Information API for one or more locations."""

    def __init__(self):
        self.locations: dict[str, dict] = {}
        self.google_versions: dict[str, dict] = {}
        self.pending: dict[str, set[str]] = {}
        self.attributes: dict[str, list[dict]] = {}
        self.attribute_metadata: list[dict] = []
        self.moderate = False
        self.failures: list[tuple[str, str, int, dict]] = []  # (method, path suffix, status, body)
        self.requests: list[httpx.Request] = []
        self.refreshes = 0

    def add(self, location: dict, google_version: dict | None = None) -> dict:
        self.locations[location["name"]] = location
        self.google_versions[location["name"]] = google_version or copy.deepcopy(location)
        self.pending[location["name"]] = set()
        self.attributes[location["name"]] = []
        return location

    def fail(self, method: str, suffix: str, status: int, body: dict | None = None):
        self.failures.append((method, suffix, status, body or {"error": {"code": status}}))

    def patches(self, *, validate_only: bool | None = None) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.method == "PATCH"
            and not r.url.path.endswith("/attributes")
            and (validate_only is None or (r.url.params.get("validateOnly") == "true") == validate_only)
        ]

    def _diff(self, name: str) -> list[str]:
        ours, google = self.locations[name], self.google_versions[name]
        keys = (set(ours) | set(google)) - {"name", "metadata"}
        return sorted(k for k in keys if ours.get(k) != google.get(k))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        for i, (method, suffix, status, body) in enumerate(self.failures):
            if request.method == method and url.endswith(suffix):
                del self.failures[i]
                return httpx.Response(status, json=body)
        if url == TOKEN_URL:
            self.refreshes += 1
            return httpx.Response(200, json={"access_token": f"fresh-{self.refreshes}", "expires_in": 3600})
        path = url[len(BUSINESS_INFO_API) + 1 :]
        params = request.url.params

        if path.endswith(":getGoogleUpdated"):
            name = path[: -len(":getGoogleUpdated")]
            return httpx.Response(
                200,
                json={
                    "location": self.google_versions[name],
                    "diffMask": ",".join(self._diff(name)),
                    "pendingMask": ",".join(sorted(self.pending[name])),
                },
            )
        if path.endswith("/attributes"):
            name = path[: -len("/attributes")]
            if request.method == "PATCH":
                mask = params["attributeMask"].split(",")
                body = json.loads(request.content)
                kept = [a for a in self.attributes[name] if a["name"] not in mask]
                self.attributes[name] = kept + body["attributes"]
            return httpx.Response(200, json={"attributes": self.attributes[name]})
        if path == "attributes":
            return httpx.Response(200, json={"attributeMetadata": self.attribute_metadata})
        if path == "categories:batchGet":
            return httpx.Response(
                200, json={"categories": [{"moreHoursTypes": [{"hoursTypeId": "DELIVERY", "displayName": "Delivery"}]}]}
            )
        if path == "categories":
            return httpx.Response(200, json={"categories": [{"name": "categories/gcid:cafe", "displayName": "Cafe"}]})
        if path in self.locations:
            location = self.locations[path]
            if request.method == "PATCH":
                mask = params["updateMask"].split(",")
                body = json.loads(request.content or b"{}")
                result = copy.deepcopy(location)
                for key in mask:
                    if key in body:
                        result[key] = body[key]
                    else:
                        result.pop(key, None)
                if params.get("validateOnly") != "true":
                    self.locations[path] = result
                    if self.moderate:
                        self.pending[path] |= set(mask)
                    else:
                        self.google_versions[path].update({k: result[k] for k in mask if k in result})
                        for k in mask:
                            if k not in result:
                                self.google_versions[path].pop(k, None)
                return httpx.Response(200, json=result)
            return httpx.Response(200, json=location)
        return httpx.Response(404, json={"error": {"code": 404, "status": "NOT_FOUND"}})


@pytest.fixture
def fake_google():
    fake = FakeGoogle()

    def client(*args, **kwargs):
        return _REAL_CLIENT(*args, transport=httpx.MockTransport(fake), **kwargs)

    with (
        patch("providers.base.httpx.Client", client),
        patch(
            "apps.business_profiles.services._provider",
            lambda account: GoogleBusinessProvider({"client_id": "id", "client_secret": "secret"}),
        ),
    ):
        yield fake


@pytest.fixture
def workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Shop WS", organization=organization)


@pytest.fixture
def other_workspace(db, organization):
    from apps.workspaces.models import Workspace

    return Workspace.objects.create(name="Other WS", organization=organization)


@pytest.fixture
def make_account(db, workspace):
    from apps.social_accounts.models import SocialAccount

    def make(location_id="locations/1", ws=None, name="DROIX Store", **extra):
        fields = {
            "oauth_access_token": "old-token",
            "oauth_refresh_token": "refresh",
            "token_expires_at": timezone.now() + timedelta(hours=1),
            **extra,
        }
        return SocialAccount.objects.create(
            workspace=ws or workspace,
            platform="google_business",
            account_platform_id=location_id,
            account_name=name,
            **fields,
        )

    return make


@pytest.fixture
def member(db, user, organization, workspace):
    from apps.members.models import OrgMembership

    OrgMembership.objects.create(user=user, organization=organization, org_role="member")

    def with_role(role):
        from apps.members.models import WorkspaceMembership

        WorkspaceMembership.objects.update_or_create(user=user, workspace=workspace, defaults={"workspace_role": role})
        return user

    return with_role
