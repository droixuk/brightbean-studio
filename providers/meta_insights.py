"""Helpers shared by Meta-backed providers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from .exceptions import APIError

logger = logging.getLogger(__name__)

META_PERMISSION_ERROR_CODES = {10, 190, 200}
META_PERMISSION_ERROR_MARKERS = (
    "access token",
    "authorization",
    "authorized",
    "insufficient",
    "oauth",
    "permission",
    "permissions",
    "scope",
)


def parse_insights_response(data: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    periods: dict[str, str] = {}
    for entry in data.get("data", []):
        name = entry.get("name", "")
        if not name:
            continue
        period = entry.get("period", "")
        if periods.get(name) == "lifetime" and period != "lifetime":
            continue
        if "total_value" in entry:
            value = entry.get("total_value", {}).get("value", 0)
        else:
            value = entry.get("values", [{}])[0].get("value", 0)
        if name not in values or period == "lifetime":
            values[name] = value
            periods[name] = period
            continue
    return values


def is_meta_permission_error(exc: APIError) -> bool:
    """Return true for Meta auth/scope errors that should trigger reconnect handling."""
    error = exc.raw_response.get("error") if isinstance(exc.raw_response, dict) else None
    error = error if isinstance(error, dict) else {}
    code = error.get("code")
    message = " ".join(
        str(value)
        for value in (
            error.get("message"),
            error.get("type"),
            error.get("error_user_msg"),
            exc,
        )
        if value
    ).lower()

    if code in META_PERMISSION_ERROR_CODES:
        return True
    if exc.status_code == 403:
        return True
    return any(marker in message for marker in META_PERMISSION_ERROR_MARKERS)


def fetch_insights_safe(
    request: Callable[..., Any],
    *,
    platform: str,
    endpoint: str,
    access_token: str,
    metrics: list[str],
    base_params: dict[str, Any] | None = None,
    metric_params: dict[str, dict[str, Any]] | None = None,
    endpoint_type: str = "insights",
    require_success: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Isolate invalid metrics, optionally requiring a successful insights response."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    first_error: APIError | None = None
    successful_response = False
    for metric in metrics:
        params = {**(base_params or {}), **(metric_params or {}).get(metric, {}), "metric": metric}
        try:
            resp = request("GET", endpoint, access_token=access_token, params=params)
        except APIError as exc:
            if is_meta_permission_error(exc):
                raise
            first_error = first_error or exc
            errors[metric] = str(exc)
            logger.warning(
                "Skipping unsupported %s %s metric %s at %s: %s",
                platform,
                endpoint_type,
                metric,
                endpoint,
                exc,
            )
            continue
        successful_response = True
        values.update(parse_insights_response(resp.json()))
    if require_success and not successful_response and first_error is not None:
        raise first_error
    return values, errors


# ---------------------------------------------------------------------------
# Channel insights (``apps.analytics.channel_sync``)
# ---------------------------------------------------------------------------


def parse_demographic_breakdown(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of one ``follower_demographics`` breakdown, as ``{"key", "label", "value"}``.

    Instagram and Threads answer ``metric=follower_demographics&breakdown=X``
    in the same shape::

        {"data": [{"name": "follower_demographics",
                   "total_value": {"breakdowns": [{"dimension_keys": ["country"],
                                                   "results": [{"dimension_values": ["GB"],
                                                                "value": 120}]}]}}]}

    The label is the raw key; the sync relabels (country names, genders).
    Largest first. An account under the 100-follower floor gets an empty list.
    """
    rows: dict[str, float] = {}
    for entry in data.get("data") or []:
        for breakdown in (entry.get("total_value") or {}).get("breakdowns") or []:
            for result in breakdown.get("results") or []:
                values = result.get("dimension_values") or []
                key = ", ".join(str(v) for v in values if v not in (None, ""))
                if not key:
                    continue
                try:
                    rows[key] = rows.get(key, 0) + float(result.get("value") or 0)
                except (TypeError, ValueError):
                    continue
    out: list[dict[str, Any]] = [
        {"key": key, "label": key, "value": int(v) if float(v).is_integer() else v} for key, v in rows.items()
    ]
    out.sort(key=lambda row: row["value"], reverse=True)
    return out


def fetch_demographics(
    request: Callable[..., Any],
    *,
    endpoint: str,
    access_token: str,
    base_params: dict[str, Any],
    breakdowns: tuple[str, ...] = ("age", "gender", "country", "city"),
) -> dict[str, Any]:
    """One request per breakdown (Meta allows one at a time), partial results kept.

    Returns ``{"age": [...], "gender": [...], ...}`` for the breakdowns that
    answered. Raises the first error only when every breakdown failed, so a
    city breakdown Meta refuses cannot throw away age and gender.
    """
    out: dict[str, Any] = {}
    first_error: APIError | None = None
    for breakdown in breakdowns:
        try:
            resp = request("GET", endpoint, access_token=access_token, params={**base_params, "breakdown": breakdown})
        except APIError as exc:
            first_error = first_error or exc
            logger.info("Meta follower_demographics breakdown %s unavailable at %s: %s", breakdown, endpoint, exc)
            continue
        out[breakdown] = parse_demographic_breakdown(resp.json())
    if not out and first_error is not None:
        raise first_error
    return out
