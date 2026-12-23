"""Windows/IANA timezone resolution and date-shift-safe Microsoft Graph parsing."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from migrate_todo.models.normalized import DateTimeWithZoneNormalized

# Common Windows timezone IDs returned by Microsoft Graph -> IANA identifiers.
WINDOWS_TO_IANA: dict[str, str] = {
    "UTC": "UTC",
    "Etc/UTC": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "India Standard Time": "Asia/Kolkata",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Kathmandu",
    "Pakistan Standard Time": "Asia/Karachi",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Arabian Standard Time": "Asia/Dubai",
    "Arab Standard Time": "Asia/Riyadh",
    "Iran Standard Time": "Asia/Tehran",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Singapore Standard Time": "Asia/Singapore",
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "E. Australia Standard Time": "Australia/Brisbane",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "W. Australia Standard Time": "Australia/Perth",
    "New Zealand Standard Time": "Pacific/Auckland",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Central European Standard Time": "Europe/Warsaw",
    "Romance Standard Time": "Europe/Paris",
    "E. Europe Standard Time": "Europe/Chisinau",
    "FLE Standard Time": "Europe/Kyiv",
    "GTB Standard Time": "Europe/Bucharest",
    "Russian Standard Time": "Europe/Moscow",
    "Turkey Standard Time": "Europe/Istanbul",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Africa Standard Time": "Africa/Johannesburg",
    "Egypt Standard Time": "Africa/Cairo",
    "Eastern Standard Time": "America/New_York",
    "US Eastern Standard Time": "America/Indiana/Indianapolis",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix",
    "Pacific Standard Time": "America/Los_Angeles",
    "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Atlantic Standard Time": "America/Halifax",
    "Newfoundland Standard Time": "America/St_Johns",
    "E. South America Standard Time": "America/Sao_Paulo",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "SA Pacific Standard Time": "America/Bogota",
    "Central Standard Time (Mexico)": "America/Mexico_City",
}

_FRACTIONAL_SECONDS_RE = re.compile(r"(\.\d{1,9})(?=(Z|[+-]\d{2}:\d{2})?$)")


def resolve_timezone(raw_tz: str | None) -> tuple[str | None, str | None]:
    """Resolve a Microsoft Graph Windows or IANA timezone string to an IANA name.

    Returns (iana_tz, warning). Never silently falls back to local system timezone.
    """
    if not raw_tz or not raw_tz.strip():
        return None, "missing_timezone"
    candidate = raw_tz.strip()
    mapped = WINDOWS_TO_IANA.get(candidate, candidate)
    try:
        ZoneInfo(mapped)
    except (ZoneInfoNotFoundError, ValueError):
        return None, f"unrecognized_timezone:{candidate}"
    return mapped, None


def _normalize_iso_fraction(value: str) -> str:
    """Truncate 7-digit Graph fractional ticks (.0000000) to Python microseconds (6 digits)."""

    def _trim(match: re.Match[str]) -> str:
        frac = match.group(1)[1:]
        return "." + frac[:6].ljust(6, "0")

    return _FRACTIONAL_SECONDS_RE.sub(_trim, value)


def parse_ms_datetime(raw: dict[str, Any] | None) -> DateTimeWithZoneNormalized | None:
    """Parse a Graph `dateTimeTimeZone` object without shifting local calendar dates.

    Microsoft Graph returns `{ "dateTime": "2026-12-20T00:00:00.0000000", "timeZone": "UTC" }`
    or a local zone. We preserve the local date as represented in `raw_date_time`
    (with offset applied only when an explicit offset differs from `iana_tz`).
    """
    if not raw or not isinstance(raw, dict):
        return None
    raw_dt = raw.get("dateTime")
    if not isinstance(raw_dt, str) or not raw_dt.strip():
        return None
    raw_dt = raw_dt.strip()
    raw_tz = raw.get("timeZone") if isinstance(raw.get("timeZone"), str) else None

    iana_tz, tz_warning = resolve_timezone(raw_tz)

    normalized_iso = _normalize_iso_fraction(raw_dt)
    if normalized_iso.endswith("Z"):
        normalized_iso = normalized_iso[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(normalized_iso)
    except ValueError:
        return DateTimeWithZoneNormalized(
            raw_date_time=raw_dt,
            raw_time_zone=raw_tz,
            iana_tz=iana_tz,
            local_date=None,
            local_time=None,
            has_explicit_time=False,
            tz_warning=tz_warning or "unparseable_datetime",
        )

    # If the string carried an explicit offset AND we know the target IANA zone,
    # convert into the target zone; otherwise treat the naive components as already
    # expressed in `raw_time_zone` (Microsoft Graph contract).
    if parsed.tzinfo is not None and iana_tz is not None:
        local_dt = parsed.astimezone(ZoneInfo(iana_tz))
    else:
        local_dt = parsed

    has_explicit_time = (
        local_dt.hour != 0
        or local_dt.minute != 0
        or local_dt.second != 0
        or local_dt.microsecond != 0
    )
    local_time_str = local_dt.strftime("%H:%M:%S") if has_explicit_time else None

    return DateTimeWithZoneNormalized(
        raw_date_time=raw_dt,
        raw_time_zone=raw_tz,
        iana_tz=iana_tz,
        local_date=local_dt.date(),
        local_time=local_time_str,
        has_explicit_time=has_explicit_time,
        tz_warning=tz_warning,
    )
