"""Unit tests for Microsoft read-only MSAL auth client."""

from __future__ import annotations

from typing import Any

import msal
import pytest

from migrate_todo.auth.microsoft import (
    AuthError,
    MicrosoftAuthClient,
    validate_read_only_scopes,
)
from migrate_todo.auth.token_store import InMemoryTokenStore


class _FakeMsalApp:
    def __init__(
        self,
        accounts: list[dict[str, Any]] | None = None,
        silent_result: dict[str, Any] | None = None,
        interactive_result: dict[str, Any] | None = None,
        device_flow: dict[str, Any] | None = None,
        device_result: dict[str, Any] | None = None,
    ) -> None:
        self._accounts = accounts or []
        self._silent_result = silent_result
        self._interactive_result = interactive_result or {}
        self._device_flow = device_flow or {}
        self._device_result = device_result or {}
        self.called: list[str] = []

    def get_accounts(self) -> list[dict[str, Any]]:
        return self._accounts

    def acquire_token_silent(
        self,
        scopes: list[str],
        account: dict[str, Any],
        force_refresh: bool = False,
    ) -> dict[str, Any] | None:
        self.called.append(f"silent:{force_refresh}:{','.join(scopes)}")
        return self._silent_result

    def acquire_token_interactive(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]:
        self.called.append(f"interactive:{','.join(scopes)}")
        return self._interactive_result

    def initiate_device_flow(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]:
        self.called.append(f"init_device:{','.join(scopes)}")
        return self._device_flow

    def acquire_token_by_device_flow(self, flow: dict[str, Any]) -> dict[str, Any]:
        self.called.append("acquire_device")
        return self._device_result


@pytest.mark.parametrize(
    "bad_scope",
    ["Tasks.ReadWrite", "Tasks.Read.All", "Mail.Read", "Calendars.Read", "User.Read"],
)
def test_validate_read_only_scopes_rejects_non_tasks_read(bad_scope: str) -> None:
    with pytest.raises(ValueError):
        validate_read_only_scopes([bad_scope])


def test_auth_client_rejects_unsupported_authority() -> None:
    with pytest.raises(ValueError, match="Unsupported authority"):
        MicrosoftAuthClient(
            client_id="fake-client-id",
            authority="https://login.microsoftonline.com/evil-tenant",
            token_store=InMemoryTokenStore(),
        )


def test_auth_client_uses_silent_cache_and_masks_identity() -> None:
    fake_app = _FakeMsalApp(
        accounts=[{"username": "user@outlook.com", "home_account_id": "home-123"}],
        silent_result={"access_token": "tok-silent", "scope": "Tasks.Read"},
    )
    client = MicrosoftAuthClient(
        client_id="fake-client-id",
        token_store=InMemoryTokenStore(),
        app_factory=lambda cid, auth, cache: fake_app,
    )
    assert client.get_access_token() == "tok-silent"
    assert fake_app.called == ["silent:False:Tasks.Read"]
    summary = client.get_account_summary()
    assert summary.username_masked == "u***@outlook.com"
    assert "user@outlook.com" not in summary.username_masked
    assert summary.scopes == ("Tasks.Read",)


def test_auth_client_device_code_flow_and_error_redaction() -> None:
    messages: list[str] = []
    fake_app = _FakeMsalApp(
        device_flow={"user_code": "ABCD-1234", "message": "Open browser and enter ABCD-1234"},
        device_result={"access_token": "tok-device", "scope": "Tasks.Read"},
    )
    client = MicrosoftAuthClient(
        client_id="fake-client-id",
        token_store=InMemoryTokenStore(),
        use_device_code=True,
        device_code_callback=messages.append,
        app_factory=lambda cid, auth, cache: fake_app,
    )
    assert client.get_access_token() == "tok-device"
    assert messages == ["Open browser and enter ABCD-1234"]

    failing_app = _FakeMsalApp(
        interactive_result={
            "error": "invalid_grant",
            "error_description": "Bad token access_token=secret123",
        }
    )
    failing_client = MicrosoftAuthClient(
        client_id="fake-client-id",
        token_store=InMemoryTokenStore(),
        app_factory=lambda cid, auth, cache: failing_app,
    )
    with pytest.raises(AuthError) as exc_info:
        failing_client.get_access_token()
    assert "secret123" not in str(exc_info.value)


def test_auth_client_passes_serializable_cache_to_factory() -> None:
    seen_cache: list[Any] = []

    def factory(cid: str, auth: str, cache: msal.SerializableTokenCache) -> _FakeMsalApp:
        seen_cache.append(cache)
        return _FakeMsalApp(interactive_result={"access_token": "tok", "scope": "Tasks.Read"})

    client = MicrosoftAuthClient(
        client_id="fake-client-id",
        token_store=InMemoryTokenStore(),
        app_factory=factory,
    )
    assert client.get_access_token() == "tok"
    assert isinstance(seen_cache[0], msal.SerializableTokenCache)


def test_auth_client_memoizes_valid_token_and_prevents_interactive_loop() -> None:
    now = [1000.0]
    fake_app = _FakeMsalApp(
        accounts=[{"username": "user@outlook.com", "home_account_id": "home-123"}],
        silent_result={"access_token": "tok-memo", "scope": "Tasks.Read", "expires_in": 3600},
    )
    client = MicrosoftAuthClient(
        client_id="fake-client-id",
        token_store=InMemoryTokenStore(),
        now_fn=lambda: now[0],
        app_factory=lambda cid, auth, cache: fake_app,
    )
    for _ in range(25):
        assert client.get_access_token() == "tok-memo"
    # Called MSAL only ONCE across 25 Graph calls.
    assert fake_app.called == ["silent:False:Tasks.Read"]

    # Forced refresh bypasses memoized token.
    assert client.get_access_token(force_refresh=True) == "tok-memo"
    assert fake_app.called == ["silent:False:Tasks.Read", "silent:True:Tasks.Read"]

    # Forced refresh never starts interactive/device-code auth mid-run.
    loop_app = _FakeMsalApp(
        accounts=[{"username": "user@outlook.com", "home_account_id": "home-123"}],
        silent_result={"error": "invalid_grant"},
        interactive_result={"access_token": "tok-once", "scope": "Tasks.Read", "expires_in": 3600},
    )
    loop_client = MicrosoftAuthClient(
        client_id="fake-client-id",
        token_store=InMemoryTokenStore(),
        now_fn=lambda: now[0],
        app_factory=lambda cid, auth, cache: loop_app,
    )
    assert loop_client.get_access_token() == "tok-once"
    with pytest.raises(AuthError, match="refusing interactive sign-in mid-run"):
        loop_client.get_access_token(force_refresh=True)
