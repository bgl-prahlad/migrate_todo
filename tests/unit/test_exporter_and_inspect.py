"""End-to-end tests for Exporter, tamper detection, error isolation, inventory, and CLI."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from typer.testing import CliRunner

from conftest import FakeResponse, FakeTokenProvider, SequenceTransport, load_synthetic_graph
from migrate_todo.cli import app
from migrate_todo.reports.inventory import (
    BackupIntegrityError,
    build_inventory,
    load_and_verify_backup,
)
from migrate_todo.sources.ms_todo import Exporter, MicrosoftGraphTodoClient

BASE = "https://graph.microsoft.com/v1.0"


def _build_fixture_transport(
    data: dict[str, Any],
    *,
    fail_attachments_for: set[str] | None = None,
) -> SequenceTransport:
    responses: dict[str, list[FakeResponse]] = {
        f"{BASE}/me/todo/lists?%24top=1&%24select=id": [
            FakeResponse(200, {"value": [{"id": "list-default"}]})
        ],
        f"{BASE}/me/todo/lists": [FakeResponse(200, {"value": data["lists"]})],
    }
    for lst in data["lists"]:
        lid = lst["id"]
        enc_lid = quote(lid, safe="")
        all_tasks = data["tasks"].get(lid, [])
        open_tasks = [t for t in all_tasks if t.get("status") != "completed"]
        responses[f"{BASE}/me/todo/lists/{enc_lid}/tasks"] = [
            FakeResponse(200, {"value": all_tasks})
        ]
        responses[f"{BASE}/me/todo/lists/{enc_lid}/tasks?%24filter=status+ne+%27completed%27"] = [
            FakeResponse(200, {"value": open_tasks})
        ]
        for task in all_tasks:
            tid = task["id"]
            enc_tid = quote(tid, safe="")
            responses[f"{BASE}/me/todo/lists/{enc_lid}/tasks/{enc_tid}/checklistItems"] = [
                FakeResponse(200, {"value": data["checklistItems"].get(tid, [])})
            ]
            responses[f"{BASE}/me/todo/lists/{enc_lid}/tasks/{enc_tid}/linkedResources"] = [
                FakeResponse(200, {"value": data["linkedResources"].get(tid, [])})
            ]
            if fail_attachments_for and tid in fail_attachments_for:
                responses[f"{BASE}/me/todo/lists/{enc_lid}/tasks/{enc_tid}/attachments"] = [
                    FakeResponse(403, {"error": {"code": "ErrorAccessDenied", "message": "Denied"}})
                ]
            else:
                responses[f"{BASE}/me/todo/lists/{enc_lid}/tasks/{enc_tid}/attachments"] = [
                    FakeResponse(200, {"value": data["attachments"].get(tid, [])})
                ]
    return SequenceTransport(responses)


def test_exporter_creates_immutable_lossless_backup_and_privacy_safe_report(tmp_path: Path) -> None:
    data = load_synthetic_graph()
    transport = _build_fixture_transport(data, fail_attachments_for={"task-unicode"})
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    fixed_now = datetime(2026, 12, 19, 15, 30, 0, tzinfo=UTC)

    exporter = Exporter(
        client,
        account_id_hash="0123456789abcdef",
        now_fn=lambda: fixed_now,
        allow_in_repo=True,
        make_read_only=True,
        harden_permissions=False,
    )
    backup_dir, manifest = exporter.run(tmp_path, include_completed=True)

    # Re-running at identical timestamp refuses overwrite
    with pytest.raises(FileExistsError, match="immutable"):
        exporter.run(tmp_path, include_completed=True)

    assert manifest.list_count == 5
    assert manifest.task_count == 8
    assert manifest.checklist_item_count == 3
    assert manifest.linked_resource_count == 1
    assert manifest.error_count == 1
    assert manifest.errors[0].stage == "attachments_meta"
    assert manifest.errors[0].http_status == 403

    # Raw unknown fields preserved verbatim on disk
    lists_raw = json.loads((backup_dir / "lists.json").read_text(encoding="utf-8"))
    assert lists_raw[0]["syntheticExtraListField"] == "keep-me"

    default_dir = backup_dir / "lists" / manifest.list_dir_map["list-default"]
    tasks_raw = json.loads((default_dir / "tasks.json").read_text(encoding="utf-8"))
    unicode_task = next(t for t in tasks_raw if t["id"] == "task-unicode")
    assert unicode_task["unknownGraphField"] == {"nested": [1, 2, 3]}

    # Finalized backup files are read-only
    assert not ((backup_dir / "manifest.json").stat().st_mode & stat.S_IWUSR)

    # Integrity verification passes and inventory report omits task bodies
    verified_manifest, normalized = load_and_verify_backup(backup_dir)
    assert verified_manifest.task_count == 8
    report = build_inventory(normalized, integrity_verified=True)
    assert report.empty_list_count == 2
    assert report.recurring_tasks_with_checklist == 1
    assert report.tasks_with_unknown_fields >= 1
    assert report.recurrence_classification_counts["unsupported"] == 1
    assert report.recurrence_classification_counts["unverified"] == 3

    md = report.to_markdown()
    as_json = report.to_json()
    assert "SECRET_SYNTHETIC_BODY_MARKER_COMPLETED" not in md
    assert "PRIVATE_BODY_MUST_NOT_APPEAR_IN_REPORT" not in md
    assert "PRIVATE_BODY_MUST_NOT_APPEAR_IN_REPORT" not in as_json
    assert "@Someday-Empty" in md

    # Tampering detection works (temporarily make writable in test)
    target = backup_dir / "lists.json"
    target.chmod(target.stat().st_mode | stat.S_IWUSR)
    target.write_text("[]", encoding="utf-8")
    with pytest.raises(BackupIntegrityError):
        load_and_verify_backup(backup_dir)


def test_cli_inspect_and_provider_guard(tmp_path: Path) -> None:
    data = load_synthetic_graph()
    transport = _build_fixture_transport(data)
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    exporter = Exporter(
        client,
        account_id_hash="0123456789abcdef",
        now_fn=lambda: datetime(2026, 12, 19, 16, 0, 0, tzinfo=UTC),
        allow_in_repo=True,
        make_read_only=False,
        harden_permissions=False,
    )
    backup_dir, _ = exporter.run(tmp_path, include_completed=False)

    runner = CliRunner()
    res_md = runner.invoke(app, ["inspect", "--input", str(backup_dir), "--format", "markdown"])
    assert res_md.exit_code == 0
    assert "# Microsoft To Do Export Inventory" in res_md.stdout

    out_json = tmp_path / "inventory.json"
    res_json = runner.invoke(
        app, ["inspect", "--input", str(backup_dir), "--format", "json", "--output", str(out_json)]
    )
    assert res_json.exit_code == 0
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["integrity_verified"] is True
    assert parsed["task_count"] == 7  # completed task excluded

    res_invalid = runner.invoke(app, ["auth-check", "--provider", "unknown"])
    assert res_invalid.exit_code == 2
