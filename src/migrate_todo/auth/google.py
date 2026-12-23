"""Isolated Google OAuth 2.0 desktop/PKCE auth client (separates REST and MCP caches)."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import webbrowser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlencode, urlparse

from migrate_todo.auth.token_store import KeyringTokenStore, TokenStore
from migrate_todo.config import redact_secrets
from migrate_todo.models.raw import sha256_bytes

GOOGLE_SCOPE_READONLY = "https://www.googleapis.com/auth/tasks.readonly"
GOOGLE_SCOPE_TASKS = "https://www.googleapis.com/auth/tasks"
ALLOWED_GOOGLE_SCOPES = {GOOGLE_SCOPE_READONLY, GOOGLE_SCOPE_TASKS}

GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"  # noqa: S105

GoogleBackendKind = Literal["rest", "mcp"]


class GoogleAuthError(RuntimeError):
    """Raised when Google OAuth fails without exposing tokens or client secrets."""


class PostResponse(Protocol):
    """Minimal HTTP POST response interface for token exchanges."""

    @property
    def status_code(self) -> int: ...
    def json(self) -> Any: ...
    @property
    def text(self) -> str: ...


class GoogleAuthTransport(Protocol):
    """Dependency-injection interface satisfied by `httpx.Client` or test fakes."""

    def post(
        self,
        url: str,
        *,
        data: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> PostResponse: ...


@dataclass(frozen=True)
class GoogleOAuthClientConfig:
    """Loaded Google OAuth client credentials (never logged)."""

    client_id: str
    client_secret: str | None = None
    client_type: str = "installed"


@dataclass(frozen=True)
class GoogleAccountSummary:
    """Non-sensitive summary of the Google OAuth session."""

    backend: GoogleBackendKind
    scopes: tuple[str, ...]
    token_cache_key: str
    client_id_hash: str


class GoogleTokenProvider(Protocol):
    """Protocol consumed by Google REST and MCP clients."""

    def get_access_token(self, force_refresh: bool = False) -> str:
        """Acquire a valid Google OAuth access token."""
        ...

    def get_session_summary(self) -> GoogleAccountSummary:
        """Return non-sensitive session metadata."""
        ...


def validate_google_scopes(scopes: list[str]) -> tuple[str, ...]:
    """Allow only official minimum-necessary Google Tasks scopes."""
    if not scopes:
        raise ValueError("At least one Google OAuth scope is required.")
    validated: list[str] = []
    for scope in scopes:
        cleaned = scope.strip()
        if cleaned not in ALLOWED_GOOGLE_SCOPES:
            raise ValueError(
                f"Disallowed Google scope '{cleaned}'. "
                f"Only {sorted(ALLOWED_GOOGLE_SCOPES)} are permitted."
            )
        if cleaned not in validated:
            validated.append(cleaned)
    return tuple(validated)


def load_google_client_config(path: Path) -> GoogleOAuthClientConfig:
    """Parse a Google Cloud Console OAuth client JSON file without exposing secrets."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Google OAuth client JSON must be an object.")
    if isinstance(raw.get("installed"), dict):
        section = raw["installed"]
        client_type = "installed"
    elif isinstance(raw.get("web"), dict):
        section = raw["web"]
        client_type = "web"
    else:
        raise ValueError("Google OAuth client JSON must contain an 'installed' or 'web' section.")
    client_id = section.get("client_id")
    if not isinstance(client_id, str) or not client_id.strip():
        raise ValueError("Google OAuth client JSON is missing 'client_id'.")
    client_secret = section.get("client_secret")
    return GoogleOAuthClientConfig(
        client_id=client_id.strip(),
        client_secret=client_secret.strip()
        if isinstance(client_secret, str) and client_secret.strip()
        else None,
        client_type=client_type,
    )


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _token_cache_key(backend: GoogleBackendKind, scopes: tuple[str, ...]) -> str:
    mode = "write" if GOOGLE_SCOPE_TASKS in scopes else "readonly"
    return f"google_tasks_{backend}_{mode}"


