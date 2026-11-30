"""Fixtures: a workspace, members by role, channels and posts."""

from __future__ import annotations

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def workspace(db, organization):
    return Workspace.objects.create(name="Shop WS", organization=organization, timezone="Europe/London")


@pytest.fixture
def other_workspace(db, organization):
    return Workspace.objects.create(name="Other WS", organization=organization)


@pytest.fixture
def member(db, organization, workspace):
    """``member("editor")`` -> a logged-in-able user with that workspace role."""
    counter = {"n": 0}

    def make(role, ws=None):
        counter["n"] += 1
        user = User.objects.create_user(
            email=f"{role}{counter['n']}@example.com",
            password="pw",
            name=role.title(),
            tos_accepted_at=timezone.now(),
        )
        OrgMembership.objects.create(user=user, organization=organization, org_role="member")
        WorkspaceMembership.objects.create(user=user, workspace=ws or workspace, workspace_role=role)
        return user

    return make


@pytest.fixture
def make_account(db, workspace):
    counter = {"n": 0}

    def make(platform="instagram", ws=None, **extra):
        counter["n"] += 1
        fields = {
            "account_platform_id": f"acct-{counter['n']}",
            "account_name": f"Channel {counter['n']}",
            "account_handle": f"channel{counter['n']}",
            **extra,
        }
        return SocialAccount.objects.create(workspace=ws or workspace, platform=platform, **fields)

    return make


@pytest.fixture
def account(make_account):
    return make_account()


@pytest.fixture
def make_pp(db):
    def make(account, status=PlatformPost.Status.SCHEDULED, scheduled_at=None, caption="Hello", **extra):
        post = Post.objects.create(workspace=account.workspace, caption=caption, scheduled_at=scheduled_at)
        return PlatformPost.objects.create(
            post=post, social_account=account, status=status, scheduled_at=scheduled_at, **extra
        )

    return make


@pytest.fixture
def page_url():
    def url(account, **params):
        base = reverse("channels:detail", kwargs={"workspace_id": account.workspace_id, "account_id": account.pk})
        if params:
            from urllib.parse import urlencode

            return f"{base}?{urlencode(params)}"
        return base

    return url


@pytest.fixture
def action_url():
    def url(name, account):
        return reverse(f"channels:{name}", kwargs={"workspace_id": account.workspace_id, "account_id": account.pk})

    return url
