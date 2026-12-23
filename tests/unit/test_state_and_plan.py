"""Unit tests for SQLite StateStore and offline MigrationPlan builder."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from conftest import load_synthetic_graph
from migrate_todo.config import GOOGLE_TASKS_MAX_NOTES_CHARS
from migrate_todo.models.normalized import NormalizedExport
from migrate_todo.models.raw import RawExportManifest
from migrate_todo.state.store import StateStore
from migrate_todo.transform.mapping import normalize_list, normalize_task
from migrate_todo.transform.plan_builder import build_migration_plan, render_plan_markdown


def _build_synthetic_export(
    *,
    add_oversized_note: bool = False,
) -> tuple[NormalizedExport, RawExportManifest]:
    data = load_synthetic_graph()
    lists = [normalize_list(item) for item in data["lists"]]
    tasks = []
    for lst in data["lists"]:
        lid = lst["id"]
        for raw_t in data["tasks"].get(lid, []):
            tid = raw_t["id"]
            tasks.append(
                normalize_task(
                    raw_t,
                    list_id=lid,
                    checklist_items=data["checklistItems"].get(tid, []),
                    linked_resources=data["linkedResources"].get(tid, []),
                    attachments_meta=data["attachments"].get(tid, []),
                )
            )
    if add_oversized_note:
        tasks.append(
            normalize_task(
                {
                    "id": "task-huge-note",
                    "title": "Huge note task",
                    "body": {
                        "contentType": "text",
                        "content": "X" * (GOOGLE_TASKS_MAX_NOTES_CHARS + 50),
                    },
                },
                list_id="list-default",
            )
        )
    now = datetime(2026, 12, 20, 4, 0, 0, tzinfo=UTC)
    export = NormalizedExport(
        schema_version="1.0",
        tool_version="0.1.0",
        exported_at_utc=now,
        include_completed=True,
        lists=lists,
        tasks=tasks,
    )
    manifest = RawExportManifest(
        schema_version="1.0",
        tool_version="0.1.0",
        exported_at_utc=now,
        account_id_hash="0123456789abcdef",
        requested_scope="Tasks.Read",
        include_completed=True,
        list_count=len(lists),
        task_count=len(tasks),
        checklist_item_count=3,
        linked_resource_count=1,
        attachment_meta_count=1,
        error_count=0,
    )
    return export, manifest


def test_plan_builder_safety_defaults_and_privacy_safe_markdown() -> None:
    export, manifest = _build_synthetic_export(add_oversized_note=True)
    plan = build_migration_plan(export, manifest, include_completed=False, append_metadata=False)

    # flaggedEmails excluded by default
    flagged = next(lst for lst in plan.lists if lst.source_list_id == "list-flagged")
    assert flagged.action == "skip_excluded"
    assert flagged.skip_reason == "flagged_emails_excluded_by_default"

    # Recurring tasks held as manual action (never silently downgraded)
    assert plan.summary.recurring_tasks_held == 4
    home = next(lst for lst in plan.lists if lst.source_list_id == "list-context-home")
    assert all(t.action == "skip_manual_action" for t in home.tasks)

    # Oversized note held (never silently truncated)
    default_list = next(lst for lst in plan.lists if lst.source_list_id == "list-default")
    huge = next(t for t in default_list.tasks if t.source_task_id == "task-huge-note")
    assert huge.action == "skip_manual_action"
    assert huge.skip_reason == "notes_exceeds_8192_chars"

    # Completed excluded when include_completed=False
    comp = next(t for t in default_list.tasks if t.source_task_id == "task-completed")
    assert comp.action == "skip_excluded"

    # Due date stays date-only local date (no UTC off-by-one shift)
    uni = next(t for t in default_list.tasks if t.source_task_id == "task-unicode")
    assert uni.due_local_date == "2026-12-05"
    assert uni.due_rfc3339 == "2026-12-05T00:00:00.000Z"

    # Markdown summary never leaks task bodies
    md = render_plan_markdown(plan)
    assert "PRIVATE_BODY_MUST_NOT_APPEAR_IN_REPORT" not in md
    assert "SECRET_SYNTHETIC_BODY_MARKER_COMPLETED" not in md


def test_plan_builder_opt_in_append_metadata_and_selected_lists() -> None:
    export, manifest = _build_synthetic_export()
    plan = build_migration_plan(
        export,
        manifest,
        selected_list_ids=["list-default"],
        include_completed=True,
        append_metadata=True,
    )
    assert plan.summary.lists_to_create == 1
    assert plan.summary.lists_excluded == 4
    default_list = next(lst for lst in plan.lists if lst.source_list_id == "list-default")
    uni = next(t for t in default_list.tasks if t.source_task_id == "task-unicode")
    assert "[MS To Do metadata]" in uni.notes
    assert "Importance: high" in uni.notes


def test_plan_builder_hybrid_routes_recurring_subtasks_and_done_tags() -> None:
    export, manifest = _build_synthetic_export()
    plan = build_migration_plan(
        export,
        manifest,
        backend="hybrid",
        include_completed=True,
        append_metadata=True,
        tag_completed_done_date=True,
        default_timezone="Asia/Kolkata",
    )

    home = next(lst for lst in plan.lists if lst.source_list_id == "list-context-home")
    # Recurring weekly WITH checklist item -> MCP native recurrence + checklist folded into notes
    rec_weekly = next(t for t in home.tasks if t.source_task_id == "task-rec-weekly")
    assert rec_weekly.action == "create"
    assert rec_weekly.target_api == "mcp"
    assert rec_weekly.checklist_folded_into_notes is True
    assert "[Steps / Checklist]" in rec_weekly.notes
    assert "[ ] Clear inbox" in rec_weekly.notes
    assert rec_weekly.mcp_recurrence_rule == {"weeklySchedule": {"daysOfWeek": ["MONDAY"]}}
    assert all(st.action == "skip_excluded" for st in rec_weekly.subtasks)

    # Unknown future recurrence remains held (never silently downgraded)
    rec_unknown = next(t for t in home.tasks if t.source_task_id == "task-rec-future-unknown")
    assert rec_unknown.action == "skip_manual_action"

    # Non-recurring task WITH checklist items stays on REST for native subtasks
    default_list = next(lst for lst in plan.lists if lst.source_list_id == "list-default")
    uni = next(t for t in default_list.tasks if t.source_task_id == "task-unicode")
    assert uni.target_api == "rest"
    assert all(st.action == "create" for st in uni.subtasks)

    # Completed task gets `[done YYYY-MM-DD]` title tag + full metadata block
    comp = next(t for t in default_list.tasks if t.source_task_id == "task-completed")
    assert comp.action == "create"
    assert comp.status == "completed"
    assert "[done 2026-10-15]" in comp.title
    assert "Completed: 2026-10-15" in comp.notes


def test_plan_builder_fold_completed_checklists_preserves_active_subtasks() -> None:
    export, manifest = _build_synthetic_export()
    # Attach checklist items to the completed task while active task keeps its own.
    comp = next(t for t in export.tasks if t.source_task_id == "task-completed")
    active = next(t for t in export.tasks if t.source_task_id == "task-unicode")
    comp.checklist_items = list(active.checklist_items)

    plan = build_migration_plan(
        export,
        manifest,
        backend="hybrid",
        include_completed=True,
        append_metadata=True,
        tag_completed_done_date=True,
        fold_completed_checklists=True,
        default_timezone="Asia/Kolkata",
    )
    default_list = next(lst for lst in plan.lists if lst.source_list_id == "list-default")
    planned_comp = next(t for t in default_list.tasks if t.source_task_id == "task-completed")
    planned_active = next(t for t in default_list.tasks if t.source_task_id == "task-unicode")

    assert planned_comp.checklist_folded_into_notes is True
    assert "[Steps / Checklist]" in planned_comp.notes
    assert "[x] Download PDF invoice" in planned_comp.notes
    assert "[ ] Schedule bank payment" in planned_comp.notes
    assert all(st.action == "skip_excluded" for st in planned_comp.subtasks)

    assert planned_active.checklist_folded_into_notes is False
    assert all(st.action == "create" for st in planned_active.subtasks)


def test_state_store_persists_mappings_and_redacts_secrets(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite"
    with StateStore(db, allow_in_repo=True) as store:
        store.start_run("r1", "import", "a" * 64, "rest", "acct-hash")
        store.upsert_list_mapping("l1", "@Home", "g-l1", "created")
        store.upsert_task_mapping(
            source_key="t1",
            source_list_id="l1",
            source_task_id="t1",
            source_parent_task_id=None,
            dest_list_id="g-l1",
            dest_task_id=None,
            item_type="task",
            dest_backend="rest",
            note_hash_expected="b" * 64,
            recurrence_class="none",
            status="ambiguous",
            last_error_redacted="Authorization: Bearer secret-token-xyz",
        )
        store.finish_run("r1", "halted_ambiguous")

        rec = store.get_task_mapping("t1")
        assert rec is not None
        assert rec.status == "ambiguous"
        assert rec.last_error_redacted is not None
        assert "secret-token-xyz" not in rec.last_error_redacted
        assert len(store.list_ambiguous()) == 1
