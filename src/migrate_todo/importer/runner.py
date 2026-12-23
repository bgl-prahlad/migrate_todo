"""Idempotent, resumable importer writing a MigrationPlan to Google Tasks REST v1."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from migrate_todo.destinations.base import DestinationAuthError, DestinationError
from migrate_todo.destinations.google_mcp import GoogleTasksMcpClient
from migrate_todo.destinations.google_rest import GoogleTasksRestClient
from migrate_todo.models.plan import MigrationPlan, PlannedList, PlannedTask
from migrate_todo.models.raw import sha256_file, sha256_json
from migrate_todo.state.store import StateStore

logger = logging.getLogger(__name__)


@dataclass
class ImportRunResult:
    """Aggregate summary of an `import` or `resume` execution."""

    run_id: str
    lists_created: int = 0
    lists_skipped_existing: int = 0
    tasks_created: int = 0
    tasks_created_rest: int = 0
    tasks_created_mcp: int = 0
    tasks_skipped_existing: int = 0
    tasks_skipped_manual_or_excluded: int = 0
    subtasks_created: int = 0
    subtasks_skipped_existing: int = 0
    ambiguous_count: int = 0
    failed_count: int = 0
    halted_early: bool = False
    halt_reason: str | None = None
    ambiguous_source_keys: list[str] = field(default_factory=list)


def subtask_source_key(parent_task_id: str, checklist_item_id: str) -> str:
    """Stable unique SQLite primary key for a subtask row."""
    return f"sub:{parent_task_id}:{checklist_item_id}"


def _filter_lists(plan: MigrationPlan, only_list_ids: list[str] | None) -> list[PlannedList]:
    if only_list_ids is None:
        return [lst for lst in plan.lists if lst.action == "create"]
    selected = set(only_list_ids)
    return [
        lst
        for lst in plan.lists
        if lst.action == "create" and lst.source_list_id in selected
    ]


def _extract_mcp_task_id(payload: object) -> str:
    if isinstance(payload, dict):
        for key in ("id", "taskId"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        nested = payload.get("task")
        if isinstance(nested, dict):
            return _extract_mcp_task_id(nested)
    return ""


def _build_mcp_list_id_map(mcp_client: GoogleTasksMcpClient) -> dict[str, list[str]]:
    """Map task list titles -> list of MCP short IDs (REST uses different base64 IDs)."""
    raw = mcp_client.list_task_lists()
    items: list[object] = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("taskLists", "task_lists", "items", "lists"):
            val = raw.get(key)
            if isinstance(val, list):
                items = val
                break
    by_title: dict[str, list[str]] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        title = entry.get("title")
        lid = entry.get("id") or entry.get("taskListId")
        if isinstance(title, str) and isinstance(lid, str) and lid.strip():
            by_title.setdefault(title, []).append(lid.strip())
    return by_title


def _resolve_mcp_list_id(
    mcp_client: GoogleTasksMcpClient,
    mcp_lists_by_title: dict[str, list[str]],
    list_title: str,
    fallback_id: str,
) -> str:
    """Resolve REST list ID -> MCP short ID by matching exact title (fails on ambiguity)."""
    if not mcp_lists_by_title:
        mcp_lists_by_title.update(_build_mcp_list_id_map(mcp_client))
    matches = mcp_lists_by_title.get(list_title, [])
    if len(matches) == 1:
        return matches[0]
    # Refresh once in case the list was just created via REST in this run.
    mcp_lists_by_title.clear()
    mcp_lists_by_title.update(_build_mcp_list_id_map(mcp_client))
    matches = mcp_lists_by_title.get(list_title, [])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise DestinationError(
            f"Multiple Google Tasks MCP lists share title '{list_title}'; cannot disambiguate."
        )
    # Fall back to the REST ID if MCP list lookup didn't expose it.
    return fallback_id


def _create_task_mcp(
    mcp_client: GoogleTasksMcpClient,
    dest_list_id: str,
    task: PlannedTask,
) -> str:
    args: dict[str, object] = {
        "taskListId": dest_list_id,
        "title": task.title,
    }
    if task.notes:
        args["description"] = task.notes
    if task.scheduled_date:
        args["scheduledDate"] = task.scheduled_date
    if task.scheduled_time and task.scheduled_date:
        args["scheduledTime"] = task.scheduled_time
    if task.time_zone and (task.scheduled_date or task.scheduled_time):
        args["timeZone"] = task.time_zone
    if task.starred:
        args["starred"] = True
    if task.mcp_recurrence_rule is not None:
        # Google Tasks MCP forbids deadlineDate together with recurrenceRule.
        args["recurrenceRule"] = task.mcp_recurrence_rule
    created = mcp_client.create_task(args)
    dest_task_id = _extract_mcp_task_id(created)
    if not dest_task_id:
        raise DestinationError(
            "Google Tasks MCP returned created task without 'id'.",
            ambiguous=True,
        )
    if task.status == "completed":
        mcp_client.complete_task(dest_task_id)
    return dest_task_id


def run_import(
    plan: MigrationPlan,
    client: GoogleTasksRestClient,
    state: StateStore,
    *,
    mcp_client: GoogleTasksMcpClient | None = None,
    dest_account_hash: str,
    plan_path: Path | None = None,
    only_list_ids: list[str] | None = None,
    command: str = "import",
    pacing_seconds: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> ImportRunResult:
    """Execute a bounded pilot or full migration safely with SQLite idempotency.

    Guarantees:
    - Never relies on task title alone for duplicate detection.
    - Skips any list, task, or subtask already recorded as `created` or `verified`.
    - Halts without blind retry on any ambiguous create failure (timeout / 5xx).
    - Never deletes destination lists or tasks.
    """
    run_id = uuid.uuid4().hex[:12]
    plan_sha = (
        sha256_file(plan_path)
        if plan_path is not None and plan_path.is_file()
        else sha256_json(plan.model_dump(mode="json"))
    )
    state.start_run(run_id, command, plan_sha, plan.backend, dest_account_hash)
    result = ImportRunResult(run_id=run_id)

    try:
        target_lists = _filter_lists(plan, only_list_ids)
        total_lists = len(target_lists)
        mcp_lists_by_title: dict[str, list[str]] = {}

        for list_idx, planned_list in enumerate(target_lists, start=1):
            existing_list = state.get_list_mapping(planned_list.source_list_id)
            dest_list_id: str | None = None

            if (
                existing_list is not None
                and existing_list.dest_list_id
                and existing_list.status in {"created", "verified"}
            ):
                dest_list_id = existing_list.dest_list_id
                result.lists_skipped_existing += 1
            elif existing_list is not None and existing_list.status == "ambiguous":
                result.ambiguous_count += 1
                result.ambiguous_source_keys.append(f"list:{planned_list.source_list_id}")
                state.record_exception(
                    run_id=run_id,
                    category="ambiguous_list_create",
                    severity="manual_action",
                    source_list_id=planned_list.source_list_id,
                    message="List create previously ended ambiguous; reconcile before retrying.",
                )
                continue
            else:
                payload_hash = sha256_json({"title": planned_list.display_name})
                state.upsert_list_mapping(
                    planned_list.source_list_id,
                    planned_list.display_name,
                    None,
                    "in_flight",
                )
                state.record_journal(
                    run_id=run_id,
                    source_key=f"list:{planned_list.source_list_id}",
                    operation="create_task_list",
                    payload_hash=payload_hash,
                    state="started",
                )
                try:
                    created_list = client.create_task_list(planned_list.display_name)
                    dest_list_id = str(created_list.get("id", ""))
                    if not dest_list_id:
                        raise DestinationError(
                            "Google Tasks returned created list without 'id'.",
                            ambiguous=True,
                        )
                    state.upsert_list_mapping(
                        planned_list.source_list_id,
                        planned_list.display_name,
                        dest_list_id,
                        "created",
                    )
                    state.record_journal(
                        run_id=run_id,
                        source_key=f"list:{planned_list.source_list_id}",
                        operation="create_task_list",
                        payload_hash=payload_hash,
                        state="succeeded",
                        http_status=200,
                        dest_id=dest_list_id,
                    )
                    result.lists_created += 1
                except DestinationAuthError as exc:
                    state.upsert_list_mapping(
                        planned_list.source_list_id,
                        planned_list.display_name,
                        None,
                        "failed",
                    )
                    state.record_journal(
                        run_id=run_id,
                        source_key=f"list:{planned_list.source_list_id}",
                        operation="create_task_list",
                        payload_hash=payload_hash,
                        state="failed",
                        http_status=exc.status_code,
                    )
                    result.halted_early = True
                    result.halt_reason = str(exc)
                    result.failed_count += 1
                    state.finish_run(run_id, "failed_auth")
                    return result
                except DestinationError as exc:
                    new_state = "ambiguous" if exc.ambiguous else "failed"
                    state.upsert_list_mapping(
                        planned_list.source_list_id,
                        planned_list.display_name,
                        None,
                        new_state,
                    )
                    state.record_journal(
                        run_id=run_id,
                        source_key=f"list:{planned_list.source_list_id}",
                        operation="create_task_list",
                        payload_hash=payload_hash,
                        state=new_state,
                        http_status=exc.status_code,
                    )
                    state.record_exception(
                        run_id=run_id,
                        category=f"list_{new_state}",
                        severity="manual_action",
                        source_list_id=planned_list.source_list_id,
                        message=str(exc),
                    )
                    if exc.ambiguous:
                        result.ambiguous_count += 1
                        result.ambiguous_source_keys.append(f"list:{planned_list.source_list_id}")
                    else:
                        result.failed_count += 1
                    continue

            logger.info(
                "Importing list %d/%d (%d planned tasks)",
                list_idx,
                total_lists,
                len(planned_list.tasks),
            )

            for task in planned_list.tasks:
                if task.action != "create":
                    result.tasks_skipped_manual_or_excluded += 1
                    continue

                task_key = task.source_task_id
                existing_task = state.get_task_mapping(task_key)
                dest_task_id: str | None = None

                if (
                    existing_task is not None
                    and existing_task.dest_task_id
                    and existing_task.status in {"created", "verified"}
                ):
                    dest_task_id = existing_task.dest_task_id
                    result.tasks_skipped_existing += 1
                elif existing_task is not None and existing_task.status == "ambiguous":
                    result.ambiguous_count += 1
                    result.ambiguous_source_keys.append(task_key)
                    continue
                else:
                    payload_hash = sha256_json(
                        {
                            "title": task.title,
                            "note_hash": task.note_hash_sha256,
                            "due": task.due_rfc3339,
                            "status": task.status,
                        }
                    )
                    state.upsert_task_mapping(
                        source_key=task_key,
                        source_list_id=planned_list.source_list_id,
                        source_task_id=task.source_task_id,
                        source_parent_task_id=None,
                        dest_list_id=dest_list_id,
                        dest_task_id=None,
                        item_type="task",
                        dest_backend=task.target_api,
                        note_hash_expected=task.note_hash_sha256,
                        recurrence_class=task.recurrence_classification,
                        status="in_flight",
                    )
                    state.record_journal(
                        run_id=run_id,
                        source_key=task_key,
                        operation=f"create_task_{task.target_api}",
                        payload_hash=payload_hash,
                        state="started",
                    )
                    try:
                        if task.target_api == "mcp":
                            if mcp_client is None:
                                raise DestinationError(
                                    "Plan contains MCP tasks but no GoogleTasksMcpClient provided."
                                )
                            mcp_list_id = _resolve_mcp_list_id(
                                mcp_client,
                                mcp_lists_by_title,
                                planned_list.display_name,
                                dest_list_id,
                            )
                            dest_task_id = _create_task_mcp(mcp_client, mcp_list_id, task)
                        else:
                            created_task = client.create_task(
                                dest_list_id,
                                title=task.title,
                                notes=task.notes,
                                due_rfc3339=task.due_rfc3339,
                                status=task.status,
                            )
                            dest_task_id = str(created_task.get("id", ""))
                            if not dest_task_id:
                                raise DestinationError(
                                    "Google Tasks returned created task without 'id'.",
                                    ambiguous=True,
                                )
                        state.upsert_task_mapping(
                            source_key=task_key,
                            source_list_id=planned_list.source_list_id,
                            source_task_id=task.source_task_id,
                            source_parent_task_id=None,
                            dest_list_id=dest_list_id,
                            dest_task_id=dest_task_id,
                            item_type="task",
                            dest_backend=task.target_api,
                            note_hash_expected=task.note_hash_sha256,
                            recurrence_class=task.recurrence_classification,
                            status="created",
                        )
                        state.record_journal(
                            run_id=run_id,
                            source_key=task_key,
                            operation=f"create_task_{task.target_api}",
                            payload_hash=payload_hash,
                            state="succeeded",
                            http_status=200,
                            dest_id=dest_task_id,
                        )
                        result.tasks_created += 1
                        if task.target_api == "mcp":
                            result.tasks_created_mcp += 1
                        else:
                            result.tasks_created_rest += 1
                        if result.tasks_created % 25 == 0:
                            logger.info(
                                "Import progress: %d tasks created (%d REST, %d MCP), %d subtasks",
                                result.tasks_created,
                                result.tasks_created_rest,
                                result.tasks_created_mcp,
                                result.subtasks_created,
                            )
                        if pacing_seconds > 0:
                            sleep_fn(pacing_seconds)
                    except DestinationAuthError as exc:
                        state.upsert_task_mapping(
                            source_key=task_key,
                            source_list_id=planned_list.source_list_id,
                            source_task_id=task.source_task_id,
                            source_parent_task_id=None,
                            dest_list_id=dest_list_id,
                            dest_task_id=None,
                            item_type="task",
                            dest_backend=plan.backend,
                            note_hash_expected=task.note_hash_sha256,
                            recurrence_class=task.recurrence_classification,
                            status="failed",
                            last_error_code=str(exc.status_code or ""),
                            last_error_redacted=str(exc),
                        )
                        result.halted_early = True
                        result.halt_reason = str(exc)
                        result.failed_count += 1
                        state.finish_run(run_id, "failed_auth")
                        return result
                    except DestinationError as exc:
                        new_state = "ambiguous" if exc.ambiguous else "failed"
                        state.upsert_task_mapping(
                            source_key=task_key,
                            source_list_id=planned_list.source_list_id,
                            source_task_id=task.source_task_id,
                            source_parent_task_id=None,
                            dest_list_id=dest_list_id,
                            dest_task_id=None,
                            item_type="task",
                            dest_backend=plan.backend,
                            note_hash_expected=task.note_hash_sha256,
                            recurrence_class=task.recurrence_classification,
                            status=new_state,
                            last_error_code=str(exc.status_code or ""),
                            last_error_redacted=str(exc),
                        )
                        state.record_journal(
                            run_id=run_id,
                            source_key=task_key,
                            operation="create_task",
                            payload_hash=payload_hash,
                            state=new_state,
                            http_status=exc.status_code,
                        )
                        state.record_exception(
                            run_id=run_id,
                            category=f"task_{new_state}",
                            severity="manual_action",
                            source_list_id=planned_list.source_list_id,
                            source_task_id=task.source_task_id,
                            message=str(exc),
                        )
                        if exc.ambiguous:
                            result.ambiguous_count += 1
                            result.ambiguous_source_keys.append(task_key)
                            result.halted_early = True
                            result.halt_reason = (
                                "Ambiguous create failure detected; halting to prevent duplicates. "
                                "Inspect destination before running resume."
                            )
                            state.finish_run(run_id, "halted_ambiguous")
                            return result
                        result.failed_count += 1
                        continue

                # Create single-level subtasks linked to confirmed parent task.
                for sub in task.subtasks:
                    if sub.action != "create":
                        continue
                    skey = subtask_source_key(task.source_task_id, sub.source_checklist_item_id)
                    existing_sub = state.get_task_mapping(skey)
                    if (
                        existing_sub is not None
                        and existing_sub.dest_task_id
                        and existing_sub.status in {"created", "verified"}
                    ):
                        result.subtasks_skipped_existing += 1
                        continue
                    if existing_sub is not None and existing_sub.status == "ambiguous":
                        result.ambiguous_count += 1
                        result.ambiguous_source_keys.append(skey)
                        continue

                    sub_status = "completed" if sub.completed else "needsAction"
                    sub_payload_hash = sha256_json(
                        {"parent": dest_task_id, "title": sub.title, "status": sub_status}
                    )
                    state.upsert_task_mapping(
                        source_key=skey,
                        source_list_id=planned_list.source_list_id,
                        source_task_id=sub.source_checklist_item_id,
                        source_parent_task_id=task.source_task_id,
                        dest_list_id=dest_list_id,
                        dest_task_id=None,
                        item_type="subtask",
                        dest_backend=plan.backend,
                        note_hash_expected=sha256_json(""),
                        recurrence_class="none",
                        status="in_flight",
                    )
                    state.record_journal(
                        run_id=run_id,
                        source_key=skey,
                        operation="create_subtask",
                        payload_hash=sub_payload_hash,
                        state="started",
                    )
                    try:
                        created_sub = client.create_task(
                            dest_list_id,
                            title=sub.title,
                            status=sub_status,
                            parent_task_id=dest_task_id,
                        )
                        dest_sub_id = str(created_sub.get("id", ""))
                        if not dest_sub_id:
                            raise DestinationError(
                                "Google Tasks returned created subtask without 'id'.",
                                ambiguous=True,
                            )
                        state.upsert_task_mapping(
                            source_key=skey,
                            source_list_id=planned_list.source_list_id,
                            source_task_id=sub.source_checklist_item_id,
                            source_parent_task_id=task.source_task_id,
                            dest_list_id=dest_list_id,
                            dest_task_id=dest_sub_id,
                            item_type="subtask",
                            dest_backend=plan.backend,
                            note_hash_expected=sha256_json(""),
                            recurrence_class="none",
                            status="created",
                        )
                        state.record_journal(
                            run_id=run_id,
                            source_key=skey,
                            operation="create_subtask",
                            payload_hash=sub_payload_hash,
                            state="succeeded",
                            http_status=200,
                            dest_id=dest_sub_id,
                        )
                        result.subtasks_created += 1
                        if pacing_seconds > 0:
                            sleep_fn(pacing_seconds)
                    except DestinationAuthError as exc:
                        result.halted_early = True
                        result.halt_reason = str(exc)
                        result.failed_count += 1
                        state.finish_run(run_id, "failed_auth")
                        return result
                    except DestinationError as exc:
                        new_state = "ambiguous" if exc.ambiguous else "failed"
                        state.upsert_task_mapping(
                            source_key=skey,
                            source_list_id=planned_list.source_list_id,
                            source_task_id=sub.source_checklist_item_id,
                            source_parent_task_id=task.source_task_id,
                            dest_list_id=dest_list_id,
                            dest_task_id=None,
                            item_type="subtask",
                            dest_backend=plan.backend,
                            note_hash_expected=sha256_json(""),
                            recurrence_class="none",
                            status=new_state,
                            last_error_code=str(exc.status_code or ""),
                            last_error_redacted=str(exc),
                        )
                        state.record_journal(
                            run_id=run_id,
                            source_key=skey,
                            operation="create_subtask",
                            payload_hash=sub_payload_hash,
                            state=new_state,
                            http_status=exc.status_code,
                        )
                        if exc.ambiguous:
                            result.ambiguous_count += 1
                            result.ambiguous_source_keys.append(skey)
                            result.halted_early = True
                            result.halt_reason = (
                                "Ambiguous subtask create failure; halting to prevent duplicates."
                            )
                            state.finish_run(run_id, "halted_ambiguous")
                            return result
                        result.failed_count += 1

        final_status = "completed" if result.failed_count == 0 else "completed_with_errors"
        state.finish_run(run_id, final_status)
        return result
    except Exception:
        state.finish_run(run_id, "crashed")
        raise
