"""Unit tests for Milestone C recurrence probe runner and CLI safety guards."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from migrate_todo.cli import app
from migrate_todo.destinations.base import McpCapabilities
from migrate_todo.destinations.google_mcp import GOOGLE_MCP_PUBLIC_URL
from migrate_todo.probe.recurrence_probe import (
    PROBE_LIST_PREFIX,
    ProbeReport,
    cleanup_probe_report,
    run_dry_run_probe,
    run_schema_only_probe,
    run_synthetic_write_probe,
)


class _FakeProbeMcpClient:
    def __init__(self, caps: McpCapabilities) -> None:
        self.endpoint = caps.endpoint
        self._caps = caps
        self.calls: list[tuple[str, Any]] = []
        self._seq = 0

    def probe_capabilities(self) -> McpCapabilities:
        self.calls.append(("probe_capabilities", None))
        return self._caps

    def create_task_list(self, title: str) -> dict[str, Any]:
        self.calls.append(("create_task_list", title))
        return {"id": "probe-list-1", "title": title}

    def create_task(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        tid = f"task-{self._seq}"
        self.calls.append(("create_task", arguments))
        return {"id": tid, "title": arguments["title"]}

    def get_task(self, task_id: str, task_list_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("get_task", task_id))
        return {"id": task_id, "taskListId": task_list_id, "status": "NEEDS_ACTION"}

    def complete_task(self, task_id: str, task_list_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("complete_task", task_id))
        return {"id": task_id, "status": "COMPLETED"}

    def list_tasks(self, task_list_id: str) -> dict[str, Any]:
        self.calls.append(("list_tasks", task_list_id))
        return {"tasks": [{"id": "rolled-over-task"}]}

    def delete_task(self, task_id: str, task_list_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("delete_task", task_id))
        return {"deleted": True}

    def delete_task_list(self, task_list_id: str) -> dict[str, Any]:
        self.calls.append(("delete_task_list", task_list_id))
        return {"deleted": True}


def _sample_caps() -> McpCapabilities:
    return McpCapabilities(
        endpoint=GOOGLE_MCP_PUBLIC_URL,
        protocol_version="2025-03-26",
        tool_names=["create_task", "create_task_list", "delete_task", "delete_task_list"],
        supports_delete_task=True,
        supports_delete_task_list=True,
        create_task_fields=[
            "description",
            "parentTaskId",
            "recurrenceRule",
            "scheduledDate",
            "scheduledTime",
            "taskListId",
            "title",
        ],
        has_recurrence_rule=True,
        has_scheduled_date=True,
        has_scheduled_time=True,
        has_deadline_date=False,
        has_parent_task_id=True,
        recurrence_rule_schema={
            "type": "object",
            "properties": {
                "weeklySchedule": {"type": "object", "properties": {"daysOfWeek": {}}},
                "monthlySchedule": {
                    "type": "object",
                    "properties": {
                        "dayOfMonth": {"type": "integer"},
                        "monthlyDayOfWeek": {"type": "object"},
                    },
                },
            },
        },
    )


def test_dry_run_probe_covers_all_spec_scenarios_without_network() -> None:
    report = run_dry_run_probe(
        GOOGLE_MCP_PUBLIC_URL,
        now_fn=lambda: datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC),
    )
    ids = {s.scenario_id for s in report.scenarios}
    assert "weekly_fixed_weekday" in ids
    assert "monthly_fixed_date" in ids
    assert "every_n_days_scheduled" in ids
    assert "after_completion" in ids
    assert "ending_count" in ids
    assert "ending_date" in ids
    assert "overdue_completed_late" in ids
    assert "recurring_with_notes" in ids
    assert "recurring_with_subtask" in ids
    assert "reminder_tz_dst" in ids
    assert "relative_monthly_second_wed" in ids
    assert "completed_with_metadata_only" in ids
    assert "completed_with_due_title_tag" in ids
    assert "completed_with_done_title_tag" in ids
    assert all(s.status == "planned_dry_run" for s in report.scenarios)


def test_schema_only_probe_performs_zero_writes_and_flags_missing_keys() -> None:
    fake = _FakeProbeMcpClient(_sample_caps())
    report = run_schema_only_probe(fake)  # type: ignore[arg-type]
    assert [c[0] for c in fake.calls] == ["probe_capabilities"]
    by_id = {s.scenario_id: s for s in report.scenarios}
    assert by_id["weekly_fixed_weekday"].status == "planned_dry_run"
    assert by_id["after_completion"].classification == "unsupported"
    assert by_id["every_n_days_scheduled"].classification == "unsupported"
    assert by_id["ending_count"].classification == "unsupported"


def test_synthetic_write_probe_and_safe_cleanup(tmp_path: Path) -> None:
    fake = _FakeProbeMcpClient(_sample_caps())
    run_dir, report = run_synthetic_write_probe(
        fake,  # type: ignore[arg-type]
        output_dir=tmp_path,
        run_completion_check=True,
        allow_in_repo=True,
        now_fn=lambda: datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC),
    )
    assert report.probe_list_id == "probe-list-1"
    assert report.probe_list_title is not None
    assert report.probe_list_title.startswith(PROBE_LIST_PREFIX)
    assert (run_dir / "probe_report.json").is_file()
    md = (run_dir / "probe_report.md").read_text(encoding="utf-8")
    assert "Manual Verification Checklist" in md
    assert "Android app matches expected behavior" in md

    # Subtask created for recurring_with_subtask
    subtask_res = next(s for s in report.scenarios if s.scenario_id == "recurring_with_subtask")
    assert subtask_res.created_subtask_id is not None
    assert subtask_res.status == "completed_pending_ui"

    # Cleanup deletes ONLY recorded synthetic IDs
    cleanup_res = cleanup_probe_report(fake, run_dir / "probe_report.json")  # type: ignore[arg-type]
    assert cleanup_res.list_deleted is True
    assert set(cleanup_res.deleted_task_ids) == set(report.created_task_ids)

    # Guard refuses deleting a non-synthetic list title
    tampered = tmp_path / "tampered.json"
    bad_report = ProbeReport.model_validate_json(
        (run_dir / "probe_report.json").read_text(encoding="utf-8")
    )
    bad_report.probe_list_title = "Personal Tasks"
    tampered.write_text(json.dumps(bad_report.model_dump(mode="json")), encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to delete list"):
        cleanup_probe_report(fake, tampered)  # type: ignore[arg-type]


def test_cli_probe_google_safety_guards() -> None:
    runner = CliRunner()

    res_dry = runner.invoke(app, ["probe-google", "--dry-run"])
    assert res_dry.exit_code == 0
    assert "Dry-run only" in res_dry.stdout

    res_no_confirm = runner.invoke(app, ["probe-google", "--synthetic-only"])
    assert res_no_confirm.exit_code == 2

    res_no_cleanup_confirm = runner.invoke(app, ["probe-google", "--cleanup"])
    assert res_no_cleanup_confirm.exit_code == 2

    res_conflict = runner.invoke(app, ["probe-google", "--dry-run", "--schema-only"])
    assert res_conflict.exit_code == 2
