"""Synthetic Google Tasks MCP recurrence and scheduling probe (spec §7, Milestone C)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from migrate_todo.config import (
    SCHEMA_VERSION,
    TOOL_VERSION,
    ensure_not_inside_repo,
    harden_directory_permissions,
    redact_secrets,
)
from migrate_todo.destinations.base import DestinationError, McpCapabilities
from migrate_todo.destinations.google_mcp import GoogleTasksMcpClient, McpToolError

PROBE_LIST_PREFIX = "[SYNTHETIC-PROBE] migrate_todo "

ProbeMode = Literal["dry_run", "schema_only", "synthetic_write"]
ProbeStatus = Literal[
    "planned_dry_run",
    "schema_unsupported",
    "manual_only",
    "created_pending_ui",
    "completed_pending_ui",
    "failed",
    "ambiguous",
]


class ProbeScenarioSpec(BaseModel):
    """Definition of one isolated synthetic test case covering spec §7."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: str
    spec_ref: str
    title: str
    description: str
    scheduled_date: str | None = None
    scheduled_time: str | None = None
    recurrence_candidate: dict[str, Any] | None = None
    create_subtask_title: str | None = None
    supports_completion_test: bool = False
    mark_completed_after_create: bool = False
    requires_schema_keys: list[str] = Field(default_factory=list)
    ui_check_instructions: str


