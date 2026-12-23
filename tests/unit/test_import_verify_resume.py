"""Unit tests for idempotent import, ambiguous-create halt, resume, verify, and CLI guards."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from migrate_todo.cli import app
from migrate_todo.destinations.base import DestinationError
from migrate_todo.importer.runner import run_import
from migrate_todo.models.plan import (
    MigrationPlan,
    PlannedList,
    PlannedSubtask,
    PlannedTask,
)
from migrate_todo.models.raw import sha256_bytes
from migrate_todo.reports.reconcile import verify_migration
from migrate_todo.state.store import StateStore


class _FakeRestDest:
    def __init__(self, *, fail_on_create_title: str | None = None, ambiguous: bool = False) -> None:
        self._seq = 0
        self.lists: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, dict[str, Any]]] = {}
        self.fail_on_create_title = fail_on_create_title
        self.ambiguous = ambiguous
        self.create_task_calls = 0
        self.last_list_tasks_kwargs: dict[str, Any] = {}

    def create_task_list(self, title: str) -> dict[str, Any]:
        self._seq += 1
        lid = f"g-list-{self._seq}"
        self.lists[lid] = {"id": lid, "title": title}
        self.tasks[lid] = {}
        return self.lists[lid]

    def create_task(
        self,
        task_list_id: str,
        *,
        title: str,
        notes: str = "",
        due_rfc3339: str | None = None,
        status: str = "needsAction",
        parent_task_id: str | None = None,
    ) -> dict[str, Any]:
        self.create_task_calls += 1
        if self.fail_on_create_title == title:
            self.fail_on_create_title = None
            raise DestinationError("Simulated drop", ambiguous=self.ambiguous)
        self._seq += 1
        tid = f"g-task-{self._seq}"
        obj: dict[str, Any] = {"id": tid, "title": title, "notes": notes, "status": status}
        if due_rfc3339:
            obj["due"] = due_rfc3339
        if parent_task_id:
            obj["parent"] = parent_task_id
        self.tasks[task_list_id][tid] = obj
        return obj

    def list_tasks(
        self,
        task_list_id: str,
        *,
        show_completed: bool = True,
        show_hidden: bool = True,
    ) -> list[dict[str, Any]]:
        self.last_list_tasks_kwargs = {
            "show_completed": show_completed,
            "show_hidden": show_hidden,
        }
        return list(self.tasks.get(task_list_id, {}).values())


def _sample_plan() -> MigrationPlan:
    return MigrationPlan(
        schema_version="1.0",
        tool_version="0.1.0",
        created_at_utc=datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC),
        backup_manifest_sha256="a" * 64,
        source_account_id_hash="acct-1",
        backend="rest",
        lists=[
            PlannedList(
                source_list_id="l1",
                display_name="@Errands",
                action="create",
                tasks=[
                    PlannedTask(
                        source_list_id="l1",
                        source_task_id="t1",
                        title="Buy milk",
                        notes="2 liters",
                        note_hash_sha256=sha256_bytes(b"2 liters"),
                        due_local_date="2026-12-25",
                        due_rfc3339="2026-12-25T00:00:00.000Z",
                        status="needsAction",
                        action="create",
                        subtasks=[
                            PlannedSubtask(
                                source_list_id="l1",
                                source_parent_task_id="t1",
                                source_checklist_item_id="c1",
                                title="Check expiry",
                                completed=True,
                                action="create",
                            )
                        ],
                    ),
                    PlannedTask(
                        source_list_id="l1",
                        source_task_id="t2",
                        title="Recurring task held",
                        notes="",
                        note_hash_sha256=sha256_bytes(b""),
                        recurrence_classification="unverified",
                        action="skip_manual_action",
                        skip_reason="recurrence_unverified",
                    ),
                ],
            )
        ],
    )


def test_import_is_idempotent_and_verifies_with_hidden_and_completed(tmp_path: Path) -> None:
    plan = _sample_plan()
    dest = _FakeRestDest()
    with StateStore(tmp_path / "state.sqlite", allow_in_repo=True) as state:
        first = run_import(
            plan,
            dest,  # type: ignore[arg-type]
            state,
            dest_account_hash="g-acct",
            pacing_seconds=0.0,
        )
        assert first.lists_created == 1
        assert first.tasks_created == 1
        assert first.subtasks_created == 1
        assert first.tasks_skipped_manual_or_excluded == 1
        assert dest.create_task_calls == 2

        # Second run creates ZERO duplicates.
        second = run_import(
            plan,
            dest,  # type: ignore[arg-type]
            state,
            dest_account_hash="g-acct",
            pacing_seconds=0.0,
        )
        assert second.lists_created == 0
        assert second.tasks_created == 0
        assert second.subtasks_created == 0
        assert second.lists_skipped_existing == 1
        assert second.tasks_skipped_existing == 1
        assert second.subtasks_skipped_existing == 1
        assert dest.create_task_calls == 2

        report = verify_migration(plan, dest, state)  # type: ignore[arg-type]
        assert dest.last_list_tasks_kwargs == {"show_completed": True, "show_hidden": True}
        assert report.lists_verified == 1
        assert report.tasks_verified == 1
        assert report.subtasks_verified == 1
        assert report.tasks_skipped_manual_action == 1
        assert report.mismatch_count == 0


def test_ambiguous_create_halts_and_resume_skips_ambiguous_item(tmp_path: Path) -> None:
    plan = _sample_plan()
    dest = _FakeRestDest(fail_on_create_title="Buy milk", ambiguous=True)
    with StateStore(tmp_path / "state.sqlite", allow_in_repo=True) as state:
        first = run_import(
            plan,
            dest,  # type: ignore[arg-type]
            state,
            dest_account_hash="g-acct",
            pacing_seconds=0.0,
        )
        assert first.halted_early is True
        assert first.ambiguous_count == 1
        assert first.ambiguous_source_keys == ["t1"]

        # Resume does NOT blindly re-create the ambiguous task!
        resumed = run_import(
            plan,
            dest,  # type: ignore[arg-type]
            state,
            dest_account_hash="g-acct",
            command="resume",
            pacing_seconds=0.0,
        )
        assert resumed.tasks_created == 0
        assert resumed.ambiguous_count == 1
        assert dest.create_task_calls == 1


def test_cli_import_and_resume_require_confirm_write(tmp_path: Path) -> None:
    runner = CliRunner()
    dummy_plan = tmp_path / "plan.json"
    dummy_state = tmp_path / "state.sqlite"
    res_imp = runner.invoke(
        app, ["import", "--plan", str(dummy_plan), "--state", str(dummy_state)]
    )
    assert res_imp.exit_code == 2
    res_res = runner.invoke(
        app, ["resume", "--plan", str(dummy_plan), "--state", str(dummy_state)]
    )
    assert res_res.exit_code == 2


class _FakeMcpDest:
    def __init__(
        self,
        shared_tasks: dict[str, dict[str, dict[str, Any]]],
        *,
        list_id_map: dict[str, str] | None = None,
        list_title_map: dict[str, str] | None = None,
    ) -> None:
        self._seq = 0
        self.shared_tasks = shared_tasks
        self._mcp_to_rest = list_id_map or {}
        self._title_to_mcp = list_title_map or {}
        self.created_args: list[dict[str, Any]] = []
        self.completed_ids: list[str] = []

    def list_task_lists(self) -> dict[str, Any]:
        return {
            "taskLists": [
                {"id": mcp_id, "title": title} for title, mcp_id in self._title_to_mcp.items()
            ]
        }

    def create_task(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        tid = f"mcp-task-{self._seq}"
        self.created_args.append(arguments)
        mcp_lid = str(arguments["taskListId"])
        if self._mcp_to_rest and mcp_lid not in self._mcp_to_rest:
            raise DestinationError("The task list was not found or has been deleted.")
        rest_lid = self._mcp_to_rest.get(mcp_lid, mcp_lid)
        obj: dict[str, Any] = {
            "id": tid,
            "title": arguments["title"],
            "notes": arguments.get("description", ""),
            "status": "needsAction",
        }
        if "scheduledDate" in arguments:
            obj["due"] = f"{arguments['scheduledDate']}T00:00:00.000Z"
        self.shared_tasks[rest_lid][tid] = obj
        return obj

    def complete_task(self, task_id: str) -> dict[str, Any]:
        self.completed_ids.append(task_id)
        for bucket in self.shared_tasks.values():
            if task_id in bucket:
                bucket[task_id]["status"] = "completed"
        return {"id": task_id, "completed": True}

    def get_task(self, task_id: str) -> dict[str, Any]:
        for bucket in self.shared_tasks.values():
            if task_id in bucket:
                raw = bucket[task_id]
                due = raw.get("due")
                return {
                    "id": task_id,
                    "title": raw["title"],
                    "description": raw.get("notes", ""),
                    "completed": raw.get("status") == "completed",
                    "deleted": False,
                    "scheduledDate": due[:10] if isinstance(due, str) else None,
                }
        raise DestinationError("Not found")


def test_hybrid_import_routes_mcp_and_rest_and_reconciles(tmp_path: Path) -> None:
    plan = MigrationPlan(
        schema_version="1.0",
        tool_version="0.1.0",
        created_at_utc=datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC),
        backup_manifest_sha256="a" * 64,
        source_account_id_hash="acct-1",
        backend="hybrid",
        lists=[
            PlannedList(
                source_list_id="l1",
                display_name="@Routines",
                action="create",
                tasks=[
                    PlannedTask(
                        source_list_id="l1",
                        source_task_id="t-rec",
                        title="Weekly review",
                        notes="[Steps / Checklist]\n[ ] Clear inbox",
                        note_hash_sha256=sha256_bytes(b"[Steps / Checklist]\n[ ] Clear inbox"),
                        target_api="mcp",
                        scheduled_date="2026-12-28",
                        scheduled_time="09:00:00",
                        time_zone="Asia/Kolkata",
                        starred=True,
                        mcp_recurrence_rule={"weeklySchedule": {"daysOfWeek": ["MONDAY"]}},
                        checklist_folded_into_notes=True,
                        recurrence_classification="native_verified",
                        status="needsAction",
                        action="create",
                    ),
                    PlannedTask(
                        source_list_id="l1",
                        source_task_id="t-comp",
                        title="Old bill [done 2026-10-15]",
                        notes="Paid",
                        note_hash_sha256=sha256_bytes(b"Paid"),
                        target_api="rest",
                        due_local_date="2026-10-10",
                        due_rfc3339="2026-10-10T00:00:00.000Z",
                        status="completed",
                        action="create",
                    ),
                ],
            )
        ],
    )
    rest_dest = _FakeRestDest()
    # Simulate Google's real behavior: REST uses a different base64 list ID than MCP's short ID.
    mcp_dest = _FakeMcpDest(
        rest_dest.tasks,
        list_id_map={"mcp-short-1": "g-list-1"},
        list_title_map={"@Routines": "mcp-short-1"},
    )
    with StateStore(tmp_path / "state.sqlite", allow_in_repo=True) as state:
        res = run_import(
            plan,
            rest_dest,  # type: ignore[arg-type]
            state,
            mcp_client=mcp_dest,  # type: ignore[arg-type]
            dest_account_hash="g-acct",
            pacing_seconds=0.0,
        )
        assert res.tasks_created_mcp == 1
        assert res.tasks_created_rest == 1
        assert mcp_dest.created_args[0]["taskListId"] == "mcp-short-1"
        assert mcp_dest.created_args[0]["recurrenceRule"] == {
            "weeklySchedule": {"daysOfWeek": ["MONDAY"]}
        }
        assert mcp_dest.created_args[0]["scheduledTime"] == "09:00:00"
        assert mcp_dest.created_args[0]["timeZone"] == "Asia/Kolkata"
        assert mcp_dest.created_args[0]["starred"] is True

        report = verify_migration(
            plan,
            rest_dest,  # type: ignore[arg-type]
            state,
            mcp_client=mcp_dest,  # type: ignore[arg-type]
        )
        assert report.tasks_verified == 2
        assert report.mismatch_count == 0


def test_verify_mcp_short_id_fallback_and_completed_parent_subtask_rule(tmp_path: Path) -> None:
    plan = MigrationPlan(
        schema_version="1.0",
        tool_version="0.1.0",
        created_at_utc=datetime(2026, 12, 23, 0, 0, 0, tzinfo=UTC),
        backup_manifest_sha256="a" * 64,
        source_account_id_hash="acct-1",
        backend="hybrid",
        lists=[
            PlannedList(
                source_list_id="l1",
                display_name="@DoneList",
                action="create",
                tasks=[
                    PlannedTask(
                        source_list_id="l1",
                        source_task_id="t-mcp",
                        title="Recurring",
                        notes="Check weekly",
                        note_hash_sha256=sha256_bytes(b"Check weekly"),
                        target_api="mcp",
                        scheduled_date="2026-12-28",
                        status="needsAction",
                        action="create",
                    ),
                    PlannedTask(
                        source_list_id="l1",
                        source_task_id="t-parent-done",
                        title="Finished project",
                        notes="",
                        note_hash_sha256=sha256_bytes(b""),
                        target_api="rest",
                        status="completed",
                        action="create",
                        subtasks=[
                            PlannedSubtask(
                                source_list_id="l1",
                                source_parent_task_id="t-parent-done",
                                source_checklist_item_id="c-unchecked",
                                title="Leftover step",
                                completed=False,
                                action="create",
                            )
                        ],
                    ),
                ],
            )
        ],
    )
    rest_dest = _FakeRestDest()
    rest_dest.lists["g-rest-list"] = {"id": "g-rest-list", "title": "@DoneList"}
    rest_dest.tasks["g-rest-list"] = {
        # REST returns a different base64 ID than MCP's short ID `mcp-short-task`.
        "b64-id-for-mcp-task": {
            "id": "b64-id-for-mcp-task",
            "title": "Recurring",
            "notes": "Check weekly",
            "status": "needsAction",
            "due": "2026-12-28T00:00:00.000Z",
        },
        "rest-parent-1": {
            "id": "rest-parent-1",
            "title": "Finished project",
            "notes": "",
            "status": "completed",
        },
        # Google auto-marks unchecked subtask completed under a completed parent.
        "rest-sub-1": {
            "id": "rest-sub-1",
            "title": "Leftover step",
            "status": "completed",
            "parent": "rest-parent-1",
        },
    }
    mcp_bucket = {
        "g-rest-list": {
            "mcp-short-task": {
                "id": "mcp-short-task",
                "title": "Recurring",
                "notes": "Check weekly",
                "status": "needsAction",
                "due": "2026-12-28T00:00:00.000Z",
            }
        }
    }
    mcp_dest = _FakeMcpDest(mcp_bucket)
    with StateStore(tmp_path / "state.sqlite", allow_in_repo=True) as state:
        state.upsert_list_mapping("l1", "@DoneList", "g-rest-list", "created")
        state.upsert_task_mapping(
            source_key="t-mcp",
            source_list_id="l1",
            source_task_id="t-mcp",
            source_parent_task_id=None,
            dest_list_id="g-rest-list",
            dest_task_id="mcp-short-task",
            item_type="task",
            dest_backend="mcp",
            note_hash_expected=sha256_bytes(b"Check weekly"),
            recurrence_class="native_verified",
            status="created",
        )
        state.upsert_task_mapping(
            source_key="t-parent-done",
            source_list_id="l1",
            source_task_id="t-parent-done",
            source_parent_task_id=None,
            dest_list_id="g-rest-list",
            dest_task_id="rest-parent-1",
            item_type="task",
            dest_backend="rest",
            note_hash_expected=sha256_bytes(b""),
            recurrence_class="none",
            status="created",
        )
        state.upsert_task_mapping(
            source_key="sub:t-parent-done:c-unchecked",
            source_list_id="l1",
            source_task_id="c-unchecked",
            source_parent_task_id="t-parent-done",
            dest_list_id="g-rest-list",
            dest_task_id="rest-sub-1",
            item_type="subtask",
            dest_backend="rest",
            note_hash_expected=sha256_bytes(b""),
            recurrence_class="none",
            status="created",
        )
        report = verify_migration(
            plan,
            rest_dest,  # type: ignore[arg-type]
            state,
            mcp_client=mcp_dest,  # type: ignore[arg-type]
        )
        assert report.lists_verified == 1
        assert report.tasks_verified == 2
        assert report.subtasks_verified == 1
        assert report.subtasks_auto_completed_by_parent == 1
        assert report.mismatch_count == 0
