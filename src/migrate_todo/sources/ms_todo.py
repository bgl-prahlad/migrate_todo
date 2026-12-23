"""Read-only Microsoft Graph To Do client and immutable backup exporter."""

from __future__ import annotations

import email.utils
import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlparse

import httpx

from migrate_todo.auth.microsoft import AuthError, AuthTokenProvider
from migrate_todo.config import (
    MS_GRAPH_ALLOWED_HOST,
    MS_GRAPH_BASE_URL,
    MS_REQUIRED_SCOPE,
    SCHEMA_VERSION,
    TOOL_VERSION,
    ensure_not_inside_repo,
    harden_directory_permissions,
    redact_secrets,
    safe_dirname,
    set_files_read_only,
)
from migrate_todo.models.normalized import NormalizedExport, NormalizedList, NormalizedTask
from migrate_todo.models.raw import (
    RawExportError,
    RawExportManifest,
    RawFileChecksum,
    sha256_bytes,
    sha256_file,
)
from migrate_todo.transform.mapping import normalize_list, normalize_task

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_GRAPH_BATCH_SIZE = 20
DEFAULT_BATCH_CONCURRENCY = 4
MS_GRAPH_BATCH_URL = f"{MS_GRAPH_BASE_URL}/$batch"
# Microsoft Graph Outlook/To Do published throttling limits:
# - 10,000 requests per 10-minute window (600s) per app ID + mailbox
# - 4 concurrent requests per app ID + mailbox
DEFAULT_MAX_RETRY_WAIT_SECONDS = 600.0


class HttpResponse(Protocol):
    """Minimal response interface returned by `HttpTransport`."""

    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    def json(self) -> Any: ...
    @property
    def text(self) -> str: ...


class HttpTransport(Protocol):
    """Dependency-injection interface satisfied by `httpx.Client` or test fakes."""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse: ...

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> HttpResponse: ...


class GraphAPIError(RuntimeError):
    """Structured error raised for non-recoverable Microsoft Graph responses."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(redact_secrets(message))
        self.status_code = status_code
        self.error_code = error_code
        self.url = url


class AuthenticationError(GraphAPIError):
    """Raised when Graph rejects credentials even after one forced refresh."""


def _validate_graph_url(url: str) -> None:
    """Enforce read-only Graph host and block `/delta` endpoints (which require Tasks.ReadWrite)."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != MS_GRAPH_ALLOWED_HOST:
        raise GraphAPIError(f"Refusing to follow non-Graph URL host '{parsed.hostname}'.", url=url)
    path_lower = parsed.path.lower()
    if "/delta" in path_lower:
        raise GraphAPIError(
            "Delta endpoints are forbidden because they require Tasks.ReadWrite.",
            url=url,
        )


def _parse_retry_after(
    header_value: str | None,
    fallback_seconds: float,
    max_seconds: float,
) -> float:
    """Parse `Retry-After` as numeric seconds or HTTP-date, clamped to `[0, max_seconds]`."""
    if not header_value:
        return min(fallback_seconds, max_seconds)
    stripped = header_value.strip()
    try:
        seconds = float(stripped)
        return max(0.0, min(seconds, max_seconds))
    except ValueError:
        pass
    try:
        target = email.utils.parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        delta = (target - datetime.now(UTC)).total_seconds()
        return max(0.0, min(delta, max_seconds))
    except (TypeError, ValueError):
        return min(fallback_seconds, max_seconds)


