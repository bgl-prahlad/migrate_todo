"""Unit tests for timezone parsing, HTML conversion, recurrence, and task normalization."""

from __future__ import annotations

from datetime import date

from migrate_todo.config import GOOGLE_TASKS_MAX_NOTES_CHARS, GOOGLE_TASKS_MAX_TITLE_CHARS
from migrate_todo.transform.mapping import (
    html_to_plain_text,
    normalize_task,
    parse_recurrence,
)
from migrate_todo.transform.timezones import parse_ms_datetime, resolve_timezone


def test_resolve_timezone_windows_and_iana_and_unknown() -> None:
    assert resolve_timezone("India Standard Time") == ("Asia/Kolkata", None)
    assert resolve_timezone("Eastern Standard Time") == ("America/New_York", None)
    assert resolve_timezone("Europe/Paris") == ("Europe/Paris", None)
    assert resolve_timezone(None) == (None, "missing_timezone")
    tz, warn = resolve_timezone("Mars Standard Time")
    assert tz is None
    assert warn == "unrecognized_timezone:Mars Standard Time"


def test_parse_ms_datetime_preserves_local_date_without_shifting() -> None:
    due_ist = parse_ms_datetime(
        {"dateTime": "2026-12-05T00:00:00.0000000", "timeZone": "India Standard Time"}
    )
    assert due_ist is not None
    assert due_ist.local_date == date(2026, 12, 5)
    assert due_ist.has_explicit_time is False
    assert due_ist.iana_tz == "Asia/Kolkata"

    reminder = parse_ms_datetime(
        {"dateTime": "2026-03-08T02:30:00.0000000", "timeZone": "Eastern Standard Time"}
    )
    assert reminder is not None
    assert reminder.local_date == date(2026, 3, 8)
    assert reminder.local_time == "02:30:00"
    assert reminder.has_explicit_time is True

    utc_with_offset = parse_ms_datetime(
        {"dateTime": "2026-12-05T20:00:00.0000000Z", "timeZone": "India Standard Time"}
    )
    assert utc_with_offset is not None
    # 20:00 UTC == 01:30 next day in Asia/Kolkata
    assert utc_with_offset.local_date == date(2026, 12, 6)
    assert utc_with_offset.local_time == "01:30:00"


def test_html_to_plain_text_tracks_formatting_loss() -> None:
    plain, flags = html_to_plain_text(
        "<p>See <strong>doc</strong> <a href=\"https://example.test\">here</a></p>"
        "<ul><li>One</li><li>Two</li></ul><style>body{color:red}</style>"
    )
    assert "See doc here (https://example.test)" in plain
    assert "- One" in plain
    assert "- Two" in plain
    assert "color:red" not in plain
    assert "html_formatting_strong" in flags
    assert "html_link_flattened" in flags
    assert "html_list_flattened" in flags
    assert "dropped_html_style" in flags


def test_parse_recurrence_preserves_unknown_fields_and_classifies_conservatively() -> None:
    known = parse_recurrence(
        {
            "pattern": {"type": "weekly", "interval": 1, "daysOfWeek": ["monday"]},
            "range": {"type": "noEnd", "startDate": "2026-12-21"},
        }
    )
    assert known is not None
    assert known.classification == "unverified"
    assert known.unknown_fields == {}

    unknown = parse_recurrence(
        {
            "pattern": {"type": "afterCompletion", "interval": 7, "newFlag": True},
            "range": {"type": "futureRange", "startDate": "2026-12-21"},
            "extraRoot": "keep",
        }
    )
    assert unknown is not None
    assert unknown.classification == "unsupported"
    assert unknown.unknown_fields == {"extraRoot": "keep", "pattern": {"newFlag": True}}


def test_normalize_task_flags_oversized_fields_and_preserves_unknown_keys() -> None:
    raw = {
        "id": "t-long",
        "title": "A" * (GOOGLE_TASKS_MAX_TITLE_CHARS + 5),
        "body": {"contentType": "text", "content": "B" * (GOOGLE_TASKS_MAX_NOTES_CHARS + 10)},
        "brandNewApiField": {"k": "v"},
    }
    task = normalize_task(raw, list_id="l1")
    assert task.title_exceeds_google_limit is True
    assert task.body_exceeds_google_limit is True
    assert task.unknown_fields == {"brandNewApiField": {"k": "v"}}
    assert len(task.raw_sha256) == 64
    assert len(task.body_hash_sha256) == 64
