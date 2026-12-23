"""Microsoft delegated read-only OAuth client using MSAL (personal-account compatible)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

import msal

from migrate_todo.auth.token_store import KeyringTokenStore, TokenStore
from migrate_todo.config import (
    MS_AUTHORITY_COMMON,
    MS_AUTHORITY_CONSUMERS,
    MS_REQUIRED_SCOPE,
    mask_email,
    redact_secrets,
)
from migrate_todo.models.raw import sha256_bytes

logger = logging.getLogger(__name__)

ALLOWED_AUTHORITIES = {MS_AUTHORITY_CONSUMERS, MS_AUTHORITY_COMMON}
FORBIDDEN_SCOPE_TOKENS = ("readwrite", "write", "delete", "all", "mail.", "calendars.", "files.")


class AuthError(RuntimeError):
    """Raised when authentication fails without exposing sensitive tokens."""


@dataclass(frozen=True)
class AccountSummary:
    """Non-sensitive summary of the authenticated Microsoft account."""

    username_masked: str
    home_account_id_hash: str
    scopes: tuple[str, ...]
    authority: str


class AuthTokenProvider(Protocol):
    """Protocol consumed by Microsoft Graph clients."""

    def get_access_token(self, force_refresh: bool = False) -> str:
        """Acquire a valid delegated access token for `Tasks.Read`."""
        ...

    def get_account_summary(self) -> AccountSummary:
        """Return masked identity information without exposing secrets or task data."""
        ...


class MsalPublicClientProtocol(Protocol):
    """Subset of `msal.PublicClientApplication` used by `MicrosoftAuthClient`."""

    def get_accounts(self) -> list[dict[str, Any]]: ...
    def acquire_token_silent(
        self,
        scopes: list[str],
        account: dict[str, Any],
        force_refresh: bool = False,
    ) -> dict[str, Any] | None: ...
    def acquire_token_interactive(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]: ...
    def initiate_device_flow(self, scopes: list[str], **kwargs: Any) -> dict[str, Any]: ...
    def acquire_token_by_device_flow(self, flow: dict[str, Any]) -> dict[str, Any]: ...


def validate_read_only_scopes(scopes: list[str]) -> tuple[str, ...]:
    """Ensure only least-privilege delegated `Tasks.Read` is requested."""
    if not scopes:
        raise ValueError("At least one scope must be specified.")
    normalized: list[str] = []
    for scope in scopes:
        cleaned = scope.strip()
        lower = cleaned.lower()
        if any(bad in lower for bad in FORBIDDEN_SCOPE_TOKENS):
            raise ValueError(
                f"Forbidden Microsoft scope '{cleaned}': exporter is strictly read-only "
                f"and allows only '{MS_REQUIRED_SCOPE}'."
            )
        if cleaned != MS_REQUIRED_SCOPE:
            raise ValueError(
                f"Unexpected Microsoft scope '{cleaned}': only '{MS_REQUIRED_SCOPE}' is allowed."
            )
        normalized.append(cleaned)
    return tuple(normalized)


def _default_app_factory(
    client_id: str,
    authority: str,
    token_cache: msal.SerializableTokenCache,
) -> MsalPublicClientProtocol:
    return cast(
        MsalPublicClientProtocol,
        msal.PublicClientApplication(
            client_id=client_id,
            authority=authority,
            token_cache=token_cache,
        ),
    )


class MicrosoftAuthClient:
    """Personal-account compatible MSAL public client strictly limited to `Tasks.Read`."""

    def __init__(
        self,
        client_id: str,
        authority: str = MS_AUTHORITY_CONSUMERS,
        scopes: list[str] | None = None,
        token_store: TokenStore | None = None,
        cache_key: str = "ms_todo_readonly",
        use_device_code: bool = False,
        device_code_callback: Callable[[str], None] | None = None,
        now_fn: Callable[[], float] = time.time,
        app_factory: Callable[[str, str, msal.SerializableTokenCache], MsalPublicClientProtocol]
        | None = None,
    ) -> None:
        if not client_id or not client_id.strip():
            raise ValueError("Microsoft OAuth client_id is required.")
        if authority not in ALLOWED_AUTHORITIES:
            raise ValueError(
                f"Unsupported authority '{authority}'. "
                f"Expected one of {sorted(ALLOWED_AUTHORITIES)}."
            )
        self._client_id = client_id.strip()
        self._authority = authority
        self._scopes = validate_read_only_scopes(scopes or [MS_REQUIRED_SCOPE])
        self._token_store = token_store if token_store is not None else KeyringTokenStore()
        self._cache_key = cache_key
        self._use_device_code = use_device_code
        self._device_code_callback = device_code_callback or print
        self._now = now_fn
        self._app_factory = app_factory or _default_app_factory

        self._cache = msal.SerializableTokenCache()
        cached_blob = self._token_store.load(self._cache_key)
        if cached_blob:
            self._cache.deserialize(cached_blob)

        self._app = self._app_factory(self._client_id, self._authority, self._cache)
        self._last_result: dict[str, Any] | None = None
        self._mem_token: str | None = None
        self._mem_expires_at: float = 0.0
        self._interactive_attempts: int = 0

    def _persist_cache_if_changed(self) -> None:
        if self._cache.has_state_changed:
            self._token_store.save(self._cache_key, self._cache.serialize())

    def _extract_token(self, result: dict[str, Any]) -> str:
        token = result.get("access_token")
        if not isinstance(token, str) or not token:
            err = str(result.get("error", "unknown_error"))
            desc = redact_secrets(str(result.get("error_description", "No access token returned.")))
            raise AuthError(f"Microsoft authentication failed ({err}): {desc}")
        self._last_result = result
        raw_expires = result.get("expires_in", 3600)
        expires_in = int(raw_expires) if isinstance(raw_expires, (int, float)) else 3600
        # Keep a 120s buffer so in-memory reuse never hands back a borderline-expired token.
        self._mem_token = token
        self._mem_expires_at = self._now() + max(60, expires_in - 120)
        self._persist_cache_if_changed()
        return token

    def get_access_token(self, force_refresh: bool = False) -> str:
        """Acquire a delegated `Tasks.Read` token, reusing valid in-memory/cached tokens."""
        if not force_refresh and self._mem_token and self._now() < self._mem_expires_at:
            return self._mem_token
        if force_refresh:
            self._mem_token = None
            self._mem_expires_at = 0.0

        accounts = self._app.get_accounts()
        logger.debug(
            "MSAL token lookup: cached_accounts=%d force_refresh=%s",
            len(accounts),
            force_refresh,
        )
        if accounts:
            result = self._app.acquire_token_silent(
                scopes=list(self._scopes),
                account=accounts[0],
                force_refresh=force_refresh,
            )
            if result and "access_token" in result:
                return self._extract_token(result)
            if result and "error" in result:
                logger.info(
                    "MSAL silent acquisition missed (error=%s).",
                    result.get("error"),
                )
        else:
            logger.info("No cached Microsoft account found.")

        # Never start an interactive/device-code flow during a mid-run forced refresh.
        if force_refresh:
            raise AuthError(
                "Silent Microsoft token refresh failed; refusing interactive sign-in mid-run."
            )

        # Guard against repeating interactive/device auth in a single run (AADSTS50196).
        if self._interactive_attempts >= 1:
            raise AuthError(
                "Refusing repeated interactive Microsoft authentication in a single run "
                "(prevents AADSTS50196 client request loops). Re-run after signing in again."
            )
        self._interactive_attempts += 1

        if self._use_device_code:
            flow = self._app.initiate_device_flow(scopes=list(self._scopes))
            if "user_code" not in flow:
                err_desc = redact_secrets(str(flow.get("error_description", "Device flow failed.")))
                raise AuthError(f"Failed to initiate Microsoft device code flow: {err_desc}")
            message = str(flow.get("message", f"Enter code {flow['user_code']} to sign in."))
            self._device_code_callback(redact_secrets(message))
            result = self._app.acquire_token_by_device_flow(flow)
            return self._extract_token(result)

        logger.info("Opening interactive browser sign-in for Microsoft scope %s", self._scopes)
        result = self._app.acquire_token_interactive(scopes=list(self._scopes))
        return self._extract_token(result)

    def get_account_summary(self) -> AccountSummary:
        """Return a masked identity summary without exposing tokens or secrets."""
        accounts = self._app.get_accounts()
        username: str | None = None
        home_id = "unknown"
        if accounts:
            username = accounts[0].get("username")
            home_id = str(accounts[0].get("home_account_id", "unknown"))
        elif self._last_result and isinstance(self._last_result.get("id_token_claims"), dict):
            claims = self._last_result["id_token_claims"]
            username = claims.get("preferred_username") or claims.get("email")
            home_id = str(claims.get("oid") or claims.get("sub") or "unknown")

        granted_raw = (
            self._last_result.get("scope", "").split()
            if self._last_result and isinstance(self._last_result.get("scope"), str)
            else list(self._scopes)
        )
        return AccountSummary(
            username_masked=mask_email(username),
            home_account_id_hash=sha256_bytes(home_id.encode("utf-8"))[:16],
            scopes=tuple(sorted(granted_raw)),
            authority=self._authority,
        )
