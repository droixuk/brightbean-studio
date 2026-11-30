"""Pure conversions between Google's hours shapes and the editor's.

The page edits hours as simple per-day lists of ``"HH:MM"`` ranges; Google
stores ``TimePeriod``/``SpecialHourPeriod`` objects with ``TimeOfDay`` and
``Date`` messages that omit zero fields (``{}`` is midnight, ``{"hours": 9}``
is 09:00, ``{"hours": 24}`` is end of day). Everything here is side-effect
free so it can be tested without a database or Google.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

DAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"]
DAY_LABELS = {d: d.title() for d in DAYS}

#: Special hours cover a closure of up to this many consecutive days; a longer
#: one should be a temporary closure (``openInfo.status=CLOSED_TEMPORARILY``).
MAX_SPECIAL_CLOSED_RUN = 6

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


class HoursError(ValueError):
    """Hours the user entered that Google would refuse."""


# ---------------------------------------------------------------------------
# Time and date primitives
# ---------------------------------------------------------------------------


def parse_time(value: str) -> tuple[int, int]:
    """``"09:30"`` -> ``(9, 30)``; ``"24:00"`` is allowed as end of day."""
    match = _TIME_RE.match((value or "").strip())
    if not match:
        raise HoursError(f"'{value}' is not a time (use HH:MM).")
    hours, minutes = int(match.group(1)), int(match.group(2))
    if minutes > 59 or hours > 24 or (hours == 24 and minutes):
        raise HoursError(f"'{value}' is not a valid time.")
    return hours, minutes


def time_of_day(value: str) -> dict:
    """``"09:30"`` -> ``{"hours": 9, "minutes": 30}`` (zeros omitted, as Google does)."""
    hours, minutes = parse_time(value)
    result: dict[str, int] = {}
    if hours:
        result["hours"] = hours
    if minutes:
        result["minutes"] = minutes
    return result


def format_time(tod: dict | None) -> str:
    """``{"hours": 9}`` -> ``"09:00"``."""
    tod = tod or {}
    return f"{int(tod.get('hours', 0)):02d}:{int(tod.get('minutes', 0)):02d}"


def _minutes(value: str) -> int:
    hours, minutes = parse_time(value)
    return hours * 60 + minutes


def google_date(value: date) -> dict:
    return {"year": value.year, "month": value.month, "day": value.day}


def parse_google_date(value: dict | None) -> date | None:
    try:
        return date(int(value["year"]), int(value["month"]), int(value["day"]))  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return None


def parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError as exc:
        raise HoursError(f"'{value}' is not a date (use YYYY-MM-DD).") from exc


def _validate_ranges(ranges: list[dict], label: str, *, allow_overnight: bool) -> list[tuple[str, str]]:
    """Check a day's ranges and return them as ``(open, close)`` strings."""
    clean: list[tuple[str, str]] = []
    if not isinstance(ranges, list):
        raise HoursError(f"{label}: hours were not submitted correctly.")
    for item in ranges:
        if not isinstance(item, dict):
            raise HoursError(f"{label}: hours were not submitted correctly.")
        open_, close = str(item.get("open", "")).strip(), str(item.get("close", "")).strip()
        if not open_ and not close:
            continue
        if not open_ or not close:
            raise HoursError(f"{label}: every range needs an opening and a closing time.")
        start, end = _minutes(open_), _minutes(close)
        if start == 24 * 60:
            raise HoursError(f"{label}: opening time cannot be 24:00.")
        if end <= start and not allow_overnight:
            raise HoursError(f"{label}: closing time must be after opening time ({open_}-{close}).")
        if end == start:
            raise HoursError(f"{label}: a range cannot open and close at the same time.")
        clean.append((open_, close))
    clean.sort(key=lambda r: _minutes(r[0]))
    for (a_open, a_close), (b_open, _b_close) in zip(clean, clean[1:], strict=False):
        a_end = _minutes(a_close) if _minutes(a_close) > _minutes(a_open) else 24 * 60
        if _minutes(b_open) < a_end:
            raise HoursError(f"{label}: ranges overlap ({a_open}-{a_close} and {b_open}-...).")
    return clean


# ---------------------------------------------------------------------------
# Regular hours
# ---------------------------------------------------------------------------


