"""The Reputation settings form: lists typed one per line (or separated by commas)."""

import re

from django import forms
from django.utils import timezone

from providers.reddit import MAX_WATCHED_SUBREDDITS, clean_domain_name, clean_subreddit_name

from .models import CHECK_INTERVAL_CHOICES, BrandMonitor

MAX_KEYWORDS = 20
MAX_DOMAINS = 10
MAX_IGNORED_AUTHORS = 30
_REDDIT_USERNAME = re.compile(r"^[A-Za-z0-9_-]{3,20}$")


def _entries(raw: str) -> list[str]:
    return [part.strip() for part in re.split(r"[\n,]+", raw or "") if part.strip()]


def _unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for value in values:
        if value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out


class BrandMonitorForm(forms.Form):
    keywords = forms.CharField(required=False, widget=forms.Textarea)
    domains = forms.CharField(required=False, widget=forms.Textarea)
    subreddits = forms.CharField(required=False, widget=forms.Textarea)
    ignored_authors = forms.CharField(required=False, widget=forms.Textarea)
    check_interval_hours = forms.TypedChoiceField(choices=CHECK_INTERVAL_CHOICES, coerce=int)
    is_enabled = forms.BooleanField(required=False)

    def clean_keywords(self):
        keywords = _unique(
            [" ".join(entry.replace('"', "").split()) for entry in _entries(self.cleaned_data["keywords"])]
        )
        for keyword in keywords:
            if not 2 <= len(keyword) <= 60:
                raise forms.ValidationError(f"“{keyword}” must be between 2 and 60 characters.")
        if len(keywords) > MAX_KEYWORDS:
            raise forms.ValidationError(f"At most {MAX_KEYWORDS} keywords.")
        return keywords

    def clean_domains(self):
        domains = []
        for entry in _entries(self.cleaned_data["domains"]):
            domain = clean_domain_name(entry)
            if not domain:
                raise forms.ValidationError(f"“{entry}” is not a domain name. Write it like example.com.")
            domains.append(domain)
        domains = _unique(domains)
        if len(domains) > MAX_DOMAINS:
            raise forms.ValidationError(f"At most {MAX_DOMAINS} domains.")
        return domains

    def clean_subreddits(self):
        names = []
        for entry in _entries(self.cleaned_data["subreddits"]):
            name = clean_subreddit_name(entry)
            if not name or name.lower().startswith("u_"):
                raise forms.ValidationError(f"“{entry}” is not a subreddit name. Write it like r/example.")
            names.append(name)
        names = _unique(names)
        if len(names) > MAX_WATCHED_SUBREDDITS:
            raise forms.ValidationError(f"At most {MAX_WATCHED_SUBREDDITS} subreddits.")
        return names

    def clean_ignored_authors(self):
        authors = []
        for entry in _entries(self.cleaned_data["ignored_authors"]):
            name = re.sub(r"^/?u/", "", entry, flags=re.IGNORECASE)
            if not _REDDIT_USERNAME.match(name):
                raise forms.ValidationError(f"“{entry}” is not a Reddit username. Write it like u/example.")
            authors.append(name)
        authors = _unique(authors)
        if len(authors) > MAX_IGNORED_AUTHORS:
            raise forms.ValidationError(f"At most {MAX_IGNORED_AUTHORS} accounts.")
        return authors

    @classmethod
    def initial_for(cls, monitor: BrandMonitor) -> dict:
        return {
            "keywords": "\n".join(monitor.keywords),
            "domains": "\n".join(monitor.domains),
            "subreddits": "\n".join(f"r/{name}" for name in monitor.subreddits),
            "ignored_authors": "\n".join(f"u/{name}" for name in monitor.ignored_authors),
            "check_interval_hours": monitor.check_interval_hours,
            "is_enabled": monitor.is_enabled,
        }

    def save(self, monitor: BrandMonitor) -> BrandMonitor:
        data = self.cleaned_data
        new_terms = {term.lower() for term in [*data["keywords"], *data["domains"]]} - {
            term.lower() for term in monitor.terms
        }
        monitor.keywords = data["keywords"]
        monitor.domains = data["domains"]
        monitor.subreddits = data["subreddits"]
        monitor.ignored_authors = data["ignored_authors"]
        monitor.check_interval_hours = data["check_interval_hours"]
        monitor.is_enabled = data["is_enabled"]
        if new_terms:
            # A new term brings a backlog with its first check: collect it
            # without notifying anyone, read the watched subreddits' last day
            # again for it, and do not wait for the next scheduled check.
            monitor.baseline_pending = True
            monitor.comments_read_until = None
            monitor.check_requested_at = timezone.now()
        monitor.save()
        return monitor
