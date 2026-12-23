"""Lossless raw backup manifest models and checksum utilities."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize a JSON-compatible object deterministically for hashing."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    """Return hex SHA-256 digest of canonical JSON representation."""
    return sha256_bytes(canonical_json_bytes(value))


def sha256_file(path: Path) -> str:
    """Compute SHA-256 digest of a file using streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class RawFileChecksum(BaseModel):
    """Integrity record for a single file inside an immutable backup."""

    model_config = ConfigDict(extra="forbid")

    relative_path: str
    size_bytes: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)


class RawExportError(BaseModel):
    """Non-fatal error recorded when a list, task, or sub-resource is inaccessible."""

    model_config = ConfigDict(extra="forbid")

    stage: str
    list_id: str | None = None
    task_id: str | None = None
    http_status: int | None = None
    error_code: str | None = None
    message: str


class RawExportManifest(BaseModel):
    """Top-level manifest written at the root of every raw backup directory."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str
    tool_version: str
    source_system: str = "ms_todo"
    exported_at_utc: datetime
    account_id_hash: str
    requested_scope: str
    include_completed: bool
    list_count: int = Field(ge=0)
    task_count: int = Field(ge=0)
    checklist_item_count: int = Field(ge=0)
    linked_resource_count: int = Field(ge=0)
    attachment_meta_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    list_dir_map: dict[str, str] = Field(default_factory=dict)
    files: list[RawFileChecksum] = Field(default_factory=list)
    errors: list[RawExportError] = Field(default_factory=list)
    acl_applied: bool = False
    acl_note: str | None = None
