"""Fetch channel insights now, in this process (no worker needed).

manage.py sync_channel_insights                       # every covered account
manage.py sync_channel_insights --platform youtube    # one platform
manage.py sync_channel_insights --account <uuid>      # one account
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from apps.analytics.channel_sync import SUPPORTED_PLATFORMS, sync_channel_insights
from apps.analytics.tasks import channel_insight_accounts


class Command(BaseCommand):
    help = "Fetch platform-side channel insights (profile extras, demographics, ...) now."

    def add_arguments(self, parser):
        parser.add_argument("--account", help="UUID of one SocialAccount.")
        parser.add_argument("--platform", choices=SUPPORTED_PLATFORMS, help="Only accounts on this platform.")

    def handle(self, *args, **opts):
        accounts = channel_insight_accounts(opts["platform"])
        if opts["account"]:
            accounts = accounts.filter(id=opts["account"])
            if not accounts.exists():
                raise CommandError(
                    f"No connected account {opts['account']!r} on a platform with channel insights "
                    "(or its analytics is switched off in AnalyticsPlatformConfig)."
                )
        cache: dict = {}
        count = 0
        for account in accounts:
            count += 1
            self.stdout.write(f"{account.account_name} ({account.platform}, {account.pk})")
            for kind, outcome in sync_channel_insights(account, cache=cache).items():
                style = self.style.SUCCESS if outcome == "ok" else self.style.WARNING
                self.stdout.write(style(f"  {kind}: {outcome}"))
        self.stdout.write(self.style.SUCCESS(f"Synced {count} account(s)."))
