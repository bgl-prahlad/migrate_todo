"""Typed, versioned normalized records derived from lossless raw Graph payloads."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from migrate_todo.models.raw import RawExportError

RecurrenceClassification = Literal[
    "unverified",
    "native_verified",
    "approximated_with_consent",
    "unsupported",
]


class DateTimeWithZoneNormalized(BaseModel):
    """Source date-time preserving raw values, timezone resolution, and local calendar date."""

    model_config = ConfigDict(extra="forbid")

    raw_date_time: str
    raw_time_zone: str | None = None
    iana_tz: str | None = None
    local_date: date | None = None
    local_time: str | None = None
    has_explicit_time: bool = False
    tz_warning: str | None = None


class NormalizedRecurrence(BaseModel):
    """Recurrence rule preserving raw Graph JSON and classification state."""

    model_config = ConfigDict(extra="forbid")

    raw: dict[str, Any]
    pattern_type: str | None = None
    interval: int | None = None
    days_of_week: list[str] = Field(default_factory=list)
    day_of_month: int | None = None
    month: int | None = None
    week_index: str | None = None
    first_day_of_week: str | None = None
    range_type: str | None = None
    range_start_date: str | None = None
    range_end_date: str | None = None
    number_of_occurrences: int | None = None
    unknown_fields: dict[str, Any] = Field(default_factory=dict)
    classification: RecurrenceClassification = "unverified"
    notes: list[str] = Field(default_factory=list)


class NormalizedChecklistItem(BaseModel):
    """Normalized Microsoft To Do checklist item (potential subtask)."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    display_name: str
    is_checked: bool = False
    created_at_utc: str | None = None
    checked_at_utc: str | None = None
    unknown_fields: dict[str, Any] = Field(default_factory=dict)


class NormalizedLinkedResource(BaseModel):
    """Normalized Microsoft Graph linkedResource metadata."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    external_id: str | None = None
    application_name: str | None = None
    display_name: str | None = None
    web_url: str | None = None
    unknown_fields: dict[str, Any] = Field(default_factory=dict)


class NormalizedAttachmentMeta(BaseModel):
    """Normalized attachment metadata (file bytes intentionally out of scope for v1)."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    name: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    last_modified_at_utc: str | None = None
    odata_type: str | None = None
    unknown_fields: dict[str, Any] = Field(default_factory=dict)


class NormalizedList(BaseModel):
    """Normalized Microsoft To Do task list (GTD context)."""

    model_config = ConfigDict(extra="forbid")

    source_list_id: str
    display_name: str
    is_owner: bool | None = None
    is_shared: bool | None = None
    wellknown_list_name: str | None = None
    unknown_fields: dict[str, Any] = Field(default_factory=dict)


class NormalizedTask(BaseModel):
    """Normalized Microsoft To Do task preserving source fidelity and unknown fields."""

    model_config = ConfigDict(extra="forbid")

    source_system: Literal["ms_todo"] = "ms_todo"
    source_list_id: str
    source_task_id: str
    raw_sha256: str = Field(min_length=64, max_length=64)

    title: str
    title_char_count: int = Field(ge=0)
    title_exceeds_google_limit: bool = False

    body_raw: str = ""
    body_content_type: str = "text"
    body_plain: str = ""
    body_char_count: int = Field(ge=0)
    body_hash_sha256: str = Field(min_length=64, max_length=64)
    body_loss_flags: list[str] = Field(default_factory=list)
    body_exceeds_google_limit: bool = False

    status: str = "notStarted"
    importance: str | None = None
    categories: list[str] = Field(default_factory=list)

    created_at_utc: str | None = None
    last_modified_at_utc: str | None = None
    body_last_modified_at_utc: str | None = None
    completed_at: DateTimeWithZoneNormalized | None = None

    start_dt: DateTimeWithZoneNormalized | None = None
    due_dt: DateTimeWithZoneNormalized | None = None
    reminder_dt: DateTimeWithZoneNormalized | None = None
    is_reminder_on: bool = False

    has_attachments_flag: bool = False
    recurrence: NormalizedRecurrence | None = None

    checklist_items: list[NormalizedChecklistItem] = Field(default_factory=list)
    linked_resources: list[NormalizedLinkedResource] = Field(default_factory=list)
    attachments_meta: list[NormalizedAttachmentMeta] = Field(default_factory=list)

    unknown_fields: dict[str, Any] = Field(default_factory=dict)


class NormalizedExport(BaseModel):
    """Top-level versioned normalized export written alongside raw backup."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str
    tool_version: str
    exported_at_utc: datetime
    include_completed: bool
    lists: list[NormalizedList] = Field(default_factory=list)
    tasks: list[NormalizedTask] = Field(default_factory=list)
    errors: list[RawExportError] = Field(default_factory=list)
