"""Translate Microsoft Graph `patternedRecurrence` into verified Google Tasks MCP rules."""

from __future__ import annotations

from datetime import date
from typing import Any

from migrate_todo.models.normalized import NormalizedRecurrence, RecurrenceClassification

# Verified live against https://tasksmcp.googleapis.com/mcp/v1 (Milestone C probe):
_DAY_MAP: dict[str, str] = {
    "monday": "MONDAY",
    "tuesday": "TUESDAY",
    "wednesday": "WEDNESDAY",
    "thursday": "THURSDAY",
    "friday": "FRIDAY",
    "saturday": "SATURDAY",
    "sunday": "SUNDAY",
}

_WEEK_INDEX_MAP: dict[str, int] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "last": -1,
}

_PY_WEEKDAY_TO_MCP: dict[int, str] = {
    0: "MONDAY",
    1: "TUESDAY",
    2: "WEDNESDAY",
    3: "THURSDAY",
    4: "FRIDAY",
    5: "SATURDAY",
    6: "SUNDAY",
}


def utf16_len(text: str) -> int:
    """Return length in UTF-16 code units (matches Google Tasks MCP BMP/emoji limits)."""
    return len(text.encode("utf-16-le")) // 2


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def format_recurrence_summary(rec: NormalizedRecurrence) -> str:
    """Human-readable summary of a source Microsoft To Do recurrence rule."""
    interval = rec.interval if rec.interval and rec.interval > 0 else 1
    parts = [f"pattern={rec.pattern_type or 'unknown'}", f"interval={interval}"]
    if rec.days_of_week:
        parts.append(f"days={','.join(rec.days_of_week)}")
    if rec.day_of_month is not None:
        parts.append(f"dayOfMonth={rec.day_of_month}")
    if rec.week_index:
        parts.append(f"weekIndex={rec.week_index}")
    if rec.month is not None:
        parts.append(f"month={rec.month}")
    parts.append(f"range={rec.range_type or 'unknown'}")
    if rec.range_end_date:
        parts.append(f"endDate={rec.range_end_date}")
    if rec.number_of_occurrences is not None:
        parts.append(f"count={rec.number_of_occurrences}")
    return ", ".join(parts)


def translate_recurrence_to_mcp(
    rec: NormalizedRecurrence,
    due_local_date: date | None,
) -> tuple[dict[str, Any] | None, RecurrenceClassification, str | None, list[str]]:
    """Convert a Graph `NormalizedRecurrence` into a Google Tasks MCP `RecurrenceRule`.

    Returns `(rule_dict_or_none, classification, scheduled_date_iso, warnings)`.
    Any unsupported pattern, invalid field, or missing anchor date returns
    `(None, "unsupported", None, warnings)` — never silently downgraded.
    """
    warnings: list[str] = []
    if rec.unknown_fields:
        warnings.append("source_recurrence_has_unknown_fields")

    anchor = due_local_date or _parse_iso_date(rec.range_start_date)
    if anchor is None:
        warnings.append("missing_scheduled_date_for_recurrence")
        return None, "unsupported", None, warnings

    interval = rec.interval if rec.interval is not None else 1
    if interval < 1:
        warnings.append(f"invalid_recurrence_interval:{interval}")
        return None, "unsupported", None, warnings

    rule: dict[str, Any] = {}
    if interval > 1:
        rule["interval"] = interval

    ptype = rec.pattern_type
    if ptype == "daily":
        rule["dailySchedule"] = {}
    elif ptype == "weekly":
        if not rec.days_of_week:
            warnings.append("weekly_recurrence_missing_days_of_week")
            return None, "unsupported", None, warnings
        mapped_days: list[str] = []
        for day in rec.days_of_week:
            mcp_day = _DAY_MAP.get(day.lower())
            if mcp_day is None:
                warnings.append(f"unknown_day_of_week:{day}")
                return None, "unsupported", None, warnings
            if mcp_day not in mapped_days:
                mapped_days.append(mcp_day)
        rule["weeklySchedule"] = {"daysOfWeek": mapped_days}
        if _PY_WEEKDAY_TO_MCP[anchor.weekday()] not in mapped_days:
            warnings.append("scheduled_date_weekday_differs_from_weekly_schedule")
    elif ptype == "absoluteMonthly":
        dom = rec.day_of_month
        if dom is None or not (1 <= dom <= 31 or dom == -1):
            warnings.append(f"invalid_day_of_month:{dom}")
            return None, "unsupported", None, warnings
        rule["monthlySchedule"] = {"dayOfMonth": dom}
    elif ptype == "relativeMonthly":
        if not rec.days_of_week or not rec.week_index:
            warnings.append("relative_monthly_missing_day_or_week_index")
            return None, "unsupported", None, warnings
        week_num = _WEEK_INDEX_MAP.get(rec.week_index.lower())
        if week_num is None:
            warnings.append(f"unknown_week_index:{rec.week_index}")
            return None, "unsupported", None, warnings
        mcp_day = _DAY_MAP.get(rec.days_of_week[0].lower())
        if mcp_day is None:
            warnings.append(f"unknown_day_of_week:{rec.days_of_week[0]}")
            return None, "unsupported", None, warnings
        if len(rec.days_of_week) > 1:
            warnings.append("relative_monthly_multiple_days_uses_first")
        rule["monthlySchedule"] = {
            "monthlyDayOfWeek": {"dayOfWeek": mcp_day, "weekNumber": week_num}
        }
    elif ptype == "absoluteYearly":
        rule["yearlySchedule"] = {}
        if rec.month is not None and rec.month != anchor.month:
            warnings.append("yearly_month_differs_from_scheduled_date")
        if rec.day_of_month is not None and rec.day_of_month != anchor.day:
            warnings.append("yearly_day_differs_from_scheduled_date")
    else:
        # `relativeYearly` and any unknown/future pattern have no exact MCP equivalent.
        warnings.append(f"unsupported_recurrence_pattern:{ptype}")
        return None, "unsupported", None, warnings

    rtype = rec.range_type or "noEnd"
    if rtype == "noEnd":
        pass
    elif rtype == "endDate":
        end_dt = _parse_iso_date(rec.range_end_date)
        if end_dt is None:
            warnings.append(f"invalid_recurrence_end_date:{rec.range_end_date}")
            return None, "unsupported", None, warnings
        rule["endDate"] = end_dt.isoformat()
    elif rtype == "numbered":
        count = rec.number_of_occurrences
        if count is None or count < 1:
            warnings.append(f"invalid_recurrence_count:{count}")
            return None, "unsupported", None, warnings
        rule["countLimit"] = count
    else:
        warnings.append(f"unsupported_recurrence_range:{rtype}")
        return None, "unsupported", None, warnings

    return rule, "native_verified", anchor.isoformat(), warnings
