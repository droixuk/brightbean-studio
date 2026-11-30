"""Pure hours, special-hours and bank-holiday logic."""

from datetime import date

import pytest

from apps.business_profiles import hours
from apps.business_profiles.holidays import england_and_wales_bank_holidays, upcoming_bank_holidays

REGULAR = {
    "periods": [
        {"openDay": "MONDAY", "openTime": {"hours": 9}, "closeDay": "MONDAY", "closeTime": {"hours": 17}},
        {"openDay": "SATURDAY", "openTime": {"hours": 10}, "closeDay": "SATURDAY", "closeTime": {"hours": 13}},
        {"openDay": "SATURDAY", "openTime": {"hours": 14}, "closeDay": "SATURDAY", "closeTime": {"hours": 16}},
    ]
}
TODAY = date(2026, 11, 30)


def _days(**open_days):
    return [{"day": d, "closed": d not in open_days, "ranges": open_days.get(d, [])} for d in hours.DAYS]


class TestRegularHours:
    def test_round_trip(self):
        days = hours.parse_regular_hours(REGULAR)
        assert days[0] == {
            "day": "MONDAY",
            "label": "Monday",
            "closed": False,
            "ranges": [{"open": "09:00", "close": "17:00"}],
        }
        assert days[1]["closed"] is True
        assert [r["open"] for r in days[5]["ranges"]] == ["10:00", "14:00"]
        assert hours.build_regular_hours(days) == REGULAR

    def test_overnight_range_closes_next_day_and_24h(self):
        built = hours.build_regular_hours(
            _days(FRIDAY=[{"open": "22:00", "close": "02:30"}], SUNDAY=[{"open": "00:00", "close": "24:00"}])
        )
        assert built["periods"] == [
            {
                "openDay": "FRIDAY",
                "openTime": {"hours": 22},
                "closeDay": "SATURDAY",
                "closeTime": {"hours": 2, "minutes": 30},
            },
            {"openDay": "SUNDAY", "openTime": {}, "closeDay": "SUNDAY", "closeTime": {"hours": 24}},
        ]

    def test_sunday_overnight_wraps_to_monday(self):
        built = hours.build_regular_hours(_days(SUNDAY=[{"open": "20:00", "close": "01:00"}]))
        assert built["periods"][0]["closeDay"] == "MONDAY"

    @pytest.mark.parametrize(
        "ranges",
        [
            [{"open": "9am", "close": "17:00"}],
            [{"open": "09:00", "close": ""}],
            [{"open": "09:00", "close": "13:00"}, {"open": "12:00", "close": "15:00"}],
            [{"open": "25:00", "close": "26:00"}],
            [{"open": "09:00", "close": "09:00"}],
        ],
    )
    def test_invalid_ranges(self, ranges):
        with pytest.raises(hours.HoursError):
            hours.build_regular_hours(_days(MONDAY=ranges))

    def test_malformed_payload(self):
        with pytest.raises(hours.HoursError):
            hours.build_regular_hours("nope")  # type: ignore[arg-type]
        with pytest.raises(hours.HoursError):
            hours.build_regular_hours([{"day": "FUNDAY"}])


class TestMoreHours:
    def test_build_drops_empty_and_validates_types(self):
        entries = [
            {"hoursTypeId": "DELIVERY", "days": _days(MONDAY=[{"open": "11:00", "close": "14:00"}])},
            {"hoursTypeId": "BRUNCH", "days": _days()},
        ]
        assert hours.build_more_hours(entries, {"DELIVERY", "BRUNCH"}) == [
            {
                "hoursTypeId": "DELIVERY",
                "periods": [
                    {"openDay": "MONDAY", "openTime": {"hours": 11}, "closeDay": "MONDAY", "closeTime": {"hours": 14}}
                ],
            }
        ]
        with pytest.raises(hours.HoursError):
            hours.build_more_hours(entries, {"BRUNCH"})


