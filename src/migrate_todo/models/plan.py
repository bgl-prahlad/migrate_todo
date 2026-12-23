"""Versioned offline migration plan models (dry-run output before any destination writes)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

PlanBackend = Literal["rest", "mcp", "hybrid"]
TargetApi = Literal["rest", "mcp"]
PlanAction = Literal["create", "skip_excluded", "skip_manual_action"]


class PlannedSubtask(BaseModel):
    """Planned single-level Google Tasks subtask mapped from a Graph `checklistItem`."""

    model_config = ConfigDict(extra="forbid")

    source_list_id: str
    source_parent_task_id: str
    source_checklist_item_id: str
    title: str
    title_truncated: bool = False
    completed: bool = False
    action: PlanAction = "create"
    warnings: list[str] = Field(default_factory=list)


class PlannedTask(BaseModel):
    """Planned top-level Google Task mapped from a Graph `todoTask`."""

    model_config = ConfigDict(extra="forbid")

    source_list_id: str
    source_task_id: str
    title: str
    notes: str = ""
    note_hash_sha256: str = Field(min_length=64, max_length=64)
    target_api: TargetApi = "rest"
    due_rfc3339: str | None = None
    due_local_date: str | None = None
    scheduled_date: str | None = None
    scheduled_time: str | None = None
    time_zone: str | None = None
    starred: bool = False
    mcp_recurrence_rule: dict[str, Any] | None = None
    checklist_folded_into_notes: bool = False
    status: Literal["needsAction", "completed"] = "needsAction"
    recurrence_classification: Literal[
        "none",
        "unverified",
        "native_verified",
        "approximated_with_consent",
        "unsupported",
    ] = "none"
    recurrence_summary: str | None = None
    action: PlanAction = "create"
    skip_reason: str | None = None
    warnings: list[str] = Field(default_factory=list)
    subtasks: list[PlannedSubtask] = Field(default_factory=list)


class PlannedList(BaseModel):
    """Planned Google Tasks list mapped from a Graph `todoTaskList`."""

    model_config = ConfigDict(extra="forbid")

    source_list_id: str
    display_name: str
    wellknown_list_name: str | None = None
    is_shared: bool | None = None
    action: PlanAction = "create"
    skip_reason: str | None = None
    tasks: list[PlannedTask] = Field(default_factory=list)


class PlanSummary(BaseModel):
    """Aggregate counts stored in the migration plan (no task bodies)."""

    model_config = ConfigDict(extra="forbid")

    lists_to_create: int = 0
    lists_excluded: int = 0
    tasks_to_create: int = 0
    tasks_via_rest: int = 0
    tasks_via_mcp: int = 0
    tasks_excluded: int = 0
    tasks_manual_action: int = 0
    subtasks_to_create: int = 0
    subtasks_folded_into_notes: int = 0
    subtasks_manual_action: int = 0
    recurring_tasks_native_mcp: int = 0
    recurring_tasks_held: int = 0
    completed_tasks_planned: int = 0
    warnings_count: int = 0


class MigrationPlan(BaseModel):
    """Deterministic, dry-run migration plan consumed by `import`, `verify`, and `resume`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str
    tool_version: str
    created_at_utc: datetime
    backup_manifest_sha256: str = Field(min_length=64, max_length=64)
    source_account_id_hash: str
    backend: PlanBackend = "rest"
    include_completed: bool = False
    append_metadata: bool = False
    tag_completed_done_date: bool = False
    fold_completed_checklists: bool = False
    default_timezone: str | None = None
    selected_list_ids: list[str] | None = None
    lists: list[PlannedList] = Field(default_factory=list)
    summary: PlanSummary = Field(default_factory=PlanSummary)
    notes: list[str] = Field(default_factory=list)
