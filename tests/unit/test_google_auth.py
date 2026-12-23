"""Unit tests for isolated Google OAuth 2.0 PKCE client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeResponse
from migrate_todo.auth.google import (
    GOOGLE_SCOPE_READONLY,
    GOOGLE_SCOPE_TASKS,
    GoogleAuthClient,
    GoogleAuthError,
    GoogleOAuthClientConfig,
    generate_pkce_pair,
    load_google_client_config,
    validate_google_scopes,
)
from migrate_todo.auth.token_store import InMemoryTokenStore


class _FakePostTransport:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def post(
        self,
        url: str,
        *,
        data: Any = None,
        timeout: float | None = None,
    ) -> FakeResponse:
        self.calls.append((url, dict(data or {})))
        return self._responses.pop(0)


@pytest.mark.parametrize(
    "bad_scope",
    [
        "https://www.googleapis.com/auth/calendar",
        "https://www.googleapis.com/auth/gmail.readonly",
        "openid",
    ],
)
def test_validate_google_scopes_rejects_excessive_scopes(bad_scope: str) -> None:
    with pytest.raises(ValueError, match="Disallowed Google scope"):
        validate_google_scopes([bad_scope])


def test_load_google_client_config_supports_installed_and_web(tmp_path: Path) -> None:
    desktop = tmp_path / "desktop.json"
    desktop.write_text(
        json.dumps({"installed": {"client_id": "cid-1", "client_secret": "sec-1"}}),
        encoding="utf-8",
    )
    cfg = load_google_client_config(desktop)
    assert cfg.client_id == "cid-1"
    assert cfg.client_secret == "sec-1"
    assert cfg.client_type == "installed"

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"other": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="installed"):
        load_google_client_config(bad)


def test_generate_pkce_pair_produces_valid_s256_values() -> None:
    verifier, challenge = generate_pkce_pair()
    assert len(verifier) >= 43
    assert "=" not in challenge
    assert verifier != challenge


def test_google_auth_isolates_rest_and_mcp_token_caches_and_refreshes() -> None:
    store = InMemoryTokenStore()
    now = [1000.0]
    transport = _FakePostTransport(
        [
            FakeResponse(
                200,
                {
                    "access_token": "mcp-tok-1",
                    "refresh_token": "mcp-refresh-1",
                    "expires_in": 3600,
                },
            ),
            FakeResponse(
                200,
                {
                    "access_token": "mcp-tok-2",
                    "expires_in": 3600,
                },
            ),
        ]
    )
    cfg = GoogleOAuthClientConfig(client_id="fake-google-id", client_secret="fake-secret")
    mcp_auth = GoogleAuthClient(
        cfg,
        transport=transport,
        scopes=[GOOGLE_SCOPE_READONLY],
        backend="mcp",
        token_store=store,
        now_fn=lambda: now[0],
        auth_code_provider=lambda url, state: ("auth-code-123", "http://127.0.0.1:9999/callback"),
    )
    assert mcp_auth.get_access_token() == "mcp-tok-1"
    summary_mcp = mcp_auth.get_session_summary()
    assert summary_mcp.token_cache_key == "google_tasks_mcp_readonly"

    # REST write session uses a completely separate cache key
    rest_auth = GoogleAuthClient(
        cfg,
        transport=_FakePostTransport([]),
        scopes=[GOOGLE_SCOPE_TASKS],
        backend="rest",
        token_store=store,
        now_fn=lambda: now[0],
    )
    assert rest_auth.get_session_summary().token_cache_key == "google_tasks_rest_write"
    assert store.load("google_tasks_rest_write") is None

    # After expiry, refreshes using stored refresh_token
    now[0] += 4000.0
    assert mcp_auth.get_access_token() == "mcp-tok-2"
    assert transport.calls[1][1]["grant_type"] == "refresh_token"
    assert transport.calls[1][1]["refresh_token"] == "mcp-refresh-1"


def test_google_auth_redacts_error_output() -> None:
    transport = _FakePostTransport(
        [
            FakeResponse(
                400,
                {
                    "error": "invalid_grant",
                    "error_description": "refresh_token=super-secret-ref failed",
                },
            )
        ]
    )
    auth = GoogleAuthClient(
        GoogleOAuthClientConfig(client_id="cid"),
        transport=transport,
        scopes=[GOOGLE_SCOPE_READONLY],
        backend="mcp",
        token_store=InMemoryTokenStore(),
        auth_code_provider=lambda url, state: ("bad-code", "http://127.0.0.1:9000/callback"),
    )
    with pytest.raises(GoogleAuthError) as exc_info:
        auth.get_access_token()
    assert "super-secret-ref" not in str(exc_info.value)
