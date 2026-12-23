"""Unit tests for Google Tasks MCP recurrence translation and UTF-16 length counting."""

from __future__ import annotations

from datetime import date

import pytest

from migrate_todo.transform.mapping import parse_recurrence
from migrate_todo.transform.mcp_recurrence import translate_recurrence_to_mcp, utf16_len


def test_utf16_len_counts_non_bmp_emojis_as_two() -> None:
    assert utf16_len("abc") == 3
    assert utf16_len("🧾") == 2
    assert utf16_len("Bill 🧾") == 7


def test_translates_all_verified_patterns_and_ranges() -> None:
    daily = parse_recurrence(
        {
            "pattern": {"type": "daily", "interval": 3},
            "range": {"type": "noEnd", "startDate": "2026-12-25"},
        }
    )
    assert daily is not None
    rule, cls, sched, warns = translate_recurrence_to_mcp(daily, date(2026, 12, 25))
    assert cls == "native_verified"
    assert rule == {"interval": 3, "dailySchedule": {}}
    assert sched == "2026-12-25"
    assert warns == []

    weekly = parse_recurrence(
        {
            "pattern": {"type": "weekly", "interval": 2, "daysOfWeek": ["monday", "wednesday"]},
            "range": {"type": "numbered", "startDate": "2026-12-28", "numberOfOccurrences": 5},
        }
    )
    assert weekly is not None
    rule, cls, sched, warns = translate_recurrence_to_mcp(weekly, date(2026, 12, 28))
    assert cls == "native_verified"
    assert rule == {
        "interval": 2,
        "weeklySchedule": {"daysOfWeek": ["MONDAY", "WEDNESDAY"]},
        "countLimit": 5,
    }
    assert sched == "2026-12-28"
    assert warns == []

    abs_monthly = parse_recurrence(
        {
            "pattern": {"type": "absoluteMonthly", "interval": 1, "dayOfMonth": 15},
            "range": {"type": "endDate", "startDate": "2027-01-15", "endDate": "2027-06-15"},
        }
    )
    assert abs_monthly is not None
    rule, cls, sched, _ = translate_recurrence_to_mcp(abs_monthly, None)
    assert cls == "native_verified"
    assert rule == {"monthlySchedule": {"dayOfMonth": 15}, "endDate": "2027-06-15"}
    assert sched == "2027-01-15"

    yearly = parse_recurrence(
        {
            "pattern": {"type": "absoluteYearly", "interval": 1, "month": 12, "dayOfMonth": 25},
            "range": {"type": "noEnd", "startDate": "2026-12-25"},
        }
    )
    assert yearly is not None
    rule, cls, _, _ = translate_recurrence_to_mcp(yearly, date(2026, 12, 25))
    assert cls == "native_verified"
    assert rule == {"yearlySchedule": {}}


@pytest.mark.parametrize(
    ("week_index", "expected_num"),
    [("first", 1), ("second", 2), ("third", 3), ("fourth", 4), ("last", -1)],
)
def test_translates_relative_monthly_week_numbers(week_index: str, expected_num: int) -> None:
    rec = parse_recurrence(
        {
            "pattern": {
                "type": "relativeMonthly",
                "interval": 1,
                "index": week_index,
                "daysOfWeek": ["wednesday"],
            },
            "range": {"type": "noEnd", "startDate": "2026-12-09"},
        }
    )
    assert rec is not None
    rule, cls, _, _ = translate_recurrence_to_mcp(rec, date(2026, 12, 9))
    assert cls == "native_verified"
    assert rule == {
        "monthlySchedule": {
            "monthlyDayOfWeek": {"dayOfWeek": "WEDNESDAY", "weekNumber": expected_num}
        }
    }


def test_marks_relative_yearly_and_unknown_patterns_unsupported() -> None:
    rel_yearly = parse_recurrence(
        {
            "pattern": {
                "type": "relativeYearly",
                "interval": 1,
                "month": 11,
                "index": "first",
                "daysOfWeek": ["monday"],
            },
            "range": {"type": "noEnd", "startDate": "2026-11-02"},
        }
    )
    assert rel_yearly is not None
    rule, cls, _, warns = translate_recurrence_to_mcp(rel_yearly, date(2026, 11, 2))
    assert rule is None
    assert cls == "unsupported"
    assert any("unsupported_recurrence_pattern:relativeYearly" in w for w in warns)


def test_flags_weekday_mismatch_and_missing_anchor_date() -> None:
    rec = parse_recurrence(
        {
            "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
            "range": {"type": "noEnd"},
        }
    )
    assert rec is not None
    rule, cls, _, warns = translate_recurrence_to_mcp(rec, None)
    assert rule is None
    assert cls == "unsupported"
    assert "missing_scheduled_date_for_recurrence" in warns

    # 2026-12-25 is Friday, schedule is Monday -> emits mismatch warning
    rule2, cls2, sched2, warns2 = translate_recurrence_to_mcp(rec, date(2026, 12, 25))
    assert cls2 == "native_verified"
    assert rule2 == {"weeklySchedule": {"daysOfWeek": ["MONDAY"]}}
    assert sched2 == "2026-12-25"
    assert "scheduled_date_weekday_differs_from_weekly_schedule" in warns2