def parse_regular_hours(regular_hours: dict | None) -> list[dict]:
    """Google ``regularHours`` -> editor days ``[{day, closed, ranges}]`` (Monday first)."""
    by_day: dict[str, list[dict]] = {d: [] for d in DAYS}
    for period in (regular_hours or {}).get("periods") or []:
        day = period.get("openDay")
        if day not in by_day:
            continue
        by_day[day].append({"open": format_time(period.get("openTime")), "close": format_time(period.get("closeTime"))})
    days = []
    for day in DAYS:
        ranges = sorted(by_day[day], key=lambda r: r["open"])
        # "Open 24 hours" is 00:00 -> 24:00 on Google.
        days.append({"day": day, "label": DAY_LABELS[day], "closed": not ranges, "ranges": ranges})
    return days


def build_regular_hours(days: list[dict]) -> dict:
    """Editor days -> Google ``regularHours``.

    A range that closes at or before it opens runs overnight and closes on the
    next day, which is how Google expresses it.
    """
    periods: list[dict] = []
    seen: set[str] = set()
    if not isinstance(days, list):
        raise HoursError("Hours were not submitted correctly.")
    for entry in days:
        if not isinstance(entry, dict):
            raise HoursError("Hours were not submitted correctly.")
        day = str(entry.get("day", "")).upper()
        if day not in DAYS:
            raise HoursError(f"Unknown day '{entry.get('day')}'.")
        if day in seen:
            raise HoursError(f"{DAY_LABELS[day]} appears twice.")
        seen.add(day)
        if entry.get("closed"):
            continue
        ranges = _validate_ranges(entry.get("ranges") or [], DAY_LABELS[day], allow_overnight=True)
        for open_, close in ranges:
            close_day = day
            if _minutes(close) <= _minutes(open_):
                close_day = DAYS[(DAYS.index(day) + 1) % 7]
            periods.append(
                {"openDay": day, "openTime": time_of_day(open_), "closeDay": close_day, "closeTime": time_of_day(close)}
            )
    return {"periods": periods}


def ranges_for_weekday(regular_hours: dict | None, weekday: int) -> list[dict]:
    """The regular ranges for ``date.weekday()`` (0 = Monday), as editor ranges."""
    return parse_regular_hours(regular_hours)[weekday]["ranges"]


# ---------------------------------------------------------------------------
# More hours
# ---------------------------------------------------------------------------


def parse_more_hours(more_hours: list[dict] | None) -> list[dict]:
    """Google ``moreHours`` -> ``[{hoursTypeId, days: [...]}]``."""
    return [
        {"hoursTypeId": item.get("hoursTypeId", ""), "days": parse_regular_hours({"periods": item.get("periods")})}
        for item in more_hours or []
        if item.get("hoursTypeId")
    ]


def build_more_hours(entries: list[dict], valid_type_ids: set[str] | None = None) -> list[dict]:
    """Editor more-hours -> Google ``moreHours``; types with no open day are dropped."""
    result: list[dict] = []
    seen: set[str] = set()
    if not isinstance(entries, list):
        raise HoursError("More hours were not submitted correctly.")
    for entry in entries:
        if not isinstance(entry, dict):
            raise HoursError("More hours were not submitted correctly.")
        type_id = str(entry.get("hoursTypeId", "")).strip()
        if not type_id:
            continue
        if valid_type_ids is not None and type_id not in valid_type_ids:
            raise HoursError(f"'{type_id}' is not a valid hours type for this location's categories.")
        if type_id in seen:
            raise HoursError(f"Hours type '{type_id}' appears twice.")
        seen.add(type_id)
        periods = build_regular_hours(entry.get("days") or [])["periods"]
        if periods:
            result.append({"hoursTypeId": type_id, "periods": periods})
    return result


# ---------------------------------------------------------------------------
# Special (holiday) hours
# ---------------------------------------------------------------------------


def parse_special_hours(special_hours: dict | None) -> dict[date, dict]:
    """Google ``specialHours`` -> ``{date: {"closed": bool, "ranges": [...]}}``."""
    result: dict[date, dict] = {}
    for period in (special_hours or {}).get("specialHourPeriods") or []:
        start = parse_google_date(period.get("startDate"))
        if start is None:
            continue
        entry = result.setdefault(start, {"closed": False, "ranges": []})
        if period.get("closed"):
            entry["closed"] = True
            entry["ranges"] = []
        elif not entry["closed"]:
            entry["ranges"].append(
                {"open": format_time(period.get("openTime")), "close": format_time(period.get("closeTime"))}
            )
    for entry in result.values():
        entry["ranges"].sort(key=lambda r: r["open"])
    return result