def _receive_loopback_code(
    auth_url: str,
    expected_state: str,
    browser_opener: Callable[[str], bool],
    redirect_port: int,
) -> tuple[str, str]:
    """Start a temporary 127.0.0.1 callback server, open browser, and capture auth code."""
    captured: dict[str, str] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            params = parse_qs(parsed.query)
            if "error" in params:
                captured["error"] = params["error"][0]
            elif "code" in params:
                captured["code"] = params["code"][0]
                captured["state"] = params.get("state", [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"Authorization received. You may close this tab and return to the CLI.\n"
            )

        def log_message(self, format: str, *args: object) -> None:
            return  # Suppress URL/query logging so auth codes never hit stderr.

    server = HTTPServer(("127.0.0.1", redirect_port), _CallbackHandler)
    actual_port = int(server.server_address[1])
    redirect_uri = f"http://127.0.0.1:{actual_port}/callback"
    try:
        target_url = auth_url.replace("__REDIRECT_URI__", urlencode({"r": redirect_uri})[2:])
        browser_opener(target_url)
        server.timeout = 180
        server.handle_request()
    finally:
        server.server_close()

    if "error" in captured:
        raise GoogleAuthError(f"Google OAuth authorization denied: {captured['error']}")
    code = captured.get("code")
    if not code:
        raise GoogleAuthError("Timed out waiting for Google OAuth loopback callback.")
    if captured.get("state") != expected_state:
        raise GoogleAuthError("Google OAuth state mismatch; aborting authentication.")
    return code, redirect_uri


class GoogleAuthClient:
    """OAuth 2.0 PKCE client keeping REST and MCP tokens isolated in separate keyring entries."""

    def __init__(
        self,
        client_config: GoogleOAuthClientConfig,
        *,
        transport: GoogleAuthTransport,
        scopes: list[str],
        backend: GoogleBackendKind,
        token_store: TokenStore | None = None,
        now_fn: Callable[[], float] = time.time,
        browser_opener: Callable[[str], bool] = webbrowser.open,
        auth_code_provider: Callable[[str, str], tuple[str, str]] | None = None,
        redirect_port: int = 0,
    ) -> None:
        self._config = client_config
        self._transport = transport
        self._scopes = validate_google_scopes(scopes)
        self._backend = backend
        self._token_store = token_store if token_store is not None else KeyringTokenStore()
        self._cache_key = _token_cache_key(backend, self._scopes)
        self._now = now_fn
        self._browser_opener = browser_opener
        self._auth_code_provider = auth_code_provider
        self._redirect_port = redirect_port

    def _load_cached(self) -> dict[str, Any] | None:
        raw = self._token_store.load(self._cache_key)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _save_cached(self, payload: dict[str, Any]) -> None:
        self._token_store.save(self._cache_key, json.dumps(payload, separators=(",", ":")))

    def _exchange_token(self, form_data: dict[str, str]) -> dict[str, Any]:
        resp = self._transport.post(GOOGLE_TOKEN_ENDPOINT, data=form_data, timeout=30.0)
        if not (200 <= resp.status_code < 300):
            try:
                err_body = resp.json()
                err = err_body.get("error", "token_error") if isinstance(err_body, dict) else "err"
                desc = (
                    err_body.get("error_description", "")
                    if isinstance(err_body, dict)
                    else ""
                )
            except ValueError:
                err = f"http_{resp.status_code}"
                desc = resp.text[:200]
            raise GoogleAuthError(
                f"Google token endpoint failed ({err}): {redact_secrets(str(desc))}"
            )
        token_data = resp.json()
        if not isinstance(token_data, dict) or not isinstance(token_data.get("access_token"), str):
            raise GoogleAuthError("Google token endpoint returned an invalid payload.")
        expires_in = int(token_data.get("expires_in", 3600))
        token_data["expires_at"] = self._now() + max(0, expires_in - 60)
        return token_data

    def _refresh(self, cached: dict[str, Any]) -> dict[str, Any] | None:
        refresh_token = cached.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            return None
        form: dict[str, str] = {
            "client_id": self._config.client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        if self._config.client_secret:
            form["client_secret"] = self._config.client_secret
        refreshed = self._exchange_token(form)
        refreshed.setdefault("refresh_token", refresh_token)
        self._save_cached(refreshed)
        return refreshed

    def _interactive_flow(self) -> dict[str, Any]:
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(24)
        base_params = {
            "client_id": self._config.client_id,
            "response_type": "code",
            "scope": " ".join(self._scopes),
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        auth_url_template = f"{GOOGLE_AUTH_ENDPOINT}?redirect_uri=__REDIRECT_URI__&" + urlencode(
            base_params
        )
        if self._auth_code_provider is not None:
            code, redirect_uri = self._auth_code_provider(auth_url_template, state)
        else:
            code, redirect_uri = _receive_loopback_code(
                auth_url_template,
                state,
                self._browser_opener,
                self._redirect_port,
            )

        form: dict[str, str] = {
            "client_id": self._config.client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        if self._config.client_secret:
            form["client_secret"] = self._config.client_secret
        token_data = self._exchange_token(form)
        self._save_cached(token_data)
        return token_data

    def get_access_token(self, force_refresh: bool = False) -> str:
        cached = self._load_cached()
        if cached and not force_refresh:
            access_token = cached.get("access_token")
            expires_at = cached.get("expires_at", 0)
            if (
                isinstance(access_token, str)
                and isinstance(expires_at, (int, float))
                and self._now() < expires_at
            ):
                return access_token

        if cached:
            refreshed = self._refresh(cached)
            if refreshed is not None:
                return str(refreshed["access_token"])

        fresh = self._interactive_flow()
        return str(fresh["access_token"])

    def get_session_summary(self) -> GoogleAccountSummary:
        return GoogleAccountSummary(
            backend=self._backend,
            scopes=self._scopes,
            token_cache_key=self._cache_key,
            client_id_hash=sha256_bytes(self._config.client_id.encode("utf-8"))[:16],
        )
