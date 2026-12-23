"""Property-based tests using Hypothesis for timezone safety, recurrence, and redaction."""

from __future__ import annotations

from datetime import date, time

from hypothesis import given
from hypothesis import strategies as st

from migrate_todo.config import redact_secrets
from migrate_todo.transform.mapping import KNOWN_PATTERN_TYPES, parse_recurrence
from migrate_todo.transform.timezones import WINDOWS_TO_IANA, parse_ms_datetime


@given(
    tz_name=st.sampled_from(sorted(WINDOWS_TO_IANA.keys())),
    local_day=st.dates(min_value=date(2000, 1, 1), max_value=date(2035, 12, 31)),
    local_clock=st.times(),
)
def test_naive_graph_datetime_never_shifts_local_date(
    tz_name: str,
    local_day: date,
    local_clock: time,
) -> None:
    iso = f"{local_day.isoformat()}T{local_clock.strftime('%H:%M:%S')}.0000000"
    parsed = parse_ms_datetime({"dateTime": iso, "timeZone": tz_name})
    assert parsed is not None
    assert parsed.local_date == local_day
    assert parsed.tz_warning is None


@given(
    pattern_type=st.text(min_size=1, max_size=30),
    interval=st.integers(min_value=1, max_value=365),
    extra_key=st.text(min_size=1, max_size=15).filter(
        lambda k: k
        not in {
            "type",
            "interval",
            "daysOfWeek",
            "dayOfMonth",
            "month",
            "index",
            "firstDayOfWeek",
        }
    ),
)
def test_parse_recurrence_never_drops_unknown_fields_or_marks_verified(
    pattern_type: str,
    interval: int,
    extra_key: str,
) -> None:
    raw = {
        "pattern": {"type": pattern_type, "interval": interval, extra_key: "val"},
        "range": {"type": "noEnd", "startDate": "2026-01-01"},
    }
    rec = parse_recurrence(raw)
    assert rec is not None
    assert rec.raw == raw
    assert rec.classification != "native_verified"
    if pattern_type not in KNOWN_PATTERN_TYPES:
        assert rec.classification == "unsupported"
    assert rec.unknown_fields["pattern"][extra_key] == "val"


@given(
    secret=st.text(
        alphabet=st.characters(
            whitelist_categories=("Lu", "Ll", "Nd"),
            min_codepoint=48,
            max_codepoint=122,
        ),
        min_size=12,
        max_size=64,
    )
)
def test_redact_secrets_always_scrubs_bearer_token(secret: str) -> None:
    line = f"Authorization: Bearer {secret} failed"
    redacted = redact_secrets(line)
    assert secret not in redacted
    assert "[REDACTED]" in redacted