class TestSpecialHours:
    def test_closed_custom_normal_and_remove(self):
        existing = {
            "specialHourPeriods": [
                {"startDate": {"year": 2026, "month": 12, "day": 31}, "closed": True},
                {"startDate": {"year": 2027, "month": 1, "day": 2}, "closed": True},
                # In the past: dropped.
                {"startDate": {"year": 2026, "month": 1, "day": 1}, "closed": True},
            ]
        }
        entries = [
            {"date": "2026-12-25", "mode": "closed"},
            {
                "date": "2026-12-24",
                "mode": "custom",
                "ranges": [{"open": "09:00", "close": "12:00"}, {"open": "13:00", "close": "15:00"}],
            },
            # 28 Dec 2026 is a Monday: "normal" writes Monday's regular hours.
            {"date": "2026-12-28", "mode": "normal"},
            # 29 Dec is a Tuesday, closed normally: "normal" confirms the closure.
            {"date": "2026-12-29", "mode": "normal"},
            {"date": "2027-01-02", "mode": "remove"},
        ]
        result = hours.build_special_hours(existing, entries, REGULAR, today=TODAY)
        assert result["specialHourPeriods"] == [
            {
                "startDate": {"year": 2026, "month": 12, "day": 24},
                "openTime": {"hours": 9},
                "endDate": {"year": 2026, "month": 12, "day": 24},
                "closeTime": {"hours": 12},
            },
            {
                "startDate": {"year": 2026, "month": 12, "day": 24},
                "openTime": {"hours": 13},
                "endDate": {"year": 2026, "month": 12, "day": 24},
                "closeTime": {"hours": 15},
            },
            {"startDate": {"year": 2026, "month": 12, "day": 25}, "closed": True},
            {
                "startDate": {"year": 2026, "month": 12, "day": 28},
                "openTime": {"hours": 9},
                "endDate": {"year": 2026, "month": 12, "day": 28},
                "closeTime": {"hours": 17},
            },
            {"startDate": {"year": 2026, "month": 12, "day": 29}, "closed": True},
            {"startDate": {"year": 2026, "month": 12, "day": 31}, "closed": True},
        ]

    def test_overnight_special_hours_end_next_day(self):
        result = hours.build_special_hours(
            None,
            [{"date": "2026-12-31", "mode": "custom", "ranges": [{"open": "20:00", "close": "02:00"}]}],
            REGULAR,
            today=TODAY,
        )
        assert result["specialHourPeriods"][0]["endDate"] == {"year": 2027, "month": 1, "day": 1}

    def test_requires_regular_hours(self):
        with pytest.raises(hours.HoursError, match="regular"):
            hours.build_special_hours(None, [{"date": "2026-12-25", "mode": "closed"}], {"periods": []}, today=TODAY)

    @pytest.mark.parametrize(
        "entries",
        [
            [{"date": "2026-01-01", "mode": "closed"}],
            [{"date": "2026-12-25", "mode": "closed"}, {"date": "2026-12-25", "mode": "normal"}],
            [{"date": "2026-12-25", "mode": "sometimes"}],
            [{"date": "25/12/2026", "mode": "closed"}],
            [{"date": "2026-12-25", "mode": "custom", "ranges": []}],
            ["2026-12-25"],
        ],
    )
    def test_invalid_entries(self, entries):
        with pytest.raises(hours.HoursError):
            hours.build_special_hours(None, entries, REGULAR, today=TODAY)

    def test_parse_special_hours(self):
        parsed = hours.parse_special_hours(
            {
                "specialHourPeriods": [
                    {
                        "startDate": {"year": 2026, "month": 12, "day": 24},
                        "openTime": {"hours": 13},
                        "closeTime": {"hours": 15},
                    },
                    {
                        "startDate": {"year": 2026, "month": 12, "day": 24},
                        "openTime": {"hours": 9},
                        "closeTime": {"hours": 12},
                    },
                    {"startDate": {"year": 2026, "month": 12, "day": 25}, "closed": True},
                ]
            }
        )
        assert hours.summarize_ranges(parsed[date(2026, 12, 24)]) == "09:00-12:00, 13:00-15:00"
        assert hours.summarize_ranges(parsed[date(2026, 12, 25)]) == "Closed"


class TestLongClosureWarning:
    def _closed(self, *days):
        return {"specialHourPeriods": [{"startDate": hours.google_date(d), "closed": True} for d in days]}

    def test_six_days_is_fine(self):
        special = self._closed(*(date(2026, 12, d) for d in range(24, 30)))
        assert hours.closed_runs(special) == []
        assert hours.long_closure_warnings(special) == []

    def test_seven_consecutive_days_warn(self):
        special = self._closed(*(date(2026, 12, d) for d in range(24, 31)), date(2027, 1, 5))
        assert hours.closed_runs(special) == [(date(2026, 12, 24), date(2026, 12, 30))]
        [warning] = hours.long_closure_warnings(special)
        assert "7 days" in warning and "temporarily closed" in warning

    def test_run_across_year_end(self):
        special = self._closed(*(date(2026, 12, d) for d in range(28, 32)), *(date(2027, 1, d) for d in range(1, 4)))
        assert hours.closed_runs(special) == [(date(2026, 12, 28), date(2027, 1, 3))]

    def test_open_days_break_the_run(self):
        special = self._closed(*(date(2026, 12, d) for d in (20, 21, 22, 24, 25, 26, 27)))
        assert hours.closed_runs(special) == []


class TestBankHolidays:
    def test_2026_england_and_wales(self):
        days = dict(england_and_wales_bank_holidays(2026))
        assert days[date(2026, 4, 3)] == "Good Friday"
        assert days[date(2026, 4, 6)] == "Easter Monday"
        assert days[date(2026, 5, 4)] == "Early May bank holiday"
        assert days[date(2026, 5, 25)] == "Spring bank holiday"
        assert days[date(2026, 8, 31)] == "Summer bank holiday"
        # Boxing Day 2026 is a Saturday: substitute on Monday 28th.
        assert days[date(2026, 12, 28)] == "Boxing Day (substitute day)"

    def test_christmas_on_saturday_substitutes_monday_and_tuesday(self):
        days = dict(england_and_wales_bank_holidays(2027))
        assert days[date(2027, 12, 27)] == "Christmas Day (substitute day)"
        assert days[date(2027, 12, 28)] == "Boxing Day (substitute day)"

    def test_new_year_on_saturday(self):
        days = dict(england_and_wales_bank_holidays(2028))
        assert days[date(2028, 1, 3)] == "New Year's Day (substitute day)"

    def test_upcoming_window(self):
        upcoming = upcoming_bank_holidays(TODAY)
        dates = [h["date"] for h in upcoming]
        assert dates == sorted(dates)
        assert dates[0] == date(2026, 12, 25)
        assert all(TODAY <= d <= date(2027, 11, 30) for d in dates)
        assert date(2027, 3, 26) in dates  # Good Friday 2027
