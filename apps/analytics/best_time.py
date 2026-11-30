"""Best time to post for a channel (OWNED BY: channel-tabs slice).

Contract used by the channel page's Overview (schedule shading) and Audience
tab:

    best_time_grid(account) -> dict | None
        {"tz": "<IANA tz>", "source": "platform" | "own_posts",
         "grid": [[float 0..1] * 24] * 7}   # weekday 0 = Monday, normalised
    None when there is not enough data.

Stub until the channel-tabs slice implements it.
"""

from __future__ import annotations


def best_time_grid(account) -> dict | None:
    return None