def special_periods_for(day: date, *, closed: bool, ranges: list[dict]) -> list[dict]:
    """The ``specialHourPeriods`` for one date: a closure, or one period per range."""
    if closed:
        return [{"startDate": google_date(day), "closed": True}]
    clean = _validate_ranges(ranges, day.strftime("%d %b %Y"), allow_overnight=True)
    if not clean:
        raise HoursError(f"{day.strftime('%d %b %Y')}: add opening hours or mark the day closed.")
    periods = []
    for open_, close in clean:
        end_day = day + timedelta(days=1) if _minutes(close) <= _minutes(open_) else day
        periods.append(
            {
                "startDate": google_date(day),
                "openTime": time_of_day(open_),
                "endDate": google_date(end_day),
                "closeTime": time_of_day(close),
            }
        )
    return periods


def build_special_hours(
    existing: dict | None,
    entries: list[dict],
    regular_hours: dict | None,
    *,
    today: date | None = None,
) -> dict:
    """Merge the editor's holiday entries into the location's ``specialHours``.

    Each entry is ``{"date": "YYYY-MM-DD", "mode": ..., "ranges": [...]}`` with
    ``mode`` one of:

    - ``closed`` – closed all day;
    - ``custom`` – open for ``ranges``;
    - ``normal`` – open as usual. Written out explicitly as that weekday's
      regular hours, because an explicit special-hours entry is the only way
      to "confirm" holiday hours on Google;
    - ``remove`` – drop any special hours for the date.

    Dates not mentioned keep whatever Google already has; dates already in the
    past are dropped, since they no longer affect anything shown to customers.
    """
    if not regular_hours or not (regular_hours.get("periods")):
        raise HoursError("Set regular opening hours first: Google requires them before holiday hours.")
    today = today or date.today()

    by_date: dict[date, list[dict]] = {}
    for period in (existing or {}).get("specialHourPeriods") or []:
        start = parse_google_date(period.get("startDate"))
        if start is not None and start >= today:
            by_date.setdefault(start, []).append(period)

    touched: set[date] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise HoursError("Holiday hours were not submitted correctly.")
        day = parse_iso_date(str(entry.get("date", "")))
        if day in touched:
            raise HoursError(f"{day.isoformat()} appears twice.")
        touched.add(day)
        if day < today:
            raise HoursError(f"{day.strftime('%d %b %Y')} is in the past.")
        mode = entry.get("mode")
        if mode == "remove":
            by_date.pop(day, None)
        elif mode == "closed":
            by_date[day] = special_periods_for(day, closed=True, ranges=[])
        elif mode == "custom":
            by_date[day] = special_periods_for(day, closed=False, ranges=entry.get("ranges") or [])
        elif mode == "normal":
            ranges = ranges_for_weekday(regular_hours, day.weekday())
            by_date[day] = special_periods_for(day, closed=not ranges, ranges=ranges)
        else:
            raise HoursError(f"{day.isoformat()}: choose Closed, Custom hours or Normal hours.")

    periods = [p for day in sorted(by_date) for p in by_date[day]]
    return {"specialHourPeriods": periods}


def closed_runs(special_hours: dict | None, *, min_length: int = MAX_SPECIAL_CLOSED_RUN + 1) -> list[tuple[date, date]]:
    """Runs of at least ``min_length`` consecutive all-day closures, as ``(first, last)``."""
    closed_days = sorted(day for day, entry in parse_special_hours(special_hours).items() if entry["closed"])
    runs: list[tuple[date, date]] = []
    start = prev = None
    for day in closed_days:
        if prev is not None and day == prev + timedelta(days=1):
            prev = day
            continue
        if start is not None and prev is not None and (prev - start).days + 1 >= min_length:
            runs.append((start, prev))
        start = prev = day
    if start is not None and prev is not None and (prev - start).days + 1 >= min_length:
        runs.append((start, prev))
    return runs


def long_closure_warnings(special_hours: dict | None) -> list[str]:
    """Human warnings for closures that should be a temporary closure instead."""
    return [
        (
            f"Closed {(last - first).days + 1} days in a row ({first.strftime('%d %b')} to "
            f"{last.strftime('%d %b %Y')}). Google special hours cover closures of up to "
            f"{MAX_SPECIAL_CLOSED_RUN} days; for longer, mark the business temporarily closed "
            "under Hours > Open status instead."
        )
        for first, last in closed_runs(special_hours)
    ]


def summarize_ranges(entry: dict[str, Any] | None) -> str:
    """``{"closed": False, "ranges": [...]}`` -> ``"09:00-17:00, 18:00-22:00"``."""
    if not entry:
        return ""
    if entry.get("closed"):
        return "Closed"
    return ", ".join(f"{r['open']}-{r['close']}" for r in entry.get("ranges") or []) or "Closed"
