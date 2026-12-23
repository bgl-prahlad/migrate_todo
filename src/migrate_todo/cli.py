"""CLI entry point for Microsoft To Do to Google Tasks migration."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Annotated

import httpx
import typer

from migrate_todo.auth.google import (
    GOOGLE_SCOPE_READONLY,
    GOOGLE_SCOPE_TASKS,
    GoogleAuthClient,
    GoogleAuthError,
    GoogleOAuthClientConfig,
    load_google_client_config,
)
from migrate_todo.auth.microsoft import AuthError, MicrosoftAuthClient
from migrate_todo.config import (
    MS_AUTHORITY_CONSUMERS,
    MS_REQUIRED_SCOPE,
    configure_logging,
    redact_secrets,
)
from migrate_todo.destinations.base import DestinationError
from migrate_todo.destinations.google_mcp import (
    GOOGLE_MCP_PUBLIC_URL,
    GOOGLE_MCP_SELF_URL,
    GoogleTasksMcpClient,
)
from migrate_todo.destinations.google_rest import GoogleTasksRestClient
from migrate_todo.importer.runner import run_import
from migrate_todo.models.plan import MigrationPlan, PlanBackend
from migrate_todo.probe.recurrence_probe import (
    cleanup_probe_report,
    run_dry_run_probe,
    run_schema_only_probe,
    run_synthetic_write_probe,
)
from migrate_todo.reports.inventory import (
    BackupIntegrityError,
    build_inventory,
    load_and_verify_backup,
)
from migrate_todo.reports.reconcile import verify_migration
from migrate_todo.sources.ms_todo import (
    DEFAULT_MAX_RETRY_WAIT_SECONDS,
    MAX_GRAPH_BATCH_SIZE,
    Exporter,
    GraphAPIError,
    MicrosoftGraphTodoClient,
    RetryPolicy,
)
from migrate_todo.state.store import StateStore
from migrate_todo.transform.plan_builder import build_migration_plan, write_plan_files

app = typer.Typer(
    name="migrate",
    help="Local, privacy-first CLI to back up and migrate Microsoft To Do tasks to Google Tasks.",
    no_args_is_help=True,
)


def _resolve_ms_client_id(client_id: str | None) -> str:
    resolved = (client_id or os.environ.get("MS_TODO_CLIENT_ID") or "").strip()
    if not resolved:
        typer.echo(
            "Error: Microsoft OAuth client ID required. Pass --client-id or set MS_TODO_CLIENT_ID.",
            err=True,
        )
        raise typer.Exit(code=2)
    return resolved


def _resolve_google_config(client_config_path: Path | None) -> GoogleOAuthClientConfig:
    if client_config_path is not None:
        return load_google_client_config(client_config_path)
    env_path = os.environ.get("GOOGLE_OAUTH_CLIENT_CONFIG", "").strip()
    if env_path:
        return load_google_client_config(Path(env_path))
    env_client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    if env_client_id:
        env_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip() or None
        return GoogleOAuthClientConfig(client_id=env_client_id, client_secret=env_secret)
    typer.echo(
        "Error: Google OAuth config required. Pass --google-client-config or set "
        "GOOGLE_OAUTH_CLIENT_CONFIG / GOOGLE_OAUTH_CLIENT_ID.",
        err=True,
    )
    raise typer.Exit(code=2)


def _resolve_mcp_endpoint(endpoint_mode: str) -> str:
    mode = endpoint_mode.lower()
    if mode == "v1":
        return GOOGLE_MCP_PUBLIC_URL
    if mode == "v1self":
        return GOOGLE_MCP_SELF_URL
    typer.echo("Error: --endpoint must be 'v1' or 'v1self'.", err=True)
    raise typer.Exit(code=2)


@app.command("auth-check")
def auth_check(
    provider: Annotated[
        str,
        typer.Option(
            "--provider",
            help="Provider to verify: microsoft, google, google-rest, or both.",
        ),
    ] = "microsoft",
    client_id: Annotated[
        str | None,
        typer.Option("--client-id", help="Microsoft Entra app registration client ID."),
    ] = None,
    authority: Annotated[
        str,
        typer.Option("--authority", help="MSAL authority URL for personal/common accounts."),
    ] = MS_AUTHORITY_CONSUMERS,
    use_device_code: Annotated[
        bool,
        typer.Option("--use-device-code", help="Use Microsoft device code flow."),
    ] = False,
    google_client_config: Annotated[
        Path | None,
        typer.Option(
            "--google-client-config",
            help="Path to Google Cloud Console OAuth client JSON (kept outside repo).",
        ),
    ] = None,
    endpoint: Annotated[
        str,
        typer.Option("--endpoint", help="Google Tasks MCP endpoint: v1 or v1self."),
    ] = "v1",
    verbose: Annotated[bool, typer.Option("--verbose", help="Enable debug logging.")] = False,
) -> None:
    """Verify read-only delegated permissions without reading task bodies."""
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    target = provider.lower()
    if target not in {"microsoft", "google", "google-rest", "both"}:
        typer.echo(
            "Error: --provider must be 'microsoft', 'google', 'google-rest', or 'both'.",
            err=True,
        )
        raise typer.Exit(code=2)

    if target in {"microsoft", "both"}:
        resolved_client_id = _resolve_ms_client_id(client_id)
        try:
            auth = MicrosoftAuthClient(
                client_id=resolved_client_id,
                authority=authority,
                scopes=[MS_REQUIRED_SCOPE],
                use_device_code=use_device_code,
            )
            with httpx.Client() as http:
                client = MicrosoftGraphTodoClient(token_provider=auth, transport=http)
                client.verify_tasks_access()
            summary = auth.get_account_summary()
            typer.echo("Microsoft read-only authentication OK.")
            typer.echo(f"  Account: {summary.username_masked}")
            typer.echo(f"  Account hash: {summary.home_account_id_hash}")
            typer.echo(f"  Authority: {summary.authority}")
            typer.echo(f"  Scopes: {', '.join(summary.scopes)}")
        except (AuthError, GraphAPIError, ValueError, RuntimeError) as exc:
            typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
            raise typer.Exit(code=1) from exc

    if target in {"google-rest"}:
        g_config = _resolve_google_config(google_client_config)
        try:
            with httpx.Client() as http:
                g_auth = GoogleAuthClient(
                    g_config,
                    transport=http,
                    scopes=[GOOGLE_SCOPE_READONLY],
                    backend="rest",
                )
                rest = GoogleTasksRestClient(g_auth, http)
                rest.verify_access()
            g_summary = g_auth.get_session_summary()
            typer.echo("Google Tasks REST read-only authentication OK.")
            typer.echo(f"  Client ID hash: {g_summary.client_id_hash}")
            typer.echo(f"  Scopes: {', '.join(g_summary.scopes)}")
        except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
            typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
            raise typer.Exit(code=1) from exc

    if target in {"google", "both"}:
        mcp_url = _resolve_mcp_endpoint(endpoint)
        g_config = _resolve_google_config(google_client_config)
        try:
            with httpx.Client() as http:
                g_auth = GoogleAuthClient(
                    g_config,
                    transport=http,
                    scopes=[GOOGLE_SCOPE_READONLY],
                    backend="mcp",
                )
                mcp = GoogleTasksMcpClient(g_auth, http, endpoint=mcp_url)
                caps = mcp.probe_capabilities()
            g_summary = g_auth.get_session_summary()
            typer.echo("Google Tasks MCP read-only authentication OK.")
            typer.echo(f"  Endpoint: {caps.endpoint}")
            typer.echo(f"  Client ID hash: {g_summary.client_id_hash}")
            typer.echo(f"  Scopes: {', '.join(g_summary.scopes)}")
            typer.echo(f"  Tools discovered: {len(caps.tool_names)}")
        except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
            typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
            raise typer.Exit(code=1) from exc


@app.command("export")
def export_tasks(
    output: Annotated[
        Path,
        typer.Option(
            "--output",
            help="Private directory OUTSIDE the repo where the immutable backup folder is created.",
        ),
    ],
    include_completed: Annotated[
        bool,
        typer.Option("--include-completed", help="Include completed tasks in the export."),
    ] = False,
    client_id: Annotated[
        str | None,
        typer.Option("--client-id", help="Entra app registration client ID (public client)."),
    ] = None,
    authority: Annotated[
        str,
        typer.Option("--authority", help="MSAL authority URL for personal/common accounts."),
    ] = MS_AUTHORITY_CONSUMERS,
    use_device_code: Annotated[
        bool,
        typer.Option("--use-device-code", help="Use OAuth device code flow instead of browser."),
    ] = False,
    batch_size: Annotated[
        int,
        typer.Option(
            "--batch-size",
            min=1,
            max=MAX_GRAPH_BATCH_SIZE,
            help="Graph $batch sub-requests per call (1-20; 1 disables batching).",
        ),
    ] = MAX_GRAPH_BATCH_SIZE,
    batch_pause: Annotated[
        float,
        typer.Option(
            "--batch-pause",
            min=0.0,
            help="Seconds to pause between $batch calls to reduce throttling.",
        ),
    ] = 0.25,
    max_retry_wait: Annotated[
        float,
        typer.Option(
            "--max-retry-wait",
            min=1.0,
            max=1200.0,
            help="Max seconds to wait on HTTP 429 Retry-After / backoff (default 600s / 10m).",
        ),
    ] = DEFAULT_MAX_RETRY_WAIT_SECONDS,
    allow_in_repo: Annotated[
        bool,
        typer.Option("--allow-in-repo", hidden=True, help="Override repo workspace safety guard."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Enable debug logging.")] = False,
) -> None:
    """Export all Microsoft To Do lists and tasks (read-only) to a versioned backup."""
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    resolved_client_id = _resolve_ms_client_id(client_id)

    try:
        auth = MicrosoftAuthClient(
            client_id=resolved_client_id,
            authority=authority,
            scopes=[MS_REQUIRED_SCOPE],
            use_device_code=use_device_code,
        )
        retry_policy = RetryPolicy(
            max_delay_seconds=max_retry_wait,
            batch_pause_seconds=batch_pause,
        )
        with httpx.Client() as http:
            client = MicrosoftGraphTodoClient(
                token_provider=auth,
                transport=http,
                retry_policy=retry_policy,
            )
            client.verify_tasks_access()
            summary = auth.get_account_summary()
            exporter = Exporter(
                client=client,
                account_id_hash=summary.home_account_id_hash,
                allow_in_repo=allow_in_repo,
                batch_size=batch_size,
            )
            backup_dir, manifest = exporter.run(output, include_completed=include_completed)

        typer.echo(f"Export complete: {backup_dir}")
        typer.echo(f"  Account hash: {manifest.account_id_hash}")
        typer.echo(f"  Lists: {manifest.list_count}")
        typer.echo(f"  Tasks: {manifest.task_count}")
        typer.echo(f"  Checklist items: {manifest.checklist_item_count}")
        typer.echo(f"  Linked resources: {manifest.linked_resource_count}")
        typer.echo(f"  Attachment metadata records: {manifest.attachment_meta_count}")
        typer.echo(f"  Errors: {manifest.error_count}")
        if not manifest.acl_applied and manifest.acl_note:
            typer.echo(f"  ACL warning: {manifest.acl_note}", err=True)
    except (AuthError, GraphAPIError, ValueError, FileExistsError, RuntimeError) as exc:
        typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("inspect")
def inspect_backup(
    input_dir: Annotated[
        Path,
        typer.Option("--input", help="Path to an exported backup_<timestamp> directory."),
    ],
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: markdown, json, or both."),
    ] = "markdown",
    output_file: Annotated[
        Path | None,
        typer.Option("--output", help="Optional path to write the report file."),
    ] = None,
) -> None:
    """Verify backup checksums and emit an offline, privacy-safe inventory & exception report."""
    fmt = output_format.lower()
    if fmt not in {"markdown", "json", "both"}:
        typer.echo("Error: --format must be 'markdown', 'json', or 'both'.", err=True)
        raise typer.Exit(code=2)

    try:
        _, normalized = load_and_verify_backup(input_dir)
        report = build_inventory(normalized, integrity_verified=True)
    except (BackupIntegrityError, ValueError, OSError) as exc:
        typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc

    if fmt == "json":
        rendered = report.to_json() + "\n"
    elif fmt == "markdown":
        rendered = report.to_markdown()
    else:
        rendered = report.to_markdown() + "\n```json\n" + report.to_json() + "\n```\n"

    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(rendered, encoding="utf-8")
        typer.echo(f"Report written to {output_file}")
    else:
        typer.echo(rendered, nl=False)


@app.command("probe-google")
def probe_google(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print offline scenario matrix with zero network calls."),
    ] = False,
    schema_only: Annotated[
        bool,
        typer.Option(
            "--schema-only",
            help="Read-only MCP `tools/list` schema probe (uses tasks.readonly, zero writes).",
        ),
    ] = False,
    synthetic_only: Annotated[
        bool,
        typer.Option(
            "--synthetic-only",
            help="Create isolated synthetic tasks in a disposable Google Tasks list.",
        ),
    ] = False,
    confirm_write: Annotated[
        bool,
        typer.Option("--confirm-write", help="Explicit approval required for synthetic writes."),
    ] = False,
    run_completion_check: Annotated[
        bool,
        typer.Option(
            "--run-completion-check",
            help="Also call complete_task on safe synthetic recurring tasks to observe rollover.",
        ),
    ] = False,
    cleanup: Annotated[
        bool,
        typer.Option("--cleanup", help="Delete synthetic probe list/tasks from a saved report."),
    ] = False,
    confirm_cleanup: Annotated[
        bool,
        typer.Option(
            "--confirm-cleanup",
            help="Explicit approval required for synthetic deletion.",
        ),
    ] = False,
    probe_report: Annotated[
        Path | None,
        typer.Option("--probe-report", help="Path to probe_report.json for --cleanup."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            help="Private directory OUTSIDE the repo for probe_report.json / .md.",
        ),
    ] = None,
    google_client_config: Annotated[
        Path | None,
        typer.Option(
            "--google-client-config",
            help="Path to Google Cloud Console OAuth client JSON (kept outside repo).",
        ),
    ] = None,
    endpoint: Annotated[
        str,
        typer.Option("--endpoint", help="Google Tasks MCP endpoint: v1 or v1self."),
    ] = "v1",
    allow_in_repo: Annotated[
        bool,
        typer.Option("--allow-in-repo", hidden=True, help="Override repo workspace safety guard."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Enable debug logging.")] = False,
) -> None:
    """Probe Google Tasks MCP recurrence, reminder, notes, and subtask semantics (Milestone C)."""
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    mcp_url = _resolve_mcp_endpoint(endpoint)

    selected_modes = sum([dry_run, schema_only, synthetic_only, cleanup])
    if selected_modes == 0:
        dry_run = True
    elif selected_modes > 1:
        typer.echo(
            "Error: choose only one of --dry-run, --schema-only, --synthetic-only, or --cleanup.",
            err=True,
        )
        raise typer.Exit(code=2)

    if dry_run:
        report = run_dry_run_probe(mcp_url)
        typer.echo(report.to_markdown(), nl=False)
        return

    if cleanup:
        if not confirm_cleanup:
            typer.echo(
                "Error: --cleanup requires explicit --confirm-cleanup approval.",
                err=True,
            )
            raise typer.Exit(code=2)
        if probe_report is None:
            typer.echo("Error: --cleanup requires --probe-report <probe_report.json>.", err=True)
            raise typer.Exit(code=2)
        g_config = _resolve_google_config(google_client_config)
        try:
            with httpx.Client() as http:
                g_auth = GoogleAuthClient(
                    g_config,
                    transport=http,
                    scopes=[GOOGLE_SCOPE_TASKS],
                    backend="mcp",
                )
                mcp = GoogleTasksMcpClient(g_auth, http, endpoint=mcp_url)
                res = cleanup_probe_report(mcp, probe_report)
            typer.echo(f"Cleanup complete for probe list: {res.probe_list_id}")
            typer.echo(f"  Deleted tasks: {len(res.deleted_task_ids)}")
            typer.echo(f"  Failed task deletes: {len(res.failed_task_ids)}")
            typer.echo(f"  List deleted: {res.list_deleted}")
            if res.list_delete_error:
                typer.echo(f"  List delete note: {res.list_delete_error}", err=True)
        except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
            typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
            raise typer.Exit(code=1) from exc
        return

    if schema_only:
        g_config = _resolve_google_config(google_client_config)
        try:
            with httpx.Client() as http:
                g_auth = GoogleAuthClient(
                    g_config,
                    transport=http,
                    scopes=[GOOGLE_SCOPE_READONLY],
                    backend="mcp",
                )
                mcp = GoogleTasksMcpClient(g_auth, http, endpoint=mcp_url)
                report = run_schema_only_probe(mcp, output_dir=output, allow_in_repo=allow_in_repo)
            typer.echo(report.to_markdown(), nl=False)
        except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
            typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
            raise typer.Exit(code=1) from exc
        return

    # synthetic_only write mode
    if not confirm_write:
        typer.echo(
            "Error: --synthetic-only creates test tasks and requires --confirm-write.",
            err=True,
        )
        raise typer.Exit(code=2)
    if output is None:
        typer.echo(
            "Error: --synthetic-only requires --output <private-dir> outside the repo.",
            err=True,
        )
        raise typer.Exit(code=2)
    g_config = _resolve_google_config(google_client_config)
    try:
        with httpx.Client() as http:
            g_auth = GoogleAuthClient(
                g_config,
                transport=http,
                scopes=[GOOGLE_SCOPE_TASKS],
                backend="mcp",
            )
            mcp = GoogleTasksMcpClient(g_auth, http, endpoint=mcp_url)
            run_dir, report = run_synthetic_write_probe(
                mcp,
                output_dir=output,
                run_completion_check=run_completion_check,
                allow_in_repo=allow_in_repo,
            )
        typer.echo(f"Synthetic probe complete: {run_dir}")
        typer.echo(f"  Disposable list ID: {report.probe_list_id}")
        typer.echo(f"  Tasks created: {len(report.created_task_ids)}")
        typer.echo(f"  Report: {run_dir / 'probe_report.md'}")
    except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
        typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc


def _parse_list_ids(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


@app.command("plan")
def create_plan(
    input_dir: Annotated[
        Path,
        typer.Option("--input", help="Path to verified backup_<timestamp> directory."),
    ],
    output_dir: Annotated[
        Path,
        typer.Option("--output", help="Private directory OUTSIDE the repo for plan.json/plan.md."),
    ],
    lists: Annotated[
        str | None,
        typer.Option(
            "--lists",
            help="Comma-separated source list IDs to include (pilot or subset).",
        ),
    ] = None,
    include_completed: Annotated[
        bool,
        typer.Option("--include-completed", help="Include completed tasks in the plan."),
    ] = False,
    append_metadata: Annotated[
        bool,
        typer.Option(
            "--append-metadata",
            help="Opt-in: append importance/categories/created/due/completed/recurrence metadata.",
        ),
    ] = False,
    tag_completed_done_date: Annotated[
        bool,
        typer.Option(
            "--tag-completed-done-date",
            help="Append [done YYYY-MM-DD] (or [due YYYY-MM-DD]) tag on completed task titles.",
        ),
    ] = False,
    fold_completed_checklists: Annotated[
        bool,
        typer.Option(
            "--fold-completed-checklists",
            help="Fold checklist items on completed tasks into parent notes as [ ]/[x] lines.",
        ),
    ] = False,
    default_timezone: Annotated[
        str | None,
        typer.Option(
            "--default-timezone",
            help="Fallback IANA timezone (e.g. 'Asia/Kolkata') when a source task omits TZ.",
        ),
    ] = None,
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            help="Destination backend: 'hybrid' (MCP+REST), 'rest', or 'mcp'.",
        ),
    ] = "hybrid",
    allow_in_repo: Annotated[
        bool,
        typer.Option("--allow-in-repo", hidden=True, help="Override repo workspace safety guard."),
    ] = False,
) -> None:
    """Build an offline dry-run migration plan (zero network calls, zero writes)."""
    b = backend.lower()
    if b not in {"rest", "mcp", "hybrid"}:
        typer.echo("Error: --backend must be 'hybrid', 'rest', or 'mcp'.", err=True)
        raise typer.Exit(code=2)
    chosen_backend: PlanBackend = "hybrid" if b == "hybrid" else ("mcp" if b == "mcp" else "rest")

    try:
        manifest, normalized = load_and_verify_backup(input_dir)
        plan = build_migration_plan(
            normalized,
            manifest,
            backup_manifest_path=input_dir / "manifest.json",
            backend=chosen_backend,
            selected_list_ids=_parse_list_ids(lists),
            include_completed=include_completed,
            append_metadata=append_metadata,
            tag_completed_done_date=tag_completed_done_date,
            fold_completed_checklists=fold_completed_checklists,
            default_timezone=default_timezone,
        )
        plan_json, plan_md = write_plan_files(plan, output_dir, allow_in_repo=allow_in_repo)
    except (BackupIntegrityError, ValueError, OSError) as exc:
        typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc

    s = plan.summary
    typer.echo(f"Plan created (dry-run, zero writes): {plan_json}")
    typer.echo(f"  Summary report: {plan_md}")
    typer.echo(f"  Backend: {plan.backend}")
    typer.echo(f"  Lists to create: {s.lists_to_create} (excluded: {s.lists_excluded})")
    typer.echo(
        f"  Tasks to create: {s.tasks_to_create} (REST: {s.tasks_via_rest}, MCP: {s.tasks_via_mcp})"
    )
    typer.echo(f"  Completed history planned: {s.completed_tasks_planned}")
    typer.echo(
        f"  Active recurring (native MCP): {s.recurring_tasks_native_mcp} "
        f"(held manual: {s.recurring_tasks_held})"
    )
    typer.echo(
        f"  Subtasks to create (REST): {s.subtasks_to_create} "
        f"(folded into notes: {s.subtasks_folded_into_notes})"
    )
    typer.echo(f"  Tasks held manual: {s.tasks_manual_action}")


def _run_import_or_resume(
    *,
    command_name: str,
    plan_path: Path,
    state_path: Path,
    lists: str | None,
    confirm_write: bool,
    yes: bool,
    google_client_config: Path | None,
    pacing_seconds: float,
    allow_in_repo: bool,
) -> None:
    if not confirm_write:
        typer.echo(
            f"Error: '{command_name}' writes to Google Tasks and requires --confirm-write.",
            err=True,
        )
        raise typer.Exit(code=2)

    try:
        plan = MigrationPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        typer.echo(f"Error loading plan: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc

    selected_ids = _parse_list_ids(lists)
    target_lists = [
        lst
        for lst in plan.lists
        if lst.action == "create" and (selected_ids is None or lst.source_list_id in selected_ids)
    ]
    create_tasks = sum(
        1 for lst in target_lists for t in lst.tasks if t.action == "create"
    )
    create_mcp = sum(
        1
        for lst in target_lists
        for t in lst.tasks
        if t.action == "create" and t.target_api == "mcp"
    )
    create_rest = create_tasks - create_mcp
    create_subs = sum(
        1
        for lst in target_lists
        for t in lst.tasks
        if t.action == "create"
        for st in t.subtasks
        if st.action == "create"
    )

    typer.echo(f"=== Google Tasks {command_name.upper()} Write Summary ({plan.backend}) ===")
    typer.echo(f"  Lists targeted: {len(target_lists)}")
    typer.echo(
        f"  Top-level tasks planned: {create_tasks} (REST: {create_rest}, MCP: {create_mcp})"
    )
    typer.echo(f"  Subtasks planned (REST native): {create_subs}")
    typer.echo(f"  State DB: {state_path}")
    if not yes:
        confirmation = typer.prompt("Type YES to proceed with writes to Google Tasks", default="")
        if confirmation.strip() != "YES":
            typer.echo("Aborted — no destination writes performed.")
            raise typer.Exit(code=1)

    g_config = _resolve_google_config(google_client_config)
    needs_mcp = create_mcp > 0
    try:
        with StateStore(state_path, allow_in_repo=allow_in_repo) as state, httpx.Client() as http:
            rest_auth = GoogleAuthClient(
                g_config,
                transport=http,
                scopes=[GOOGLE_SCOPE_TASKS],
                backend="rest",
            )
            g_summary = rest_auth.get_session_summary()
            rest = GoogleTasksRestClient(rest_auth, http)
            mcp_client: GoogleTasksMcpClient | None = None
            if needs_mcp:
                mcp_auth = GoogleAuthClient(
                    g_config,
                    transport=http,
                    scopes=[GOOGLE_SCOPE_TASKS],
                    backend="mcp",
                )
                mcp_client = GoogleTasksMcpClient(
                    mcp_auth,
                    http,
                    endpoint=GOOGLE_MCP_PUBLIC_URL,
                )
            res = run_import(
                plan,
                rest,
                state,
                mcp_client=mcp_client,
                dest_account_hash=g_summary.client_id_hash,
                plan_path=plan_path,
                only_list_ids=selected_ids,
                command=command_name,
                pacing_seconds=pacing_seconds,
            )
    except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
        typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"{command_name.capitalize()} run {res.run_id} finished.")
    typer.echo(
        f"  Lists created: {res.lists_created} (skipped existing: {res.lists_skipped_existing})"
    )
    typer.echo(
        f"  Tasks created: {res.tasks_created} "
        f"(REST: {res.tasks_created_rest}, MCP: {res.tasks_created_mcp}, "
        f"skipped existing: {res.tasks_skipped_existing})"
    )
    typer.echo(
        f"  Subtasks created: {res.subtasks_created} "
        f"(skipped existing: {res.subtasks_skipped_existing})"
    )
    typer.echo(f"  Ambiguous: {res.ambiguous_count} | Failed: {res.failed_count}")
    if res.halted_early:
        typer.echo(f"  HALTED EARLY: {res.halt_reason}", err=True)
        raise typer.Exit(code=1)


@app.command("import")
def import_plan(
    plan: Annotated[Path, typer.Option("--plan", help="Path to plan.json.")],
    state: Annotated[
        Path,
        typer.Option("--state", help="Path to SQLite state DB OUTSIDE the repo."),
    ],
    lists: Annotated[
        str | None,
        typer.Option("--lists", help="Comma-separated source list IDs for pilot/subset import."),
    ] = None,
    confirm_write: Annotated[
        bool,
        typer.Option("--confirm-write", help="Explicit approval required to write Google Tasks."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Skip interactive YES prompt (requires --confirm-write)."),
    ] = False,
    google_client_config: Annotated[
        Path | None,
        typer.Option("--google-client-config", help="Google OAuth client JSON path."),
    ] = None,
    pacing_seconds: Annotated[
        float,
        typer.Option("--pacing", min=0.0, help="Pause in seconds between create calls."),
    ] = 0.05,
    allow_in_repo: Annotated[
        bool,
        typer.Option("--allow-in-repo", hidden=True, help="Override repo workspace safety guard."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Enable debug logging.")] = False,
) -> None:
    """Import a planned pilot or full set of lists/tasks into Google Tasks REST v1."""
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    _run_import_or_resume(
        command_name="import",
        plan_path=plan,
        state_path=state,
        lists=lists,
        confirm_write=confirm_write,
        yes=yes,
        google_client_config=google_client_config,
        pacing_seconds=pacing_seconds,
        allow_in_repo=allow_in_repo,
    )


@app.command("resume")
def resume_plan(
    plan: Annotated[Path, typer.Option("--plan", help="Path to plan.json.")],
    state: Annotated[
        Path,
        typer.Option("--state", help="Path to SQLite state DB OUTSIDE the repo."),
    ],
    lists: Annotated[
        str | None,
        typer.Option("--lists", help="Comma-separated source list IDs to resume."),
    ] = None,
    confirm_write: Annotated[
        bool,
        typer.Option("--confirm-write", help="Explicit approval required to resume writes."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Skip interactive YES prompt (requires --confirm-write)."),
    ] = False,
    google_client_config: Annotated[
        Path | None,
        typer.Option("--google-client-config", help="Google OAuth client JSON path."),
    ] = None,
    pacing_seconds: Annotated[
        float,
        typer.Option("--pacing", min=0.0, help="Pause in seconds between create calls."),
    ] = 0.05,
    allow_in_repo: Annotated[
        bool,
        typer.Option("--allow-in-repo", hidden=True, help="Override repo workspace safety guard."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Enable debug logging.")] = False,
) -> None:
    """Resume an interrupted import without duplicating confirmed items."""
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    _run_import_or_resume(
        command_name="resume",
        plan_path=plan,
        state_path=state,
        lists=lists,
        confirm_write=confirm_write,
        yes=yes,
        google_client_config=google_client_config,
        pacing_seconds=pacing_seconds,
        allow_in_repo=allow_in_repo,
    )


@app.command("verify")
def verify_plan(
    plan: Annotated[Path, typer.Option("--plan", help="Path to plan.json.")],
    state: Annotated[
        Path,
        typer.Option("--state", help="Path to SQLite state DB OUTSIDE the repo."),
    ],
    lists: Annotated[
        str | None,
        typer.Option("--lists", help="Comma-separated source list IDs to verify."),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Output format: markdown or json."),
    ] = "markdown",
    output_file: Annotated[
        Path | None,
        typer.Option("--output", help="Optional path to save the reconciliation report."),
    ] = None,
    google_client_config: Annotated[
        Path | None,
        typer.Option("--google-client-config", help="Google OAuth client JSON path."),
    ] = None,
    allow_in_repo: Annotated[
        bool,
        typer.Option("--allow-in-repo", hidden=True, help="Override repo workspace safety guard."),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", help="Enable debug logging.")] = False,
) -> None:
    """Read Google Tasks (showCompleted=true, showHidden=true) and reconcile against state."""
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    fmt = output_format.lower()
    if fmt not in {"markdown", "json"}:
        typer.echo("Error: --format must be 'markdown' or 'json'.", err=True)
        raise typer.Exit(code=2)

    try:
        loaded_plan = MigrationPlan.model_validate_json(plan.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        typer.echo(f"Error loading plan: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc

    g_config = _resolve_google_config(google_client_config)
    try:
        with StateStore(state, allow_in_repo=allow_in_repo) as st, httpx.Client() as http:
            g_auth = GoogleAuthClient(
                g_config,
                transport=http,
                scopes=[GOOGLE_SCOPE_READONLY],
                backend="rest",
            )
            rest = GoogleTasksRestClient(g_auth, http)
            mcp_client: GoogleTasksMcpClient | None = None
            if loaded_plan.backend in {"hybrid", "mcp"}:
                mcp_auth = GoogleAuthClient(
                    g_config,
                    transport=http,
                    scopes=[GOOGLE_SCOPE_READONLY],
                    backend="mcp",
                )
                mcp_client = GoogleTasksMcpClient(
                    mcp_auth,
                    http,
                    endpoint=GOOGLE_MCP_PUBLIC_URL,
                )
            report = verify_migration(
                loaded_plan,
                rest,
                st,
                mcp_client=mcp_client,
                only_list_ids=_parse_list_ids(lists),
            )
    except (GoogleAuthError, DestinationError, ValueError, OSError, RuntimeError) as exc:
        typer.echo(f"Error: {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=1) from exc

    rendered = report.to_json() + "\n" if fmt == "json" else report.to_markdown()
    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(rendered, encoding="utf-8")
        typer.echo(f"Verification report written to {output_file}")
    else:
        typer.echo(rendered, nl=False)


if __name__ == "__main__":
    app()
