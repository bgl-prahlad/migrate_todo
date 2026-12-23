"""Shared destination exceptions and capability models."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from migrate_todo.config import redact_secrets


class DestinationError(RuntimeError):
    """Base error raised for destination API failures (always secret-redacted)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.ambiguous = ambiguous


class DestinationAuthError(DestinationError):
    """Raised when destination credentials are rejected or lack required scope."""


class McpCapabilities(BaseModel):
    """Observed capabilities from live MCP `tools/list` schema discovery."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str
    protocol_version: str | None = None
    tool_names: list[str] = Field(default_factory=list)
    supports_delete_task: bool = False
    supports_delete_task_list: bool = False
    create_task_fields: list[str] = Field(default_factory=list)
    has_recurrence_rule: bool = False
    has_scheduled_date: bool = False
    has_scheduled_time: bool = False
    has_deadline_date: bool = False
    has_parent_task_id: bool = False
    recurrence_rule_schema: dict[str, Any] = Field(default_factory=dict)
    raw_create_task_schema: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
