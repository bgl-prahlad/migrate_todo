"""Secure OS-backed token cache storage (Windows DPAPI via Credential Manager / keyring)."""

from __future__ import annotations

import json
from typing import Protocol

import keyring
from keyring.errors import KeyringError, PasswordDeleteError

# Windows Credential Manager enforces a ~2560-byte limit per entry (UTF-16 encoded),
# so we chunk larger MSAL token caches into <=900-char UTF-8 slices safely.
DEFAULT_CHUNK_SIZE = 900
DEFAULT_SERVICE_NAME = "migrate_todo"


class TokenStore(Protocol):
    """Abstract storage interface for serialized OAuth token caches."""

    def load(self, account_key: str) -> str | None:
        """Load serialized token cache string, or None if absent."""
        ...

    def save(self, account_key: str, serialized_cache: str) -> None:
        """Persist serialized token cache string."""
        ...

    def delete(self, account_key: str) -> None:
        """Delete stored token cache string if present."""
        ...


class InMemoryTokenStore:
    """In-memory token store for unit tests (never touches disk or OS keyring)."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def load(self, account_key: str) -> str | None:
        return self._data.get(account_key)

    def save(self, account_key: str, serialized_cache: str) -> None:
        self._data[account_key] = serialized_cache

    def delete(self, account_key: str) -> None:
        self._data.pop(account_key, None)


class KeyringTokenStore:
    """Chunked OS-keyring token cache store compatible with Windows Credential Manager."""

    def __init__(
        self,
        service_name: str = DEFAULT_SERVICE_NAME,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        backend: object | None = None,
    ) -> None:
        if chunk_size < 64:
            raise ValueError("chunk_size must be >= 64")
        self._service = service_name
        self._chunk_size = chunk_size
        self._kr = backend if backend is not None else keyring

    def _meta_key(self, account_key: str) -> str:
        return f"{account_key}:__meta__"

    def _chunk_key(self, account_key: str, index: int) -> str:
        return f"{account_key}:chunk:{index}"

    def _get_password(self, key: str) -> str | None:
        return self._kr.get_password(self._service, key)  # type: ignore[attr-defined,no-any-return]

    def _set_password(self, key: str, value: str) -> None:
        self._kr.set_password(self._service, key, value)  # type: ignore[attr-defined]

    def _delete_password(self, key: str) -> None:
        try:
            self._kr.delete_password(self._service, key)  # type: ignore[attr-defined]
        except PasswordDeleteError:
            return

    def load(self, account_key: str) -> str | None:
        try:
            raw_meta = self._get_password(self._meta_key(account_key))
            if not raw_meta:
                return None
            meta = json.loads(raw_meta)
            chunk_count = int(meta["chunks"])
            parts: list[str] = []
            for idx in range(chunk_count):
                part = self._get_password(self._chunk_key(account_key, idx))
                if part is None:
                    return None
                parts.append(part)
            return "".join(parts)
        except (KeyringError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Failed to read token cache from OS keyring: {type(exc).__name__}"
            ) from exc

    def save(self, account_key: str, serialized_cache: str) -> None:
        chunks = [
            serialized_cache[i : i + self._chunk_size]
            for i in range(0, len(serialized_cache), self._chunk_size)
        ] or [""]
        try:
            prev_raw = self._get_password(self._meta_key(account_key))
            prev_count = int(json.loads(prev_raw)["chunks"]) if prev_raw else 0
            for idx, chunk in enumerate(chunks):
                self._set_password(self._chunk_key(account_key, idx), chunk)
            self._set_password(
                self._meta_key(account_key),
                json.dumps({"chunks": len(chunks)}, separators=(",", ":")),
            )
            for stale_idx in range(len(chunks), prev_count):
                self._delete_password(self._chunk_key(account_key, stale_idx))
        except (KeyringError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Failed to write token cache to OS keyring: {type(exc).__name__}"
            ) from exc

    def delete(self, account_key: str) -> None:
        try:
            raw_meta = self._get_password(self._meta_key(account_key))
            chunk_count = int(json.loads(raw_meta)["chunks"]) if raw_meta else 0
            for idx in range(chunk_count):
                self._delete_password(self._chunk_key(account_key, idx))
            self._delete_password(self._meta_key(account_key))
        except (KeyringError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Failed to delete token cache from OS keyring: {type(exc).__name__}"
            ) from exc