class ProbeScenarioResult(BaseModel):
    """Recorded execution result for one synthetic probe scenario."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: str
    spec_ref: str
    title: str
    status: ProbeStatus
    classification: Literal[
        "unverified_pending_ui",
        "native_verified",
        "approximated_with_consent",
        "unsupported",
    ] = "unverified_pending_ui"
    missing_schema_keys: list[str] = Field(default_factory=list)
    request_arguments: dict[str, Any] = Field(default_factory=dict)
    created_task_id: str | None = None
    created_subtask_id: str | None = None
    create_response: Any = None
    get_task_response: Any = None
    subtask_response: Any = None
    complete_response: Any = None
    post_complete_tasks: Any = None
    error: str | None = None
    ui_check_instructions: str


class ProbeReport(BaseModel):
    """Full machine-readable & Markdown-renderable Milestone C probe report."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = SCHEMA_VERSION
    tool_version: str = TOOL_VERSION
    generated_at_utc: datetime
    mode: ProbeMode
    endpoint: str
    probe_list_id: str | None = None
    probe_list_title: str | None = None
    capabilities: McpCapabilities | None = None
    discovered_recurrence_keys: list[str] = Field(default_factory=list)
    completion_check_executed: bool = False
    scenarios: list[ProbeScenarioResult] = Field(default_factory=list)
    created_task_ids: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2, ensure_ascii=False)

    def to_markdown(self) -> str:
        lines = [
            "# Milestone C: Google Tasks MCP Recurrence & Scheduling Probe Report",
            "",
            f"- **Generated at (UTC):** `{self.generated_at_utc.isoformat()}`",
            f"- **Mode:** `{self.mode}`",
            f"- **Endpoint:** `{self.endpoint}`",
            f"- **Disposable list:** `{self.probe_list_title or '-'}` "
            f"(ID: `{self.probe_list_id or '-'}`)",
            f"- **Completion rollover check run:** `{self.completion_check_executed}`",
            "",
        ]
        if self.capabilities is not None:
            caps = self.capabilities
            lines.extend(
                [
                    "## Discovered MCP Capabilities (`tools/list`)",
                    "",
                    f"- **Protocol version:** `{caps.protocol_version or 'unknown'}`",
                    f"- **Tools ({len(caps.tool_names)}):** "
                    + ", ".join(f"`{t}`" for t in caps.tool_names),
                    f"- **Supports delete (`v1` vs `v1self`):** "
                    f"task=`{caps.supports_delete_task}`, list=`{caps.supports_delete_task_list}`",
                    "- **`create_task` fields:** "
                    + (", ".join(f"`{f}`" for f in caps.create_task_fields) or "_none_"),
                    "- **`recurrenceRule` keys found:** "
                    + (", ".join(f"`{k}`" for k in self.discovered_recurrence_keys) or "_none_"),
                    "",
                ]
            )
            if caps.notes:
                lines.extend([f"- Note: {n}" for n in caps.notes] + [""])

        lines.extend(
            [
                "## Scenario Matrix",
                "",
                "| ID | Spec | Status | Classification | Task ID | Missing Schema Keys |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for res in self.scenarios:
            missing = ", ".join(f"`{k}`" for k in res.missing_schema_keys) or "-"
            tid = f"`{res.created_task_id}`" if res.created_task_id else "-"
            lines.append(
                f"| `{res.scenario_id}` | {res.spec_ref} | `{res.status}` | "
                f"`{res.classification}` | {tid} | {missing} |"
            )

        lines.extend(
            [
                "",
                "## Manual Verification Checklist (Google Tasks Web & Android)",
                "",
                "No rule may be promoted to `native_verified` until inspected in **both** clients:",
                "",
            ]
        )
        for res in self.scenarios:
            lines.append(f"### `{res.scenario_id}` — {res.title}")
            lines.append(f"- [ ] Web UI matches expected behavior: {res.ui_check_instructions}")
            lines.append(
                f"- [ ] Android app matches expected behavior: {res.ui_check_instructions}"
            )
            if res.error:
                lines.append(f"- Recorded note/error: `{res.error}`")
            lines.append("")

        if self.notes:
            lines.extend(["## Notes", ""] + [f"- {n}" for n in self.notes] + [""])

        if self.probe_list_id and self.created_task_ids:
            lines.extend(
                [
                    "## Cleanup",
                    "",
                    "To remove **only** the synthetic probe list/tasks created in this run "
                    "(requires separate explicit approval):",
                    "",
                    "```powershell",
                    "migrate probe-google --cleanup --probe-report <path-to-probe_report.json> "
                    "--confirm-cleanup",
                    "```",
                    "",
                ]
            )
        return "\n".join(lines)


class ProbeCleanupResult(BaseModel):
    """Summary of an explicitly approved synthetic probe cleanup."""

    model_config = ConfigDict(extra="forbid")

    probe_list_id: str | None = None
    deleted_task_ids: list[str] = Field(default_factory=list)
    failed_task_ids: dict[str, str] = Field(default_factory=dict)
    list_deleted: bool = False
    list_delete_error: str | None = None


def _collect_schema_keys(node: Any) -> set[str]:
    """Recursively gather property keys inside a JSON schema dict."""
    keys: set[str] = set()
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            keys.update(str(k) for k in props)
            for sub in props.values():
                keys.update(_collect_schema_keys(sub))
        for container_key in ("anyOf", "oneOf", "allOf"):
            items = node.get(container_key)
            if isinstance(items, list):
                for item in items:
                    keys.update(_collect_schema_keys(item))
        if isinstance(node.get("items"), dict):
            keys.update(_collect_schema_keys(node["items"]))
    return keys


def _extract_entity_id(payload: Any) -> str | None:
    """Extract task or list ID from common MCP response shapes."""
    if not isinstance(payload, dict):
        return None
    for key in ("id", "taskId", "taskListId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("task", "taskList"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_entity_id(nested)
            if found:
                return found
    return None


def _find_missing_keys(required: list[str], available: set[str]) -> list[str]:
    """Match required semantic keys case-insensitively against schema keys (supports `a|b`)."""
    lower_map = {k.lower() for k in available}
    missing: list[str] = []
    for req in required:
        options = [opt.strip().lower() for opt in req.split("|")]
        if not any(opt in lower_map for opt in options):
            missing.append(req)
    return missing


def _next_weekday(start: date, target_weekday: int) -> date:
    """Return first date >= `start` matching Python weekday (0=Monday..6=Sunday)."""
    delta = (target_weekday - start.weekday()) % 7
    return start + timedelta(days=delta)


def build_probe_scenarios(base_date: date) -> list[ProbeScenarioSpec]:
    """Return the synthetic probe suite covering spec §7 items 1-8 plus relative monthly."""
    future = base_date + timedelta(days=2)
    overdue = base_date - timedelta(days=10)
    end_date = base_date + timedelta(days=60)
    dst_spring = date(base_date.year + 1 if base_date.month > 3 else base_date.year, 3, 14)

    return [
        ProbeScenarioSpec(
            scenario_id="weekly_fixed_weekday",
            spec_ref="§7.1",
            title="[SYNTHETIC] Weekly every Monday",
            description="Synthetic probe §7.1: fixed weekday recurrence.",
            scheduled_date=_next_weekday(future, 0).isoformat(),
            recurrence_candidate={"weeklySchedule": {"daysOfWeek": ["MONDAY"]}},
            requires_schema_keys=["weeklySchedule"],
            ui_check_instructions="Confirm repeats weekly on Monday only.",
        ),
        ProbeScenarioSpec(
            scenario_id="monthly_fixed_date",
            spec_ref="§7.2",
            title="[SYNTHETIC] Monthly on the 15th",
            description="Synthetic probe §7.2: fixed calendar date recurrence.",
            scheduled_date=future.isoformat(),
            recurrence_candidate={"monthlySchedule": {"dayOfMonth": 15}},
            requires_schema_keys=["monthlySchedule", "dayOfMonth"],
            ui_check_instructions="Confirm repeats monthly on day 15.",
        ),
        ProbeScenarioSpec(
            scenario_id="every_n_days_scheduled",
            spec_ref="§7.3a",
            title="[SYNTHETIC] Every 3 days (scheduled)",
            description="Synthetic probe §7.3a: interval > 1 daily recurrence.",
            scheduled_date=future.isoformat(),
            recurrence_candidate={"interval": 3, "dailySchedule": {}},
            requires_schema_keys=["interval", "dailySchedule|daily"],
            ui_check_instructions="Confirm next occurrence advances by 3 days from scheduled date.",
        ),
        ProbeScenarioSpec(
            scenario_id="every_n_months_scheduled",
            spec_ref="§7.3b",
            title="[SYNTHETIC] Every 2 months (scheduled)",
            description="Synthetic probe §7.3b: interval > 1 monthly recurrence.",
            scheduled_date=future.isoformat(),
            recurrence_candidate={"interval": 2, "monthlySchedule": {"dayOfMonth": 15}},
            requires_schema_keys=["interval", "monthlySchedule"],
            ui_check_instructions="Confirm next occurrence advances by 2 months.",
        ),
        ProbeScenarioSpec(
            scenario_id="after_completion",
            spec_ref="§7.4",
            title="[SYNTHETIC] N days after actual completion",
            description="Synthetic probe §7.4: completion-based regeneration hypothesis.",
            scheduled_date=future.isoformat(),
            recurrence_candidate=None,
            requires_schema_keys=[
                "afterCompletion|completionBased|repeatAfterCompletion|regenerate"
            ],
            ui_check_instructions=(
                "Confirm unsupported unless live schema exposes completion-based recurrence."
            ),
        ),
        ProbeScenarioSpec(
            scenario_id="ending_count",
            spec_ref="§7.5a",
            title="[SYNTHETIC] Weekly ending after 4 occurrences",
            description="Synthetic probe §7.5a: recurrence ending after count.",
            scheduled_date=_next_weekday(future, 2).isoformat(),
            recurrence_candidate={
                "weeklySchedule": {"daysOfWeek": ["WEDNESDAY"]},
                "countLimit": 4,
            },
            requires_schema_keys=[
                "weeklySchedule",
                "countLimit|count|occurrences|numberOfOccurrences|end",
            ],
            ui_check_instructions="Confirm UI shows end-after-4 occurrences.",
        ),
        ProbeScenarioSpec(
            scenario_id="ending_date",
            spec_ref="§7.5b",
            title="[SYNTHETIC] Weekly ending on fixed date",
            description="Synthetic probe §7.5b: recurrence ending on date.",
            scheduled_date=_next_weekday(future, 4).isoformat(),
            recurrence_candidate={
                "weeklySchedule": {"daysOfWeek": ["FRIDAY"]},
                "endDate": end_date.isoformat(),
            },
            requires_schema_keys=["weeklySchedule", "endDate|until|end"],
            ui_check_instructions=f"Confirm UI shows end date {end_date.isoformat()}.",
        ),
        ProbeScenarioSpec(
            scenario_id="overdue_completed_late",
            spec_ref="§7.6",
            title="[SYNTHETIC] Overdue weekly completed late",
            description="Synthetic probe §7.6: observe rollover when completing past-due task.",
            scheduled_date=overdue.isoformat(),
            recurrence_candidate={
                "weeklySchedule": {"daysOfWeek": [overdue.strftime("%A").upper()]}
            },
            supports_completion_test=True,
            requires_schema_keys=["weeklySchedule"],
            ui_check_instructions=(
                "Complete occurrence late and record whether next date skips to future "
                "or advances by +7 days from old overdue date."
            ),
        ),
        ProbeScenarioSpec(
            scenario_id="recurring_with_notes",
            spec_ref="§7.7a",
            title="[SYNTHETIC] Recurring weekly with notes",
            description="LINE 1\nLINE 2 — Synthetic note with Unicode 🧾 مرحبا नमस्ते",
            scheduled_date=_next_weekday(future, 1).isoformat(),
            recurrence_candidate={"weeklySchedule": {"daysOfWeek": ["TUESDAY"]}},
            supports_completion_test=True,
            requires_schema_keys=["weeklySchedule"],
            ui_check_instructions="Confirm notes survive creation and occurrence completion.",
        ),
        ProbeScenarioSpec(
            scenario_id="recurring_with_subtask",
            spec_ref="§7.7b",
            title="[SYNTHETIC] Recurring weekly with subtask",
            description="Synthetic probe §7.7b: test subtask under recurring task.",
            scheduled_date=_next_weekday(future, 3).isoformat(),
            recurrence_candidate={"weeklySchedule": {"daysOfWeek": ["THURSDAY"]}},
            create_subtask_title="[SYNTHETIC] Subtask under recurring parent",
            supports_completion_test=True,
            requires_schema_keys=["weeklySchedule"],
            ui_check_instructions=(
                "Confirm subtask attaches under recurring task and check whether it "
                "rolls over or disappears after parent completion."
            ),
        ),
        ProbeScenarioSpec(
            scenario_id="reminder_tz_dst",
            spec_ref="§7.8",
            title="[SYNTHETIC] Timed reminder across DST boundary",
            description="Synthetic probe §7.8: check scheduledTime timezone & DST display.",
            scheduled_date=dst_spring.isoformat(),
            scheduled_time="09:30:00",
            recurrence_candidate=None,
            requires_schema_keys=[],
            ui_check_instructions=(
                f"Verify {dst_spring.isoformat()} 09:30 displays at local 09:30 (not UTC-shifted) "
                "on both Web and Android, and triggers notification at expected time."
            ),
        ),
        ProbeScenarioSpec(
            scenario_id="relative_monthly_second_wed",
            spec_ref="§5.9",
            title="[SYNTHETIC] 2nd Wednesday monthly",
            description="Relative monthly recurrence via MonthlyDayOfWeek.",
            scheduled_date=future.isoformat(),
            recurrence_candidate={
                "monthlySchedule": {
                    "monthlyDayOfWeek": {"dayOfWeek": "WEDNESDAY", "weekNumber": 2}
                }
            },
            requires_schema_keys=["monthlySchedule", "monthlyDayOfWeek"],
            ui_check_instructions="Confirm repeats on 2nd Wednesday of every month.",
        ),
        ProbeScenarioSpec(
            scenario_id="completed_with_metadata_only",
            spec_ref="hist-A",
            title="[SYNTHETIC] Completed task (metadata only)",
            description=(
                "Synthetic historical note body.\n\n"
                "---\n[MS To Do metadata]\n"
                "Created: 2025-10-01\n"
                "Due: 2025-11-05\n"
                "Completed: 2025-11-06 19:15 (Asia/Kolkata)\n"
                "Source recurrence: pattern=absoluteMonthly, interval=1, dayOfMonth=5"
            ),
            scheduled_date="2025-11-05",
            mark_completed_after_create=True,
            ui_check_instructions=(
                "Expand Completed section on Web & Android: check whether original due date "
                "2025-11-05 is visible without opening the task, and confirm metadata block "
                "is readable inside notes."
            ),
        ),
        ProbeScenarioSpec(
            scenario_id="completed_with_due_title_tag",
            spec_ref="hist-B1",
            title="[SYNTHETIC] Completed recurring bill [due 2025-11-05]",
            description=(
                "Synthetic historical recurring instance (with due date).\n\n"
                "---\n[MS To Do metadata]\n"
                "Created: 2025-10-01\n"
                "Due: 2025-11-05\n"
                "Completed: 2025-11-06 19:15 (Asia/Kolkata)\n"
                "Source recurrence: pattern=absoluteMonthly, interval=1, dayOfMonth=5"
            ),
            scheduled_date="2025-11-05",
            mark_completed_after_create=True,
            ui_check_instructions=(
                "Expand Completed section on Web & Android: verify `[due 2025-11-05]` makes "
                "the instance easy to identify at a glance alongside `Completed: <today>`."
            ),
        ),
        ProbeScenarioSpec(
            scenario_id="completed_with_done_title_tag",
            spec_ref="hist-B2",
            title="[SYNTHETIC] Completed unscheduled task [done 2025-09-18]",
            description=(
                "Synthetic historical task with no original due date.\n\n"
                "---\n[MS To Do metadata]\n"
                "Created: 2025-09-10\n"
                "Completed: 2025-09-18 11:40 (Asia/Kolkata)"
            ),
            mark_completed_after_create=True,
            ui_check_instructions=(
                "Expand Completed section on Web & Android: verify `[done 2025-09-18]` "
                "preserves original completion date cleanly at a glance."
            ),
        ),
    ]


def _write_probe_report_files(report: ProbeReport, output_dir: Path) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "probe_report.json"
    md_path = output_dir / "probe_report.md"
    json_path.write_text(report.to_json() + "\n", encoding="utf-8")
    md_path.write_text(report.to_markdown(), encoding="utf-8")
    return json_path, md_path


def run_dry_run_probe(
    endpoint: str,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> ProbeReport:
    """Build an offline probe matrix with zero network calls."""
    now = (now_fn or (lambda: datetime.now(UTC)))().astimezone(UTC)
    scenarios = build_probe_scenarios(now.date())
    results = [
        ProbeScenarioResult(
            scenario_id=s.scenario_id,
            spec_ref=s.spec_ref,
            title=s.title,
            status="planned_dry_run",
            classification="unverified_pending_ui",
            ui_check_instructions=s.ui_check_instructions,
        )
        for s in scenarios
    ]
    return ProbeReport(
        generated_at_utc=now,
        mode="dry_run",
        endpoint=endpoint,
        scenarios=results,
        notes=[
            "Dry-run only: zero network requests executed.",
            "Run `--schema-only` first (uses `tasks.readonly`, zero writes) to verify "
            "Google Tasks MCP access and inspect the live `recurrenceRule` schema.",
        ],
    )


def run_schema_only_probe(
    client: GoogleTasksMcpClient,
    *,
    output_dir: Path | None = None,
    allow_in_repo: bool = False,
    now_fn: Callable[[], datetime] | None = None,
) -> ProbeReport:
    """Call `initialize` + `tools/list` only (zero task writes) and evaluate scenario coverage."""
    now = (now_fn or (lambda: datetime.now(UTC)))().astimezone(UTC)
    caps = client.probe_capabilities()
    available_keys = _collect_schema_keys(caps.recurrence_rule_schema) | set(
        caps.create_task_fields
    )
    scenarios = build_probe_scenarios(now.date())

    results: list[ProbeScenarioResult] = []
    for spec in scenarios:
        missing = _find_missing_keys(spec.requires_schema_keys, available_keys)
        if spec.scenario_id == "reminder_tz_dst" and not caps.has_scheduled_time:
            missing.append("scheduledTime")
        if missing:
            status: ProbeStatus = "schema_unsupported"
            classification: Literal["unverified_pending_ui", "unsupported"] = "unsupported"
        else:
            status = "planned_dry_run"
            classification = "unverified_pending_ui"
        results.append(
            ProbeScenarioResult(
                scenario_id=spec.scenario_id,
                spec_ref=spec.spec_ref,
                title=spec.title,
                status=status,
                classification=classification,
                missing_schema_keys=missing,
                ui_check_instructions=spec.ui_check_instructions,
            )
        )

    report = ProbeReport(
        generated_at_utc=now,
        mode="schema_only",
        endpoint=client.endpoint,
        capabilities=caps,
        discovered_recurrence_keys=sorted(_collect_schema_keys(caps.recurrence_rule_schema)),
        scenarios=results,
        notes=[
            "Schema-only mode executed: zero lists or tasks were created or modified.",
            "Payload shapes for `--synthetic-only` should be checked against "
            "`capabilities.recurrence_rule_schema` before writing.",
        ],
    )
    if output_dir is not None:
        if not allow_in_repo:
            ensure_not_inside_repo(output_dir)
        run_dir = output_dir.resolve() / f"probe_schema_{now.strftime('%Y-%m-%dT%H-%M-%SZ')}"
        _write_probe_report_files(report, run_dir)
        harden_directory_permissions(run_dir)
    return report


def run_synthetic_write_probe(
    client: GoogleTasksMcpClient,
    *,
    output_dir: Path,
    run_completion_check: bool = False,
    allow_in_repo: bool = False,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[Path, ProbeReport]:
    """Create isolated synthetic tasks in a disposable list and record exact API responses."""
    if not allow_in_repo:
        ensure_not_inside_repo(output_dir)

    now = (now_fn or (lambda: datetime.now(UTC)))().astimezone(UTC)
    stamp = now.strftime("%Y-%m-%dT%H-%M-%SZ")
    caps = client.probe_capabilities()
    rec_keys = _collect_schema_keys(caps.recurrence_rule_schema)
    available_keys = rec_keys | set(caps.create_task_fields)

    list_title = f"{PROBE_LIST_PREFIX}{stamp}"
    list_resp = client.create_task_list(list_title)
    probe_list_id = _extract_entity_id(list_resp)
    if not probe_list_id:
        raise McpToolError(
            "create_task_list succeeded but no list ID could be extracted from response."
        )

    scenarios = build_probe_scenarios(now.date())
    results: list[ProbeScenarioResult] = []
    created_task_ids: list[str] = []

    for spec in scenarios:
        missing = _find_missing_keys(spec.requires_schema_keys, available_keys)
        if spec.scenario_id == "reminder_tz_dst" and not caps.has_scheduled_time:
            missing.append("scheduledTime")
        if missing:
            results.append(
                ProbeScenarioResult(
                    scenario_id=spec.scenario_id,
                    spec_ref=spec.spec_ref,
                    title=spec.title,
                    status="schema_unsupported",
                    classification="unsupported",
                    missing_schema_keys=missing,
                    error=f"Live MCP schema missing required key(s): {', '.join(missing)}",
                    ui_check_instructions=spec.ui_check_instructions,
                )
            )
            continue

        if spec.scenario_id == "after_completion":
            results.append(
                ProbeScenarioResult(
                    scenario_id=spec.scenario_id,
                    spec_ref=spec.spec_ref,
                    title=spec.title,
                    status="manual_only",
                    classification="unsupported",
                    ui_check_instructions=spec.ui_check_instructions,
                )
            )
            continue

        args: dict[str, Any] = {
            "taskListId": probe_list_id,
            "title": spec.title,
            "description": spec.description,
        }
        if spec.scheduled_date and caps.has_scheduled_date:
            args["scheduledDate"] = spec.scheduled_date
        if spec.scheduled_time and caps.has_scheduled_time:
            args["scheduledTime"] = spec.scheduled_time
        if "timeZone" in caps.create_task_fields and spec.scheduled_date:
            args["timeZone"] = (
                "America/New_York" if spec.scenario_id == "reminder_tz_dst" else "Asia/Kolkata"
            )
        if spec.recurrence_candidate is not None and caps.has_recurrence_rule:
            args["recurrenceRule"] = spec.recurrence_candidate

        res = ProbeScenarioResult(
            scenario_id=spec.scenario_id,
            spec_ref=spec.spec_ref,
            title=spec.title,
            status="failed",
            classification="unverified_pending_ui",
            request_arguments=args,
            ui_check_instructions=spec.ui_check_instructions,
        )

        try:
            create_resp = client.create_task(args)
            res.create_response = create_resp
            task_id = _extract_entity_id(create_resp)
            res.created_task_id = task_id
            if task_id:
                created_task_ids.append(task_id)
                res.get_task_response = client.get_task(task_id, task_list_id=probe_list_id)
            res.status = "created_pending_ui"

            if task_id and spec.create_subtask_title:
                if caps.has_parent_task_id:
                    sub_resp = client.create_task(
                        {
                            "taskListId": probe_list_id,
                            "parentTaskId": task_id,
                            "title": spec.create_subtask_title,
                        }
                    )
                    res.subtask_response = sub_resp
                    sub_id = _extract_entity_id(sub_resp)
                    res.created_subtask_id = sub_id
                    if sub_id:
                        created_task_ids.append(sub_id)
                else:
                    res.error = "parentTaskId not exposed in live create_task schema."

            if task_id and spec.mark_completed_after_create:
                res.complete_response = client.complete_task(task_id, task_list_id=probe_list_id)
                res.get_task_response = client.get_task(task_id, task_list_id=probe_list_id)
                res.status = "completed_pending_ui"
            elif run_completion_check and task_id and spec.supports_completion_test:
                res.complete_response = client.complete_task(task_id, task_list_id=probe_list_id)
                res.post_complete_tasks = client.list_tasks(probe_list_id)
                res.status = "completed_pending_ui"
        except McpToolError as exc:
            res.status = "ambiguous" if exc.ambiguous else "failed"
            res.error = redact_secrets(str(exc))
        except DestinationError as exc:
            res.status = "failed"
            res.error = redact_secrets(str(exc))

        results.append(res)

    report = ProbeReport(
        generated_at_utc=now,
        mode="synthetic_write",
        endpoint=client.endpoint,
        probe_list_id=probe_list_id,
        probe_list_title=list_title,
        capabilities=caps,
        discovered_recurrence_keys=sorted(rec_keys),
        completion_check_executed=run_completion_check,
        scenarios=results,
        created_task_ids=created_task_ids,
        notes=[
            "No task was automatically deleted. Inspect the synthetic list in Google Tasks "
            "web and Android before approving cleanup.",
        ],
    )
    run_dir = output_dir.resolve() / f"probe_{stamp}"
    _write_probe_report_files(report, run_dir)
    harden_directory_permissions(run_dir)
    return run_dir, report


def cleanup_probe_report(
    client: GoogleTasksMcpClient,
    report_path: Path,
) -> ProbeCleanupResult:
    """Delete ONLY the disposable synthetic probe list & tasks recorded in `probe_report.json`."""
    report = ProbeReport.model_validate_json(report_path.read_text(encoding="utf-8"))
    if not report.probe_list_id or not report.probe_list_title:
        raise ValueError("Probe report does not record a disposable probe list to clean up.")
    if not report.probe_list_title.startswith(PROBE_LIST_PREFIX):
        raise ValueError(
            f"Refusing to delete list '{report.probe_list_title}': "
            f"title does not start with '{PROBE_LIST_PREFIX}'."
        )

    result = ProbeCleanupResult(probe_list_id=report.probe_list_id)
    for task_id in report.created_task_ids:
        try:
            client.delete_task(task_id, task_list_id=report.probe_list_id)
            result.deleted_task_ids.append(task_id)
        except McpToolError as exc:
            result.failed_task_ids[task_id] = redact_secrets(str(exc))

    supports_list_delete = (
        report.capabilities.supports_delete_task_list if report.capabilities is not None else True
    )
    if supports_list_delete:
        try:
            client.delete_task_list(report.probe_list_id)
            result.list_deleted = True
        except McpToolError as exc:
            result.list_delete_error = redact_secrets(str(exc))
    else:
        result.list_delete_error = (
            "Endpoint does not expose delete_task_list; delete the empty probe list manually."
        )

    return result
