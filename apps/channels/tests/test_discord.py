"""A Discord channel on the channel page: a webhook, so no figures and no @handle."""

from apps.channels import services
from apps.social_accounts.models import SocialAccount

GUILD = "290926792226357250"
CHANNEL = "345626669224982402"
WEBHOOK = f"{GUILD}:{CHANNEL}:347114750880120863:" + "t" * 68


def _discord(make_account, **extra):
    return make_account(
        "discord",
        account_platform_id=CHANNEL,
        account_name="#announcements",
        account_handle="Acme Community",
        oauth_access_token=WEBHOOK,
        **extra,
    )


def test_the_profile_link_opens_the_channel():
    account = SocialAccount(platform="discord", oauth_access_token=WEBHOOK)
    assert services.profile_url(account) == f"https://discord.com/channels/{GUILD}/{CHANNEL}"


def test_no_profile_link_without_a_usable_webhook():
    assert services.profile_url(SocialAccount(platform="discord", oauth_access_token="")) == ""


def test_the_page_shows_the_server_and_only_the_tabs_that_apply(client, member, make_account, page_url):
    client.force_login(member("manager"))
    body = client.get(page_url(_discord(make_account))).content.decode()

    assert "#announcements" in body
    assert "Acme Community" in body
    assert "@Acme Community" not in body
    assert f"https://discord.com/channels/{GUILD}/{CHANNEL}" in body
    assert "?tab=analytics" not in body and "?tab=audience" not in body


def test_no_followers_card_for_a_channel_that_has_none(client, member, make_account, action_url):
    """A Followers card would wait for a total Discord never sends."""
    client.force_login(member("viewer"))
    body = client.get(action_url("kpis", _discord(make_account))).content.decode()

    assert 'data-kpi="followers"' not in body
    assert "No total received yet" not in body
    assert "report views or reactions" in body
