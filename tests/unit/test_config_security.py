"""Unit tests for security helpers, redaction, repo guard, ACLs, and chunked keyring store."""

from __future__ import annotations

from pathlib import Path

import pytest
from keyring.errors import PasswordDeleteError

from migrate_todo.auth.token_store import KeyringTokenStore
from migrate_todo.config import (
    build_icacls_command,
    ensure_not_inside_repo,
    mask_email,
    redact_secrets,
    safe_dirname,
)


class _FakeKeyringBackend:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, key: str) -> str | None:
        return self.store.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self.store[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        if (service, key) not in self.store:
            raise PasswordDeleteError("missing")
        del self.store[(service, key)]


def test_redact_secrets_masks_bearer_jwt_and_kvs() -> None:
    fake_jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123"
    raw = (
        f"Authorization: Bearer super-secret-tok "
        f"access_token={fake_jwt} refresh_token='ref-xyz' client_secret=\"sec-99\""
    )
    scrubbed = redact_secrets(raw)
    assert "super-secret-tok" not in scrubbed
    assert fake_jwt not in scrubbed
    assert "ref-xyz" not in scrubbed
    assert "sec-99" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_mask_email_preserves_domain_only() -> None:
    assert mask_email("alice.smith@outlook.com") == "a***@outlook.com"
    assert mask_email(None) == "<unknown>"
    assert mask_email("abc") == "***"


def test_ensure_not_inside_repo_blocks_workspace_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    with pytest.raises(ValueError, match="Refusing to write private data inside repository"):
        ensure_not_inside_repo(repo / "sub" / "backup", repo_root=repo)

    external = tmp_path / "external_backups"
    external.mkdir()
    ensure_not_inside_repo(external, repo_root=repo)


def test_safe_dirname_handles_windows_illegal_and_reserved_names() -> None:
    assert safe_dirname("CON") == "_CON"
    assert safe_dirname("list:a/b\\c*?<>|") == "list_a_b_c_____"
    assert safe_dirname("   ...") == "item"


def test_build_icacls_command_targets_user_only(tmp_path: Path) -> None:
    cmd = build_icacls_command(tmp_path, username="tester")
    assert cmd[0] == "icacls"
    assert str(tmp_path) in cmd
    assert "/inheritance:r" in cmd
    assert "/grant:r" in cmd
    assert any(part.endswith("tester:(OI)(CI)F") for part in cmd)


def test_keyring_token_store_chunks_large_payload_and_cleans_stale_chunks() -> None:
    backend = _FakeKeyringBackend()
    store = KeyringTokenStore(service_name="test_svc", chunk_size=100, backend=backend)

    large_cache = "X" * 3500
    store.save("ms_todo", large_cache)
    assert store.load("ms_todo") == large_cache
    chunk_keys = [k for (_, k) in backend.store if ":chunk:" in k]
    assert len(chunk_keys) == 35

    smaller_cache = "Y" * 250
    store.save("ms_todo", smaller_cache)
    assert store.load("ms_todo") == smaller_cache
    chunk_keys_after = [k for (_, k) in backend.store if ":chunk:" in k]
    assert len(chunk_keys_after) == 3

    store.delete("ms_todo")
    assert store.load("ms_todo") is None
    assert backend.store == {}
