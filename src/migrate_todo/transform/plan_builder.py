"""Offline dry-run planner converting a verified backup into a MigrationPlan."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from migrate_todo.config import (
    GOOGLE_TASKS_MAX_NOTES_CHARS,
    GOOGLE_TASKS_MAX_TITLE_CHARS,
    SCHEMA_VERSION,
    TOOL_VERSION,
    ensure_not_inside_repo,
    harden_directory_permissions,
)
from migrate_todo.models.normalized import NormalizedExport, NormalizedTask
from migrate_todo.models.plan import (
    MigrationPlan,
    PlanBackend,
    PlannedList,
    PlannedSubtask,
    PlannedTask,
    PlanSummary,
    TargetApi,
)
from migrate_todo.models.raw import RawExportManifest, sha256_bytes, sha256_file
from migrate_todo.transform.mcp_recurrence import (
    format_recurrence_summary,
    translate_recurrence_to_mcp,
    utf16_len,
)


def _format_metadata_appendix(task: NormalizedTask) -> str:
    """Build clearly delimited metadata block (only included with --append-metadata)."""
    parts: list[str] = []
    if task.importance and task.importance.lower() != "normal":
        parts.append(f"Importance: {task.importance}")
    if task.categories:
        parts.append(f"Categories: {', '.join(task.categories)}")
    if task.created_at_utc:
        parts.append(f"Created: {task.created_at_utc[:10]}")
    if task.start_dt and task.start_dt.local_date:
        parts.append(f"Start date: {task.start_dt.local_date.isoformat()}")
    if task.due_dt and task.due_dt.local_date:
        parts.append(f"Due: {task.due_dt.local_date.isoformat()}")
    if task.completed_at and task.completed_at.local_date:
        comp = task.completed_at.local_date.isoformat()
        if task.completed_at.local_time:
            comp = f"{comp} {task.completed_at.local_time[:5]}"
        tz = task.completed_at.iana_tz or task.completed_at.raw_time_zone
        if tz:
            comp = f"{comp} ({tz})"
        parts.append(f"Completed: {comp}")
    if task.is_reminder_on and task.reminder_dt:
        rem = task.reminder_dt.local_date.isoformat() if task.reminder_dt.local_date else ""
        if task.reminder_dt.local_time:
            rem = f"{rem} {task.reminder_dt.local_time}".strip()
        if rem:
            tz = task.reminder_dt.iana_tz or task.reminder_dt.raw_time_zone or "unknown TZ"
            parts.append(f"Source reminder: {rem} ({tz})")
    if task.recurrence is not None and task.status == "completed":
        parts.append(f"Source recurrence: {format_recurrence_summary(task.recurrence)}")
    if not parts:
        return ""
    return "\n\n---\n[MS To Do metadata]\n" + "\n".join(parts)


def _format_checklist_block(task: NormalizedTask) -> str:
    """Render checklist items as readable `[ ]` / `[x]` lines for recurring tasks."""
    if not task.checklist_items:
        return ""
    lines = ["[Steps / Checklist]"]
    for item in task.checklist_items:
        mark = "[x]" if item.is_checked else "[ ]"
        lines.append(f"{mark} {item.display_name}")
    return "\n".join(lines)


def _apply_completed_title_tag(title: str, task: NormalizedTask) -> tuple[str, bool]:
    """Append `[done YYYY-MM-DD]` (falling back to `[due YYYY-MM-DD]`) on completed tasks."""
    tag: str | None = None
    if task.completed_at and task.completed_at.local_date:
        tag = f"[done {task.completed_at.local_date.isoformat()}]"
    elif task.due_dt and task.due_dt.local_date:
        tag = f"[due {task.due_dt.local_date.isoformat()}]"
    if not tag or tag in title:
        return title, False
    return f"{title} {tag}", True


def build_migration_plan(
    export: NormalizedExport,
    manifest: RawExportManifest,
    *,
    backup_manifest_path: Path | None = None,
    backend: PlanBackend = "rest",
    selected_list_ids: list[str] | None = None,
    include_completed: bool = False,
    append_metadata: bool = False,
    tag_completed_done_date: bool = False,
    fold_completed_checklists: bool = False,
    default_timezone: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> MigrationPlan:
    """Construct an offline dry-run plan with zero network calls.

    Safety rules:
    - `flaggedEmails` excluded unless explicitly included in `selected_list_ids`.
    - Completed tasks excluded unless `include_completed=True`.
    - On `rest`, unverified/unsupported recurring tasks are held as `skip_manual_action`.
    - On `hybrid` (recommended) / `mcp`, verified active recurring patterns migrate
      natively via MCP `recurrenceRule`; checklist steps on recurring tasks fold cleanly
      into notes (`[ ]` / `[x]`); non-recurring tasks with subtasks use REST v1 so native
      parent->subtask nesting is preserved.
    - Completed recurring records (when `include_completed=True` on `hybrid`/`mcp`)
      migrate as historical completed items WITHOUT `recurrenceRule` so they never spawn
      duplicate future occurrences.
    - Titles > 1,024 or notes > 8,192 UTF-16 code units are held as `skip_manual_action`.
    """
    now = (now_fn or (lambda: datetime.now(UTC)))().astimezone(UTC)
    manifest_sha = (
        sha256_file(backup_manifest_path)
        if backup_manifest_path is not None and backup_manifest_path.is_file()
        else sha256_bytes(manifest.model_dump_json().encode("utf-8"))
    )
    selected_set = set(selected_list_ids) if selected_list_ids is not None else None
    mcp_enabled = backend in {"hybrid", "mcp"}

    tasks_by_list: dict[str, list[NormalizedTask]] = {}
    for task in export.tasks:
        tasks_by_list.setdefault(task.source_list_id, []).append(task)

    planned_lists: list[PlannedList] = []
    summary = PlanSummary()

    for lst in export.lists:
        list_id = lst.source_list_id
        list_tasks = tasks_by_list.get(list_id, [])

        if selected_set is not None and list_id not in selected_set:
            planned_lists.append(
                PlannedList(
                    source_list_id=list_id,
                    display_name=lst.display_name,
                    wellknown_list_name=lst.wellknown_list_name,
                    is_shared=lst.is_shared,
                    action="skip_excluded",
                    skip_reason="not_in_selected_lists",
                )
            )
            summary.lists_excluded += 1
            continue

        if selected_set is None and lst.wellknown_list_name == "flaggedEmails":
            planned_lists.append(
                PlannedList(
                    source_list_id=list_id,
                    display_name=lst.display_name,
                    wellknown_list_name=lst.wellknown_list_name,
                    is_shared=lst.is_shared,
                    action="skip_excluded",
                    skip_reason="flagged_emails_excluded_by_default",
                )
            )
            summary.lists_excluded += 1
            continue

        planned_tasks: list[PlannedTask] = []
        for task in list_tasks:
            warnings: list[str] = []
            if task.body_loss_flags:
                warnings.append(f"html_loss:{','.join(task.body_loss_flags)}")
            if task.start_dt is not None:
                warnings.append("start_date_not_supported")
            if task.has_attachments_flag or task.attachments_meta:
                warnings.append("attachments_not_migrated")
            if task.linked_resources:
                warnings.append(f"linked_resources_count:{len(task.linked_resources)}")
            if task.status not in {"notStarted", "completed"}:
                warnings.append(f"non_standard_status:{task.status}")

            is_completed = task.status == "completed"
            google_status = "completed" if is_completed else "needsAction"
            if is_completed and task.completed_at is not None:
                warnings.append("historical_completed_timestamp_set_to_migration_date")

            title = task.title
            if is_completed and tag_completed_done_date:
                title, _ = _apply_completed_title_tag(title, task)

            notes = task.body_plain
            if append_metadata:
                appendix = _format_metadata_appendix(task)
                if appendix:
                    notes = appendix.lstrip("\n") if not notes else notes + appendix

            due_local_date: str | None = None
            due_rfc3339: str | None = None
            if task.due_dt is not None and task.due_dt.local_date is not None:
                due_local_date = task.due_dt.local_date.isoformat()
                due_rfc3339 = f"{due_local_date}T00:00:00.000Z"
                if task.due_dt.tz_warning:
                    warnings.append(f"due_tz_warning:{task.due_dt.tz_warning}")

            # Resolve reminder/schedule fields for MCP-capable backends.
            reminder_time: str | None = None
            reminder_date: str | None = None
            resolved_tz: str | None = None
            if task.is_reminder_on and task.reminder_dt is not None:
                if task.reminder_dt.local_date is not None:
                    reminder_date = task.reminder_dt.local_date.isoformat()
                if task.reminder_dt.local_time:
                    reminder_time = task.reminder_dt.local_time
                resolved_tz = task.reminder_dt.iana_tz or default_timezone
            if resolved_tz is None and task.due_dt is not None:
                resolved_tz = task.due_dt.iana_tz or default_timezone
            if resolved_tz is None:
                resolved_tz = default_timezone or "UTC"

            is_starred = bool(task.importance and task.importance.lower() == "high")

            # Recurrence translation
            rec_class: str = task.recurrence.classification if task.recurrence else "none"
            rec_summary: str | None = (
                format_recurrence_summary(task.recurrence) if task.recurrence else None
            )
            mcp_rule: dict[str, Any] | None = None
            scheduled_date: str | None = due_local_date
            scheduled_time: str | None = None
            fold_checklist = False
            target_api: TargetApi = "rest"

            action: str = "create"
            skip_reason: str | None = None

            if is_completed and not include_completed:
                action = "skip_excluded"
                skip_reason = "completed_excluded"
            elif task.recurrence is not None and not is_completed:
                if mcp_enabled:
                    mcp_rule, rec_class, anchor_iso, rec_warnings = translate_recurrence_to_mcp(
                        task.recurrence,
                        task.due_dt.local_date if task.due_dt else None,
                    )
                    warnings.extend(rec_warnings)
                    if rec_class == "native_verified" and mcp_rule is not None:
                        target_api = "mcp"
                        scheduled_date = anchor_iso
                        if reminder_time and not is_completed:
                            scheduled_time = reminder_time
                        if task.checklist_items:
                            fold_checklist = True
                            warnings.append("recurring_checklist_folded_into_notes")
                    else:
                        action = "skip_manual_action"
                        skip_reason = f"recurrence_{rec_class}"
                else:
                    action = "skip_manual_action"
                    skip_reason = f"recurrence_{rec_class}"
            elif task.recurrence is not None and is_completed:
                if mcp_enabled:
                    # Completed occurrence of a recurring series -> migrate as historical
                    # completed record WITHOUT recurrenceRule so it never spawns new tasks.
                    rec_class = "native_verified"
                    warnings.append("completed_recurring_migrated_as_history_only")
                    target_api = "rest"
                else:
                    action = "skip_manual_action"
                    skip_reason = f"recurrence_{rec_class}"
            elif mcp_enabled:
                has_checklist = bool(task.checklist_items)
                has_reminder = bool(reminder_time and not is_completed)
                if backend == "hybrid":
                    if has_checklist:
                        # Non-recurring tasks with subtasks use REST v1 for native nesting.
                        target_api = "rest"
                        if has_reminder:
                            warnings.append("reminder_time_not_set_due_to_rest_subtasks")
                    elif (has_reminder or is_starred) and not is_completed:
                        target_api = "mcp"
                        scheduled_date = reminder_date or due_local_date
                        if has_reminder:
                            scheduled_time = reminder_time if scheduled_date else None
                            if not scheduled_date:
                                warnings.append("reminder_missing_date")
                    else:
                        target_api = "rest"
                else:
                    # Pure `mcp` backend
                    target_api = "mcp"
                    scheduled_date = reminder_date or due_local_date
                    if has_reminder and scheduled_date:
                        scheduled_time = reminder_time
                    if has_checklist:
                        fold_checklist = True
                        warnings.append("mcp_checklist_folded_into_notes")
            elif task.is_reminder_on or task.reminder_dt is not None:
                warnings.append("reminder_time_not_supported_on_rest")

            if fold_completed_checklists and is_completed and task.checklist_items:
                fold_checklist = True
                warnings.append("completed_checklist_folded_into_notes")

            if fold_checklist:
                block = _format_checklist_block(task)
                if block:
                    notes = block if not notes else f"{notes}\n\n{block}"

            # Enforce Google Tasks UTF-16 character limits (emojis count as 2).
            if action == "create":
                if utf16_len(title) > GOOGLE_TASKS_MAX_TITLE_CHARS:
                    action = "skip_manual_action"
                    skip_reason = f"title_exceeds_{GOOGLE_TASKS_MAX_TITLE_CHARS}_chars"
                elif utf16_len(notes) > GOOGLE_TASKS_MAX_NOTES_CHARS:
                    action = "skip_manual_action"
                    skip_reason = f"notes_exceeds_{GOOGLE_TASKS_MAX_NOTES_CHARS}_chars"

            if action == "skip_manual_action" and task.recurrence is not None and not is_completed:
                summary.recurring_tasks_held += 1
            elif action == "create" and mcp_rule is not None:
                summary.recurring_tasks_native_mcp += 1

            planned_subtasks: list[PlannedSubtask] = []
            for chk in task.checklist_items:
                if fold_checklist:
                    planned_subtasks.append(
                        PlannedSubtask(
                            source_list_id=list_id,
                            source_parent_task_id=task.source_task_id,
                            source_checklist_item_id=chk.source_id,
                            title=chk.display_name,
                            completed=chk.is_checked,
                            action="skip_excluded",
                            warnings=["folded_into_parent_notes"],
                        )
                    )
                    if action == "create":
                        summary.subtasks_folded_into_notes += 1
                    continue

                chk_warnings: list[str] = []
                if utf16_len(chk.display_name) > GOOGLE_TASKS_MAX_TITLE_CHARS:
                    planned_subtasks.append(
                        PlannedSubtask(
                            source_list_id=list_id,
                            source_parent_task_id=task.source_task_id,
                            source_checklist_item_id=chk.source_id,
                            title=chk.display_name,
                            completed=chk.is_checked,
                            action="skip_manual_action",
                            warnings=[
                                f"subtask_title_exceeds_{GOOGLE_TASKS_MAX_TITLE_CHARS}_chars"
                            ],
                        )
                    )
                    if action == "create":
                        summary.subtasks_manual_action += 1
                    continue
                if chk.is_checked and chk.checked_at_utc:
                    chk_warnings.append("historical_checked_timestamp_not_writable_rest")
                sub_action = "create" if action == "create" else "skip_excluded"
                planned_subtasks.append(
                    PlannedSubtask(
                        source_list_id=list_id,
                        source_parent_task_id=task.source_task_id,
                        source_checklist_item_id=chk.source_id,
                        title=chk.display_name,
                        completed=chk.is_checked,
                        action=sub_action,  # type: ignore[arg-type]
                        warnings=chk_warnings,
                    )
                )
                if sub_action == "create":
                    summary.subtasks_to_create += 1

            note_hash = sha256_bytes(notes.encode("utf-8"))
            summary.warnings_count += len(warnings)
            if action == "create":
                summary.tasks_to_create += 1
                if target_api == "mcp":
                    summary.tasks_via_mcp += 1
                else:
                    summary.tasks_via_rest += 1
                if is_completed:
                    summary.completed_tasks_planned += 1
            elif action == "skip_excluded":
                summary.tasks_excluded += 1
            else:
                summary.tasks_manual_action += 1

            planned_tasks.append(
                PlannedTask(
                    source_list_id=list_id,
                    source_task_id=task.source_task_id,
                    title=title,
                    notes=notes,
                    note_hash_sha256=note_hash,
                    target_api=target_api,
                    due_rfc3339=due_rfc3339,
                    due_local_date=due_local_date,
                    scheduled_date=scheduled_date,
                    scheduled_time=scheduled_time,
                    time_zone=resolved_tz if target_api == "mcp" else None,
                    starred=is_starred if target_api == "mcp" else False,
                    mcp_recurrence_rule=mcp_rule if target_api == "mcp" else None,
                    checklist_folded_into_notes=fold_checklist,
                    status=google_status,  # type: ignore[arg-type]
                    recurrence_classification=rec_class,  # type: ignore[arg-type]
                    recurrence_summary=rec_summary,
                    action=action,  # type: ignore[arg-type]
                    skip_reason=skip_reason,
                    warnings=warnings,
                    subtasks=planned_subtasks,
                )
            )

        planned_lists.append(
            PlannedList(
                source_list_id=list_id,
                display_name=lst.display_name,
                wellknown_list_name=lst.wellknown_list_name,
                is_shared=lst.is_shared,
                action="create",
                tasks=planned_tasks,
            )
        )
        summary.lists_to_create += 1

    notes_list = [
        f"Dry-run plan generated offline for backend '{backend}'. Zero destination writes.",
        "Oversized titles (>1,024 UTF-16 units) or notes (>8,192 UTF-16 units) are held "
        "as `skip_manual_action` and never silently truncated.",
    ]
    if backend == "hybrid":
        notes_list.extend(
            [
                "Active recurring, timed-reminder, and starred tasks route to Google Tasks MCP.",
                "Non-recurring tasks with subtasks (and completed tasks) route to REST v1.",
                "Recurring tasks with checklist items fold steps into notes as `[ ]`/`[x]`.",
            ]
        )
    elif backend == "rest":
        notes_list.append(
            "REST v1 due dates are date-only; recurring tasks are held as `skip_manual_action`."
        )

    return MigrationPlan(
        schema_version=SCHEMA_VERSION,
        tool_version=TOOL_VERSION,
        created_at_utc=now,
        backup_manifest_sha256=manifest_sha,
        source_account_id_hash=manifest.account_id_hash,
        backend=backend,
        include_completed=include_completed,
        append_metadata=append_metadata,
        tag_completed_done_date=tag_completed_done_date,
        fold_completed_checklists=fold_completed_checklists,
        default_timezone=default_timezone,
        selected_list_ids=selected_list_ids,
        lists=planned_lists,
        summary=summary,
        notes=notes_list,
    )


def render_plan_markdown(plan: MigrationPlan) -> str:
    """Render a privacy-safe Markdown summary of the migration plan (no task titles or bodies)."""
    s = plan.summary
    lines = [
        "# Migration Plan (Dry Run — Zero Writes)",
        "",
        f"- **Created at (UTC):** `{plan.created_at_utc.isoformat()}`",
        f"- **Backend:** `{plan.backend}`",
        f"- **Include completed:** `{plan.include_completed}`",
        f"- **Append metadata to notes:** `{plan.append_metadata}`",
        f"- **Tag completed titles with `[done YYYY-MM-DD]`:** `{plan.tag_completed_done_date}`",
        f"- **Fold completed checklists into notes:** `{plan.fold_completed_checklists}`",
        f"- **Default timezone:** `{plan.default_timezone or 'UTC (fallback)'}`",
        f"- **Lists to create:** {s.lists_to_create} (excluded: {s.lists_excluded})",
        f"- **Tasks to create:** {s.tasks_to_create} "
        f"(REST: {s.tasks_via_rest}, MCP: {s.tasks_via_mcp})",
        f"- **Completed tasks planned:** {s.completed_tasks_planned}",
        f"- **Active recurring (native MCP):** {s.recurring_tasks_native_mcp} "
        f"(held manual: {s.recurring_tasks_held})",
        f"- **Tasks excluded:** {s.tasks_excluded}",
        f"- **Tasks held for manual action:** {s.tasks_manual_action}",
        f"- **Subtasks to create (REST native):** {s.subtasks_to_create} "
        f"(folded into notes: {s.subtasks_folded_into_notes}, "
        f"manual action: {s.subtasks_manual_action})",
        f"- **Total warnings:** {s.warnings_count}",
        "",
        "## Lists",
        "",
        "| List | Source List ID | Action | Create | REST | MCP | Excluded | Manual | Subtasks |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for lst in plan.lists:
        t_create = sum(1 for t in lst.tasks if t.action == "create")
        t_rest = sum(1 for t in lst.tasks if t.action == "create" and t.target_api == "rest")
        t_mcp = sum(1 for t in lst.tasks if t.action == "create" and t.target_api == "mcp")
        t_excl = sum(1 for t in lst.tasks if t.action == "skip_excluded")
        t_manual = sum(1 for t in lst.tasks if t.action == "skip_manual_action")
        sub_create = sum(1 for t in lst.tasks for st in t.subtasks if st.action == "create")
        lines.append(
            f"| {lst.display_name} | `{lst.source_list_id}` | `{lst.action}` | "
            f"{t_create} | {t_rest} | {t_mcp} | {t_excl} | {t_manual} | {sub_create} |"
        )

    manual_rows = [
        (
            lst.source_list_id,
            t.source_task_id,
            t.skip_reason or "manual",
            t.recurrence_summary or "",
        )
        for lst in plan.lists
        for t in lst.tasks
        if t.action == "skip_manual_action"
    ]
    if manual_rows:
        lines.extend(
            [
                "",
                "## Held for Manual Action (source IDs only — no task bodies)",
                "",
                "| Source List ID | Source Task ID | Reason | Recurrence |",
                "| --- | --- | --- | --- |",
            ]
        )
        for lid, tid, reason, rec in manual_rows:
            lines.append(f"| `{lid}` | `{tid}` | `{reason}` | `{rec or '-'}` |")

    lines.extend(["", "## Notes", ""] + [f"- {n}" for n in plan.notes] + [""])
    return "\n".join(lines)


def write_plan_files(
    plan: MigrationPlan,
    output_dir: Path,
    *,
    allow_in_repo: bool = False,
) -> tuple[Path, Path]:
    """Write `plan.json` and privacy-safe `plan.md` to an external private directory."""
    if not allow_in_repo:
        ensure_not_inside_repo(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    harden_directory_permissions(output_dir)
    plan_json = output_dir / "plan.json"
    plan_md = output_dir / "plan.md"
    plan_json.write_text(
        json.dumps(plan.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    plan_md.write_text(render_plan_markdown(plan), encoding="utf-8")
    return plan_json, plan_md
