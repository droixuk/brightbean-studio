"""Deciding whether a piece of text mentions a brand, and how to ask Reddit for it."""

from __future__ import annotations

import re
from functools import lru_cache

# Reddit refuses a search longer than 512 characters.
MAX_QUERY_LENGTH = 400


@lru_cache(maxsize=256)
def _keyword_pattern(keyword: str) -> re.Pattern:
    # Whole words only: "acme" is in "Acme's" and "acme.com" but not in
    # "acmeology" or in the username "acme_dave".
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(keyword)}(?![A-Za-z0-9_])", re.IGNORECASE)


@lru_cache(maxsize=256)
def _domain_pattern(domain: str) -> re.Pattern:
    # The domain itself or a subdomain of it ("shop.acme.com"), and nothing
    # that merely contains it: not "notacme.com", and not "acme.com" when the
    # domain is "acme.co".
    return re.compile(rf"(?<![A-Za-z0-9-]){re.escape(domain)}(?![A-Za-z0-9-]|\.[A-Za-z0-9])", re.IGNORECASE)


def matched_terms(text: str, keywords: list[str], domains: list[str]) -> list[str]:
    """The keywords and domains that occur in ``text``, in the order given."""
    if not text:
        return []
    found = [keyword for keyword in keywords if keyword and _keyword_pattern(keyword).search(text)]
    found += [domain for domain in domains if domain and _domain_pattern(domain).search(text)]
    return found


def search_queries(terms: list[str]) -> list[str]:
    """Reddit searches covering every term: quoted, joined with OR, split to fit."""
    queries: list[str] = []
    current: list[str] = []
    for term in terms:
        quoted = '"' + term.replace('"', "") + '"'
        candidate = " OR ".join([*current, quoted])
        if current and len(candidate) > MAX_QUERY_LENGTH:
            queries.append(" OR ".join(current))
            current = [quoted]
        else:
            current.append(quoted)
    if current:
        queries.append(" OR ".join(current))
    return queries