def _extract_graph_error_code(response: HttpResponse) -> tuple[str | None, str]:
    try:
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            err = payload["error"]
            code = err.get("code") if isinstance(err.get("code"), str) else None
            msg = err.get("message") if isinstance(err.get("message"), str) else ""
            return code, redact_secrets(msg or f"HTTP {response.status_code}")
    except ValueError:
        pass
    return None, redact_secrets((response.text or f"HTTP {response.status_code}")[:300])


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return val
    return None


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff settings aligned with Graph Outlook/To Do limits."""

    max_retries: int = 8
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = DEFAULT_MAX_RETRY_WAIT_SECONDS
    jitter_ratio: float = 0.1
    timeout_seconds: float = 45.0
    batch_pause_seconds: float = 0.25


class MicrosoftGraphTodoClient:
    """Read-only Microsoft Graph To Do client using full paginated `GET` endpoints."""

    def __init__(
        self,
        token_provider: AuthTokenProvider,
        transport: HttpTransport,
        base_url: str = MS_GRAPH_BASE_URL,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng_fn: Callable[[], float] = random.random,
    ) -> None:
        self._token_provider = token_provider
        self._transport = transport
        self._base_url = base_url.rstrip("/")
        self._retry = retry_policy or RetryPolicy()
        self._sleep = sleep_fn
        self._rng = rng_fn
        self._refresh_attempted = False
        _validate_graph_url(self._base_url)

    def _get_json(self, url: str) -> dict[str, Any]:
        _validate_graph_url(url)
        refreshed_once = False
        attempt = 0

        while True:
            token = self._token_provider.get_access_token(force_refresh=False)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            try:
                response = self._transport.get(
                    url,
                    headers=headers,
                    timeout=self._retry.timeout_seconds,
                )
            except (TimeoutError, OSError, httpx.TransportError) as exc:
                if attempt < self._retry.max_retries:
                    delay = min(
                        self._retry.base_delay_seconds * (2**attempt),
                        self._retry.max_delay_seconds,
                    )
                    logger.warning(
                        "Transient network error (%s) on GET; retry %s/%s in %.2fs",
                        type(exc).__name__,
                        attempt + 1,
                        self._retry.max_retries,
                        delay,
                    )
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise GraphAPIError(
                    f"Microsoft Graph network failure after retries ({type(exc).__name__}).",
                    url=url,
                ) from exc
            status = response.status_code

            if 200 <= status < 300:
                payload = response.json()
                if not isinstance(payload, dict):
                    raise GraphAPIError(
                        "Unexpected non-object JSON payload from Microsoft Graph.",
                        status_code=status,
                        url=url,
                    )
                return payload

            if status == 401 and not refreshed_once and not self._refresh_attempted:
                refreshed_once = True
                self._refresh_attempted = True
                logger.info("Microsoft Graph returned 401; attempting one silent token refresh.")
                try:
                    token = self._token_provider.get_access_token(force_refresh=True)
                except AuthError as exc:
                    raise AuthenticationError(
                        f"Microsoft Graph returned 401 and silent refresh failed: {exc}",
                        status_code=401,
                        error_code="Unauthorized",
                        url=url,
                    ) from exc
                retry_headers = {
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                }
                response = self._transport.get(
                    url,
                    headers=retry_headers,
                    timeout=self._retry.timeout_seconds,
                )
                if 200 <= response.status_code < 300:
                    payload = response.json()
                    if not isinstance(payload, dict):
                        raise GraphAPIError(
                            "Unexpected non-object JSON payload from Microsoft Graph.",
                            status_code=response.status_code,
                            url=url,
                        )
                    self._refresh_attempted = False
                    return payload
                code, msg = _extract_graph_error_code(response)
                raise AuthenticationError(
                    f"Microsoft Graph authentication failed after refresh: {msg}",
                    status_code=response.status_code,
                    error_code=code,
                    url=url,
                )

            if status == 401:
                code, msg = _extract_graph_error_code(response)
                raise AuthenticationError(
                    f"Microsoft Graph authentication failed: {msg}",
                    status_code=status,
                    error_code=code,
                    url=url,
                )

            if status in RETRYABLE_STATUS_CODES and attempt < self._retry.max_retries:
                backoff = min(
                    self._retry.base_delay_seconds * (2**attempt),
                    self._retry.max_delay_seconds,
                )
                retry_after = _get_header_ci(response.headers, "Retry-After")
                delay = _parse_retry_after(retry_after, backoff, self._retry.max_delay_seconds)
                if not retry_after and self._retry.jitter_ratio > 0:
                    delay += delay * self._retry.jitter_ratio * self._rng()
                logger.warning(
                    "Transient Graph HTTP %s; retry %s/%s in %.2fs",
                    status,
                    attempt + 1,
                    self._retry.max_retries,
                    delay,
                )
                self._sleep(delay)
                attempt += 1
                continue

            code, msg = _extract_graph_error_code(response)
            raise GraphAPIError(
                f"Microsoft Graph request failed (HTTP {status}): {msg}",
                status_code=status,
                error_code=code,
                url=url,
            )

    def _get_paginated(self, initial_url: str) -> list[dict[str, Any]]:
        """Follow `@odata.nextLink` verbatim without appending manual query parameters."""
        items: list[dict[str, Any]] = []
        next_url: str | None = initial_url
        seen_urls: set[str] = set()

        while next_url is not None:
            if next_url in seen_urls:
                raise GraphAPIError(
                    "Detected circular @odata.nextLink pagination loop.",
                    url=next_url,
                )
            seen_urls.add(next_url)
            payload = self._get_json(next_url)
            page_values = payload.get("value", [])
            if not isinstance(page_values, list):
                raise GraphAPIError("Expected list in Graph 'value' field.", url=next_url)
            items.extend(v for v in page_values if isinstance(v, dict))
            raw_next = payload.get("@odata.nextLink")
            next_url = raw_next if isinstance(raw_next, str) and raw_next.strip() else None

        return items

    def verify_tasks_access(self) -> bool:
        """Verify `Tasks.Read` access without requesting `User.Read` or reading task bodies."""
        query = urlencode({"$top": "1", "$select": "id"})
        self._get_json(f"{self._base_url}/me/todo/lists?{query}")
        return True

    def list_todo_lists(self) -> list[dict[str, Any]]:
        """Fetch all Microsoft To Do lists, including empty lists."""
        return self._get_paginated(f"{self._base_url}/me/todo/lists")

    def list_tasks(self, list_id: str, include_completed: bool = False) -> list[dict[str, Any]]:
        """Fetch all tasks in a list. Filters completed tasks client-side as defense in depth."""
        encoded_list = quote(list_id, safe="")
        url = f"{self._base_url}/me/todo/lists/{encoded_list}/tasks"
        if not include_completed:
            query = urlencode({"$filter": "status ne 'completed'"})
            url = f"{url}?{query}"
        tasks = self._get_paginated(url)
        if not include_completed:
            return [t for t in tasks if t.get("status") != "completed"]
        return tasks

    def list_checklist_items(self, list_id: str, task_id: str) -> list[dict[str, Any]]:
        encoded_list = quote(list_id, safe="")
        encoded_task = quote(task_id, safe="")
        return self._get_paginated(
            f"{self._base_url}/me/todo/lists/{encoded_list}/tasks/{encoded_task}/checklistItems"
        )

    def list_linked_resources(self, list_id: str, task_id: str) -> list[dict[str, Any]]:
        encoded_list = quote(list_id, safe="")
        encoded_task = quote(task_id, safe="")
        return self._get_paginated(
            f"{self._base_url}/me/todo/lists/{encoded_list}/tasks/{encoded_task}/linkedResources"
        )

    def list_attachments_meta(self, list_id: str, task_id: str) -> list[dict[str, Any]]:
        """Fetch attachment metadata only (Graph omits `contentBytes` on list endpoint)."""
        encoded_list = quote(list_id, safe="")
        encoded_task = quote(task_id, safe="")
        return self._get_paginated(
            f"{self._base_url}/me/todo/lists/{encoded_list}/tasks/{encoded_task}/attachments"
        )

    @staticmethod
    def _validate_batch_relative_url(relative_url: str) -> None:
        if not relative_url.startswith("/me/todo/"):
            raise GraphAPIError(
                f"Batch sub-request must target '/me/todo/...', got '{relative_url}'."
            )
        if "/delta" in relative_url.lower():
            raise GraphAPIError(
                "Delta endpoints are forbidden in batch requests (require Tasks.ReadWrite)."
            )

    def _post_batch_raw(self, batch_requests: list[dict[str, Any]]) -> dict[str, Any]:
        """Execute a strictly read-only Graph `$batch` call with throttling/retry handling."""
        if not batch_requests:
            return {"responses": []}
        if len(batch_requests) > MAX_GRAPH_BATCH_SIZE:
            raise ValueError(f"Graph $batch supports at most {MAX_GRAPH_BATCH_SIZE} requests.")
        for req in batch_requests:
            if req.get("method") != "GET":
                raise GraphAPIError(
                    f"Only GET sub-requests are allowed in $batch; got '{req.get('method')}'."
                )
            self._validate_batch_relative_url(str(req.get("url", "")))

        batch_url = f"{self._base_url}/$batch"
        _validate_graph_url(batch_url)
        payload_body = {"requests": batch_requests}
        attempt = 0

        while True:
            token = self._token_provider.get_access_token(force_refresh=False)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
            try:
                response = self._transport.post(
                    batch_url,
                    headers=headers,
                    json=payload_body,
                    timeout=self._retry.timeout_seconds,
                )
            except (TimeoutError, OSError, httpx.TransportError) as exc:
                if attempt < self._retry.max_retries:
                    delay = min(
                        self._retry.base_delay_seconds * (2**attempt),
                        self._retry.max_delay_seconds,
                    )
                    logger.warning(
                        "Transient network error (%s) on $batch; pausing %.1fs (retry %s/%s)",
                        type(exc).__name__,
                        delay,
                        attempt + 1,
                        self._retry.max_retries,
                    )
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise GraphAPIError(
                    f"Microsoft Graph $batch network failure after retries ({type(exc).__name__}).",
                    url=batch_url,
                ) from exc

            status = response.status_code
            if 200 <= status < 300:
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("responses"), list):
                    raise GraphAPIError(
                        "Unexpected Graph $batch response payload.",
                        status_code=status,
                        url=batch_url,
                    )
                return payload

            if status == 401 and not self._refresh_attempted:
                self._refresh_attempted = True
                logger.info("Graph $batch returned 401; attempting one silent token refresh.")
                try:
                    self._token_provider.get_access_token(force_refresh=True)
                except AuthError as exc:
                    raise AuthenticationError(
                        f"Graph $batch returned 401 and silent refresh failed: {exc}",
                        status_code=401,
                        error_code="Unauthorized",
                        url=batch_url,
                    ) from exc
                continue

            if status in RETRYABLE_STATUS_CODES and attempt < self._retry.max_retries:
                backoff = min(
                    self._retry.base_delay_seconds * (2**attempt),
                    self._retry.max_delay_seconds,
                )
                retry_after = _get_header_ci(response.headers, "Retry-After")
                delay = _parse_retry_after(retry_after, backoff, self._retry.max_delay_seconds)
                if not retry_after and self._retry.jitter_ratio > 0:
                    delay += delay * self._retry.jitter_ratio * self._rng()
                logger.warning(
                    "Graph $batch throttled/transient (HTTP %s, Retry-After=%s); "
                    "pausing %.1fs (retry %s/%s)",
                    status,
                    retry_after or "none",
                    delay,
                    attempt + 1,
                    self._retry.max_retries,
                )
                self._sleep(delay)
                attempt += 1
                continue

            code, msg = _extract_graph_error_code(response)
            raise GraphAPIError(
                f"Microsoft Graph $batch failed (HTTP {status}): {msg}",
                status_code=status,
                error_code=code,
                url=batch_url,
            )

    def _build_throttled_batch_payload(
        self,
        items: list[tuple[str, str]],
        max_concurrency: int,
    ) -> list[dict[str, Any]]:
        """Chain sub-requests with `dependsOn` so at most `max_concurrency` run in parallel.

        Microsoft Graph documents a 4-concurrent-request limit per app ID + mailbox for
        Outlook/To Do services; chaining 20 sub-requests across 4 lanes keeps throughput
        high without tripping concurrency throttling.
        """
        lanes = max(1, min(max_concurrency, DEFAULT_BATCH_CONCURRENCY))
        last_in_lane: dict[int, str] = {}
        requests: list[dict[str, Any]] = []
        for idx, (req_id, rel_url) in enumerate(items):
            entry: dict[str, Any] = {
                "id": req_id,
                "method": "GET",
                "url": rel_url,
            }
            lane = idx % lanes
            if lane in last_in_lane:
                entry["dependsOn"] = [last_in_lane[lane]]
            last_in_lane[lane] = req_id
            requests.append(entry)
        return requests

    def get_collections_batched(
        self,
        items: list[tuple[str, str]],
        *,
        batch_size: int = MAX_GRAPH_BATCH_SIZE,
        max_concurrency: int = DEFAULT_BATCH_CONCURRENCY,
    ) -> dict[str, list[dict[str, Any]] | GraphAPIError]:
        """Fetch many paginated `/me/todo/...` collections via read-only `$batch`.

        Returns a dict mapping each caller-supplied `request_id` to either the full
        paginated list of objects or an isolated `GraphAPIError`.
        """
        if not items:
            return {}
        effective_size = max(1, min(batch_size, MAX_GRAPH_BATCH_SIZE))
        results: dict[str, list[dict[str, Any]] | GraphAPIError] = {}

        if effective_size == 1:
            for req_id, rel_url in items:
                self._validate_batch_relative_url(rel_url)
                try:
                    results[req_id] = self._get_paginated(f"{self._base_url}{rel_url}")
                except GraphAPIError as exc:
                    results[req_id] = exc
            return results

        chunks = [
            items[i : i + effective_size]
            for i in range(0, len(items), effective_size)
        ]
        fallback_sequential = False

        for chunk_idx, chunk in enumerate(chunks):
            if chunk_idx > 0 and self._retry.batch_pause_seconds > 0:
                self._sleep(self._retry.batch_pause_seconds)

            if fallback_sequential:
                for req_id, rel_url in chunk:
                    try:
                        results[req_id] = self._get_paginated(f"{self._base_url}{rel_url}")
                    except GraphAPIError as exc:
                        results[req_id] = exc
                continue

            pending = list(chunk)
            retry_attempt = 0

            while pending:
                batch_reqs = self._build_throttled_batch_payload(pending, max_concurrency)
                try:
                    envelope = self._post_batch_raw(batch_reqs)
                except GraphAPIError as exc:
                    if exc.status_code in {400, 404, 405}:
                        logger.warning(
                            "Graph $batch returned HTTP %s; falling back to sequential GET.",
                            exc.status_code,
                        )
                        fallback_sequential = True
                        for req_id, rel_url in pending:
                            try:
                                results[req_id] = self._get_paginated(f"{self._base_url}{rel_url}")
                            except GraphAPIError as seq_exc:
                                results[req_id] = seq_exc
                        pending = []
                        break
                    for req_id, _ in pending:
                        results[req_id] = exc
                    pending = []
                    break

                pending_map = dict(pending)
                next_pending: list[tuple[str, str]] = []
                max_wait_seconds = 0.0
                saw_retry_after = False
                seen_ids: set[str] = set()

                for sub in envelope["responses"]:
                    if not isinstance(sub, dict):
                        continue
                    req_id = str(sub.get("id", ""))
                    if req_id not in pending_map:
                        continue
                    seen_ids.add(req_id)
                    rel_url = pending_map[req_id]
                    sub_status = int(sub.get("status", 500))
                    raw_sub_headers = sub.get("headers")
                    sub_headers: dict[str, str] = (
                        {str(k): str(v) for k, v in raw_sub_headers.items()}
                        if isinstance(raw_sub_headers, dict)
                        else {}
                    )
                    sub_body = sub.get("body")

                    if 200 <= sub_status < 300:
                        if isinstance(sub_body, dict) and isinstance(sub_body.get("value"), list):
                            collected = [v for v in sub_body["value"] if isinstance(v, dict)]
                            next_link = sub_body.get("@odata.nextLink")
                            if isinstance(next_link, str) and next_link.strip():
                                try:
                                    collected.extend(self._get_paginated(next_link))
                                except GraphAPIError as pg_exc:
                                    results[req_id] = pg_exc
                                    continue
                            results[req_id] = collected
                        else:
                            results[req_id] = []
                    elif sub_status in RETRYABLE_STATUS_CODES and (
                        retry_attempt < self._retry.max_retries
                    ):
                        ra = _get_header_ci(sub_headers, "Retry-After")
                        backoff = min(
                            self._retry.base_delay_seconds * (2**retry_attempt),
                            self._retry.max_delay_seconds,
                        )
                        if ra:
                            saw_retry_after = True
                            wait_val = _parse_retry_after(
                                ra, backoff, self._retry.max_delay_seconds
                            )
                        else:
                            wait_val = backoff
                        max_wait_seconds = max(max_wait_seconds, wait_val)
                        next_pending.append((req_id, rel_url))
                    elif sub_status == 401 and not self._refresh_attempted:
                        self._refresh_attempted = True
                        logger.info(
                            "Graph $batch sub-request returned 401; attempting one silent refresh."
                        )
                        try:
                            self._token_provider.get_access_token(force_refresh=True)
                        except AuthError as auth_exc:
                            results[req_id] = AuthenticationError(
                                f"Microsoft Graph returned 401 and silent refresh failed: "
                                f"{auth_exc}",
                                status_code=401,
                                error_code="Unauthorized",
                                url=f"{self._base_url}{rel_url}",
                            )
                        else:
                            next_pending.append((req_id, rel_url))
                    else:
                        err_code: str | None = None
                        err_msg = f"HTTP {sub_status}"
                        if isinstance(sub_body, dict) and isinstance(sub_body.get("error"), dict):
                            err_obj = sub_body["error"]
                            if isinstance(err_obj.get("code"), str):
                                err_code = err_obj["code"]
                            if isinstance(err_obj.get("message"), str):
                                err_msg = redact_secrets(err_obj["message"])
                        err_cls = AuthenticationError if sub_status == 401 else GraphAPIError
                        results[req_id] = err_cls(
                            f"Microsoft Graph request failed (HTTP {sub_status}): {err_msg}",
                            status_code=sub_status,
                            error_code=err_code,
                            url=f"{self._base_url}{rel_url}",
                        )

                for req_id, rel_url in pending:
                    if req_id not in seen_ids:
                        if retry_attempt < self._retry.max_retries:
                            next_pending.append((req_id, rel_url))
                        else:
                            results[req_id] = GraphAPIError(
                                "Missing sub-response from Graph $batch after retries.",
                                url=f"{self._base_url}{rel_url}",
                            )

                if next_pending:
                    if max_wait_seconds == 0.0:
                        max_wait_seconds = min(
                            self._retry.base_delay_seconds * (2**retry_attempt),
                            self._retry.max_delay_seconds,
                        )
                    if not saw_retry_after and self._retry.jitter_ratio > 0:
                        max_wait_seconds += (
                            max_wait_seconds * self._retry.jitter_ratio * self._rng()
                        )
                    logger.warning(
                        "Graph $batch had %d throttled/transient sub-request(s); "
                        "pausing %.1fs (retry %s/%s)",
                        len(next_pending),
                        max_wait_seconds,
                        retry_attempt + 1,
                        self._retry.max_retries,
                    )
                    self._sleep(max_wait_seconds)
                    retry_attempt += 1

                pending = next_pending

        return results


def _write_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False).encode("utf-8")
    path.write_bytes(raw)


def _rel_checksum(backup_dir: Path, file_path: Path) -> RawFileChecksum:
    return RawFileChecksum(
        relative_path=file_path.relative_to(backup_dir).as_posix(),
        size_bytes=file_path.stat().st_size,
        sha256=sha256_file(file_path),
    )


class Exporter:
    """Orchestrates a read-only, lossless Microsoft To Do export into an immutable backup."""

    def __init__(
        self,
        client: MicrosoftGraphTodoClient,
        *,
        account_id_hash: str,
        now_fn: Callable[[], datetime] | None = None,
        allow_in_repo: bool = False,
        make_read_only: bool = True,
        harden_permissions: bool = True,
        batch_size: int = MAX_GRAPH_BATCH_SIZE,
    ) -> None:
        self._client = client
        self._account_id_hash = account_id_hash
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._allow_in_repo = allow_in_repo
        self._make_read_only = make_read_only
        self._harden_permissions = harden_permissions
        self._batch_size = max(1, min(batch_size, MAX_GRAPH_BATCH_SIZE))

    def _allocate_list_dir(self, list_id: str, used: set[str]) -> str:
        base = safe_dirname(list_id)
        short_hash = sha256_bytes(list_id.encode("utf-8"))[:8]
        candidate = f"{base}_{short_hash}"
        counter = 1
        while candidate in used:
            candidate = f"{base}_{short_hash}_{counter}"
            counter += 1
        used.add(candidate)
        return candidate

    def run(
        self,
        output_root: Path,
        *,
        include_completed: bool = False,
    ) -> tuple[Path, RawExportManifest]:
        """Execute full export and return `(backup_dir, manifest)`."""
        if not self._allow_in_repo:
            ensure_not_inside_repo(output_root)

        exported_at = self._now_fn().astimezone(UTC)
        stamp = exported_at.strftime("%Y-%m-%dT%H-%M-%SZ")
        backup_dir = output_root.resolve() / f"backup_{stamp}"
        if backup_dir.exists():
            raise FileExistsError(
                f"Backup directory '{backup_dir}' already exists; backups are immutable."
            )
        backup_dir.mkdir(parents=True, exist_ok=False)

        acl_applied = False
        acl_note: str | None = None
        if self._harden_permissions:
            acl_applied, acl_note = harden_directory_permissions(backup_dir)

        errors: list[RawExportError] = []
        raw_lists = self._client.list_todo_lists()
        lists_file = backup_dir / "lists.json"
        _write_json_file(lists_file, raw_lists)

        normalized_lists: list[NormalizedList] = []
        normalized_tasks: list[NormalizedTask] = []
        list_dir_map: dict[str, str] = {}
        used_dirs: set[str] = set()
        recorded_files: list[Path] = [lists_file]

        checklist_total = 0
        linked_total = 0
        attachment_total = 0

        total_lists = len(raw_lists)
        for idx, raw_list in enumerate(raw_lists, start=1):
            list_id = str(raw_list.get("id", ""))
            normalized_lists.append(normalize_list(raw_list))
            dir_name = self._allocate_list_dir(list_id, used_dirs)
            list_dir_map[list_id] = dir_name
            list_dir = backup_dir / "lists" / dir_name
            list_dir.mkdir(parents=True, exist_ok=True)

            raw_tasks: list[dict[str, Any]] = []
            try:
                raw_tasks = self._client.list_tasks(list_id, include_completed=include_completed)
            except GraphAPIError as exc:
                errors.append(
                    RawExportError(
                        stage="list_tasks",
                        list_id=list_id,
                        http_status=exc.status_code,
                        error_code=exc.error_code,
                        message=str(exc),
                    )
                )
            logger.info("Export progress: list %d/%d (%d tasks)", idx, total_lists, len(raw_tasks))

            checklist_by_task: dict[str, list[dict[str, Any]]] = {}
            linked_by_task: dict[str, list[dict[str, Any]]] = {}
            attachments_by_task: dict[str, list[dict[str, Any]]] = {}

            enc_list = quote(list_id, safe="")
            batch_items: list[tuple[str, str]] = []
            task_ids: list[str] = []
            attachment_tasks: set[str] = set()
            for idx_t, raw_task in enumerate(raw_tasks):
                task_id = str(raw_task.get("id", ""))
                task_ids.append(task_id)
                enc_task = quote(task_id, safe="")
                base_rel = f"/me/todo/lists/{enc_list}/tasks/{enc_task}"
                batch_items.append((f"chk:{idx_t}", f"{base_rel}/checklistItems"))
                batch_items.append((f"lnk:{idx_t}", f"{base_rel}/linkedResources"))
                if raw_task.get("hasAttachments") is True:
                    attachment_tasks.add(task_id)
                    batch_items.append((f"att:{idx_t}", f"{base_rel}/attachments"))

            sub_results = self._client.get_collections_batched(
                batch_items,
                batch_size=self._batch_size,
            )

            for idx_t, raw_task in enumerate(raw_tasks):
                task_id = task_ids[idx_t]

                chk_res = sub_results.get(f"chk:{idx_t}", [])
                if isinstance(chk_res, GraphAPIError):
                    checklist_items: list[dict[str, Any]] = []
                    errors.append(
                        RawExportError(
                            stage="checklist_items",
                            list_id=list_id,
                            task_id=task_id,
                            http_status=chk_res.status_code,
                            error_code=chk_res.error_code,
                            message=str(chk_res),
                        )
                    )
                else:
                    checklist_items = chk_res
                checklist_by_task[task_id] = checklist_items
                checklist_total += len(checklist_items)

                lnk_res = sub_results.get(f"lnk:{idx_t}", [])
                if isinstance(lnk_res, GraphAPIError):
                    linked_resources: list[dict[str, Any]] = []
                    errors.append(
                        RawExportError(
                            stage="linked_resources",
                            list_id=list_id,
                            task_id=task_id,
                            http_status=lnk_res.status_code,
                            error_code=lnk_res.error_code,
                            message=str(lnk_res),
                        )
                    )
                else:
                    linked_resources = lnk_res
                linked_by_task[task_id] = linked_resources
                linked_total += len(linked_resources)

                attachments_meta: list[dict[str, Any]] = []
                if task_id in attachment_tasks:
                    att_res = sub_results.get(f"att:{idx_t}", [])
                    if isinstance(att_res, GraphAPIError):
                        errors.append(
                            RawExportError(
                                stage="attachments_meta",
                                list_id=list_id,
                                task_id=task_id,
                                http_status=att_res.status_code,
                                error_code=att_res.error_code,
                                message=str(att_res),
                            )
                        )
                    else:
                        attachments_meta = att_res
                attachments_by_task[task_id] = attachments_meta
                attachment_total += len(attachments_meta)

                normalized_tasks.append(
                    normalize_task(
                        raw_task,
                        list_id=list_id,
                        checklist_items=checklist_items,
                        linked_resources=linked_resources,
                        attachments_meta=attachments_meta,
                    )
                )

            tasks_file = list_dir / "tasks.json"
            checklist_file = list_dir / "checklist_items.json"
            linked_file = list_dir / "linked_resources.json"
            attachments_file = list_dir / "attachments_meta.json"
            _write_json_file(tasks_file, raw_tasks)
            _write_json_file(checklist_file, checklist_by_task)
            _write_json_file(linked_file, linked_by_task)
            _write_json_file(attachments_file, attachments_by_task)
            recorded_files.extend([tasks_file, checklist_file, linked_file, attachments_file])

        normalized_export = NormalizedExport(
            schema_version=SCHEMA_VERSION,
            tool_version=TOOL_VERSION,
            exported_at_utc=exported_at,
            include_completed=include_completed,
            lists=normalized_lists,
            tasks=normalized_tasks,
            errors=errors,
        )
        normalized_file = backup_dir / "normalized.json"
        _write_json_file(normalized_file, normalized_export.model_dump(mode="json"))
        recorded_files.append(normalized_file)

        file_checksums = sorted(
            (_rel_checksum(backup_dir, fp) for fp in recorded_files),
            key=lambda entry: entry.relative_path,
        )
        manifest = RawExportManifest(
            schema_version=SCHEMA_VERSION,
            tool_version=TOOL_VERSION,
            exported_at_utc=exported_at,
            account_id_hash=self._account_id_hash,
            requested_scope=MS_REQUIRED_SCOPE,
            include_completed=include_completed,
            list_count=len(normalized_lists),
            task_count=len(normalized_tasks),
            checklist_item_count=checklist_total,
            linked_resource_count=linked_total,
            attachment_meta_count=attachment_total,
            error_count=len(errors),
            list_dir_map=list_dir_map,
            files=file_checksums,
            errors=errors,
            acl_applied=acl_applied,
            acl_note=acl_note,
        )
        manifest_file = backup_dir / "manifest.json"
        _write_json_file(manifest_file, manifest.model_dump(mode="json"))

        if self._make_read_only:
            set_files_read_only(backup_dir)

        return backup_dir, manifest
