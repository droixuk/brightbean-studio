"""UK (England and Wales) bank holidays for the holiday-hours editor.

``apps.calendar.holidays`` serves the calendar overlay from a fixed
month/day dataset, which cannot express movable bank holidays (Easter, the
May and August Mondays) or substitute days. The rules are computed here
instead; the calendar dataset's UK-labelled entries are merged in so anything
added there shows up too.
"""

from __future__ import annotations

from datetime import date, timedelta

from dateutil.easter import easter
from dateutil.relativedelta import MO, relativedelta


def _first_monday(year: int, month: int) -> date:
    return date(year, month, 1) + relativedelta(weekday=MO(1))


def _last_monday(year: int, month: int) -> date:
    return date(year, month, 1) + relativedelta(day=31, weekday=MO(-1))


def _next_weekday(day: date, taken: set[date]) -> date:
    while day.weekday() >= 5 or day in taken:
        day += timedelta(days=1)
    return day


def england_and_wales_bank_holidays(year: int) -> list[tuple[date, str]]:
    """The year's bank holidays as ``(date, name)``, substitute days included.

    The actual Christmas, Boxing and New Year's Day are always listed, even on
    a weekend, because businesses decide their hours for those days too; a
    weekend one also gets its weekday "(substitute day)".
    """
    holidays: list[tuple[date, str]] = []
    new_year = date(year, 1, 1)
    holidays.append((new_year, "New Year's Day"))
    if new_year.weekday() >= 5:
        holidays.append((_next_weekday(new_year, set()), "New Year's Day (substitute day)"))

    easter_sunday = easter(year)
    holidays.append((easter_sunday - timedelta(days=2), "Good Friday"))
    holidays.append((easter_sunday + timedelta(days=1), "Easter Monday"))
    holidays.append((_first_monday(year, 5), "Early May bank holiday"))
    holidays.append((_last_monday(year, 5), "Spring bank holiday"))
    holidays.append((_last_monday(year, 8), "Summer bank holiday"))

    taken: set[date] = set()
    for day, name in ((date(year, 12, 25), "Christmas Day"), (date(year, 12, 26), "Boxing Day")):
        holidays.append((day, name))
        observed = _next_weekday(day, taken)
        taken.add(observed)
        if observed != day:
            holidays.append((observed, f"{name} (substitute day)"))
    return sorted(holidays)


def upcoming_bank_holidays(today: date | None = None, *, days: int = 365) -> list[dict]:
    """Bank holidays from ``today`` for the next ``days`` days, as ``{date, name}``."""
    today = today or date.today()
    end = today + timedelta(days=days)
    found: dict[date, str] = {}
    for year in range(today.year, end.year + 1):
        for day, name in england_and_wales_bank_holidays(year):
            if today <= day <= end:
                found.setdefault(day, name)

    try:
        from apps.calendar.holidays import get_holidays_for_range

        for iso, entries in get_holidays_for_range(today, end).items():
            for entry in entries:
                if entry.get("type") == "holiday" and "(UK)" in entry.get("name", ""):
                    found.setdefault(date.fromisoformat(iso), entry["name"].replace(" (UK)", ""))
    except Exception:  # The overlay dataset is a nice-to-have here.
        pass

    return [{"date": day, "name": name} for day, name in sorted(found.items())]
