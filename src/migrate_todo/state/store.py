"""Local SQLite store for source->destination mappings, write journal, and checkpoints.

Never stores raw task bodies or OAuth secrets — only IDs, hashes, statuses, and
redacted error summaries.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from migrate_todo.config import ensure_not_inside_repo, harden_directory_permissions, redact_secrets

_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    command TEXT NOT NULL,
    plan_sha256 TEXT NOT NULL,
    dest_backend TEXT NOT NULL,
    dest_account_hash TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS list_mappings (
    source_list_id TEXT PRIMARY KEY,
    source_list_name TEXT NOT NULL,
    dest_list_id TEXT UNIQUE,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    verified_at TEXT
);

CREATE TABLE IF NOT EXISTS task_mappings (
    source_key TEXT PRIMARY KEY,
    source_list_id TEXT NOT NULL,
    source_task_id TEXT NOT NULL,
    source_parent_task_id TEXT,
    dest_list_id TEXT,
    dest_task_id TEXT,
    item_type TEXT NOT NULL,
    dest_backend TEXT NOT NULL,
    note_hash_expected TEXT NOT NULL,
    recurrence_class TEXT NOT NULL,
    status TEXT NOT NULL,
    last_error_code TEXT,
    last_error_redacted TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS write_journal (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    source_key TEXT NOT NULL,
    operation TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    http_status INTEGER,
    dest_id TEXT,
    state TEXT NOT NULL,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    source_list_id TEXT,
    source_task_id TEXT,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    message_redacted TEXT NOT NULL,
    raw_detail_json TEXT
);
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class ListMappingRecord:
    source_list_id: str
    source_list_name: str
    dest_list_id: str | None
    status: str
    created_at: str
    verified_at: str | None


@dataclass(frozen=True)
class TaskMappingRecord:
    source_key: str
    source_list_id: str
    source_task_id: str
    source_parent_task_id: str | None
    dest_list_id: str | None
    dest_task_id: str | None
    item_type: str
    dest_backend: str
    note_hash_expected: str
    recurrence_class: str
    status: str
    last_error_code: str | None
    last_error_redacted: str | None
    updated_at: str


class StateStore:
    """Thread-safe-enough single-CLI SQLite state & idempotency store."""

    def __init__(self, db_path: Path, *, allow_in_repo: bool = False) -> None:
        if not allow_in_repo:
            ensure_not_inside_repo(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        harden_directory_permissions(db_path.parent)
        self._path = db_path
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    @property
    def path(self) -> Path:
        return self._path

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def start_run(
        self,
        run_id: str,
        command: str,
        plan_sha256: str,
        dest_backend: str,
        dest_account_hash: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO runs(
                run_id, command, plan_sha256, dest_backend, dest_account_hash,
                started_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, 'running')
            """,
            (run_id, command, plan_sha256, dest_backend, dest_account_hash, _utc_now_iso()),
        )
        self._conn.commit()

    def finish_run(self, run_id: str, status: str) -> None:
        self._conn.execute(
            "UPDATE runs SET finished_at = ?, status = ? WHERE run_id = ?",
            (_utc_now_iso(), status, run_id),
        )
        self._conn.commit()

    def get_list_mapping(self, source_list_id: str) -> ListMappingRecord | None:
        row = self._conn.execute(
            "SELECT * FROM list_mappings WHERE source_list_id = ?",
            (source_list_id,),
        ).fetchone()
        if row is None:
            return None
        return ListMappingRecord(**dict(row))

    def upsert_list_mapping(
        self,
        source_list_id: str,
        source_list_name: str,
        dest_list_id: str | None,
        status: str,
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute(
            """
            INSERT INTO list_mappings(
                source_list_id, source_list_name, dest_list_id, status, created_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source_list_id) DO UPDATE SET
                source_list_name = excluded.source_list_name,
                dest_list_id = COALESCE(excluded.dest_list_id, list_mappings.dest_list_id),
                status = excluded.status
            """,
            (source_list_id, source_list_name, dest_list_id, status, now),
        )
        self._conn.commit()

    def mark_list_verified(self, source_list_id: str) -> None:
        self._conn.execute(
            "UPDATE list_mappings SET status = 'verified', verified_at = ? "
            "WHERE source_list_id = ?",
            (_utc_now_iso(), source_list_id),
        )
        self._conn.commit()

    def get_task_mapping(self, source_key: str) -> TaskMappingRecord | None:
        row = self._conn.execute(
            "SELECT * FROM task_mappings WHERE source_key = ?",
            (source_key,),
        ).fetchone()
        if row is None:
            return None
        return TaskMappingRecord(**dict(row))

    def upsert_task_mapping(
        self,
        *,
        source_key: str,
        source_list_id: str,
        source_task_id: str,
        source_parent_task_id: str | None,
        dest_list_id: str | None,
        dest_task_id: str | None,
        item_type: str,
        dest_backend: str,
        note_hash_expected: str,
        recurrence_class: str,
        status: str,
        last_error_code: str | None = None,
        last_error_redacted: str | None = None,
    ) -> None:
        err_clean = redact_secrets(last_error_redacted) if last_error_redacted else None
        self._conn.execute(
            """
            INSERT INTO task_mappings(
                source_key, source_list_id, source_task_id, source_parent_task_id,
                dest_list_id, dest_task_id, item_type, dest_backend, note_hash_expected,
                recurrence_class, status, last_error_code, last_error_redacted, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                dest_list_id = COALESCE(excluded.dest_list_id, task_mappings.dest_list_id),
                dest_task_id = COALESCE(excluded.dest_task_id, task_mappings.dest_task_id),
                status = excluded.status,
                last_error_code = excluded.last_error_code,
                last_error_redacted = excluded.last_error_redacted,
                updated_at = excluded.updated_at
            """,
            (
                source_key,
                source_list_id,
                source_task_id,
                source_parent_task_id,
                dest_list_id,
                dest_task_id,
                item_type,
                dest_backend,
                note_hash_expected,
                recurrence_class,
                status,
                last_error_code,
                err_clean,
                _utc_now_iso(),
            ),
        )
        self._conn.commit()

    def record_journal(
        self,
        *,
        run_id: str,
        source_key: str,
        operation: str,
        payload_hash: str,
        state: str,
        http_status: int | None = None,
        dest_id: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO write_journal(
                run_id, source_key, operation, payload_hash, http_status,
                dest_id, state, timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                source_key,
                operation,
                payload_hash,
                http_status,
                dest_id,
                state,
                _utc_now_iso(),
            ),
        )
        self._conn.commit()

    def record_exception(
        self,
        *,
        run_id: str,
        category: str,
        severity: str,
        message: str,
        source_list_id: str | None = None,
        source_task_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        detail_json = json.dumps(detail, sort_keys=True) if detail is not None else None
        self._conn.execute(
            """
            INSERT INTO exceptions(
                run_id, source_list_id, source_task_id, category, severity,
                message_redacted, raw_detail_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                source_list_id,
                source_task_id,
                category,
                severity,
                redact_secrets(message),
                detail_json,
            ),
        )
        self._conn.commit()

    def count_by_status(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM task_mappings GROUP BY status"
        ).fetchall()
        return {str(r["status"]): int(r["cnt"]) for r in rows}

    def list_ambiguous(self) -> list[TaskMappingRecord]:
        rows = self._conn.execute(
            "SELECT * FROM task_mappings WHERE status = 'ambiguous' ORDER BY source_key"
        ).fetchall()
        return [TaskMappingRecord(**dict(r)) for r in rows]
