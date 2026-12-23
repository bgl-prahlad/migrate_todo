"""Google Tasks REST API v1 client with pagination, safe retries, and no blind create retries."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import quote, urlencode, urlparse

import httpx

from migrate_todo.auth.google import GoogleTokenProvider
from migrate_todo.config import redact_secrets
from migrate_todo.destinations.base import DestinationAuthError, DestinationError

logger = logging.getLogger(__name__)

GOOGLE_TASKS_REST_BASE = "https://tasks.googleapis.com/tasks/v1"
GOOGLE_TASKS_ALLOWED_HOST = "tasks.googleapis.com"
RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}


class RestHttpResponse(Protocol):
    """Minimal HTTP response interface returned by `RestTransport`."""

    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    def json(self) -> Any: ...
    @property
    def text(self) -> str: ...


class RestTransport(Protocol):
    """Dependency-injection interface satisfied by `httpx.Client` or test fakes."""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> RestHttpResponse: ...

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> RestHttpResponse: ...


def _validate_rest_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != GOOGLE_TASKS_ALLOWED_HOST:
        raise DestinationError(
            f"Refusing to send Google Tasks REST request to host '{parsed.hostname}'."
        )


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return val
    return None


def _extract_google_error_info(resp: RestHttpResponse) -> tuple[str | None, str]:
    try:
        payload = resp.json()
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            err = payload["error"]
            msg = err.get("message")
            reason: str | None = None
            errors = err.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                r = errors[0].get("reason")
                if isinstance(r, str):
                    reason = r
            msg_str = (
                redact_secrets(msg) if isinstance(msg, str) and msg else f"HTTP {resp.status_code}"
            )
            return reason, msg_str
    except ValueError:
        pass
    return None, redact_secrets((resp.text or f"HTTP {resp.status_code}")[:300])


def _is_google_rate_limit_403(reason: str | None, message: str) -> bool:
    if reason in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}:
        return True
    lower = message.lower()
    return "quota exceeded" in lower or "rate limit" in lower


class GoogleTasksRestClient:
    """Standard Google Tasks REST v1 client (never deletes lists or tasks automatically)."""

    def __init__(
        self,
        token_provider: GoogleTokenProvider,
        transport: RestTransport,
        *,
        base_url: str = GOOGLE_TASKS_REST_BASE,
        max_read_retries: int = 5,
        base_delay_seconds: float = 1.0,
        max_delay_seconds: float = 60.0,
        timeout_seconds: float = 30.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token_provider = token_provider
        self._transport = transport
        self._base_url = base_url.rstrip("/")
        _validate_rest_url(self._base_url)
        self._max_read_retries = max_read_retries
        self._base_delay = base_delay_seconds
        self._max_delay = max_delay_seconds
        self._timeout = timeout_seconds
        self._sleep = sleep_fn

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        is_create: bool = False,
    ) -> dict[str, Any]:
        _validate_rest_url(url)
        attempt = 0
        refreshed_once = False

        while True:
            token = self._token_provider.get_access_token(force_refresh=False)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if method == "POST":
                headers["Content-Type"] = "application/json"

            try:
                if method == "GET":
                    resp = self._transport.get(url, headers=headers, timeout=self._timeout)
                else:
                    resp = self._transport.post(
                        url,
                        headers=headers,
                        json=json_body,
                        timeout=self._timeout,
                    )
            except (TimeoutError, OSError, httpx.TransportError) as exc:
                if not is_create and attempt < self._max_read_retries:
                    delay = min(self._base_delay * (2**attempt), self._max_delay)
                    logger.warning(
                        "Transient network error (%s) on REST %s; retry %s/%s in %.1fs",
                        type(exc).__name__,
                        method,
                        attempt + 1,
                        self._max_read_retries,
                        delay,
                    )
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise DestinationError(
                    f"Google Tasks REST network failure on {method} ({type(exc).__name__}).",
                    ambiguous=is_create,
                ) from exc

            status = resp.status_code
            if 200 <= status < 300:
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise DestinationError(
                        "Unexpected non-object JSON payload from Google Tasks REST.",
                        status_code=status,
                        ambiguous=is_create,
                    )
                return payload

            if status == 401 and not refreshed_once:
                refreshed_once = True
                logger.info("Google Tasks REST returned 401; attempting one token refresh.")
                self._token_provider.get_access_token(force_refresh=True)
                continue

            if status in {401, 403}:
                reason, err_msg = _extract_google_error_info(resp)
                # Google Tasks returns HTTP 403 (not 429) on per-minute Quota Exceeded; the
                # request is rejected before commit so retrying after a cooldown is safe.
                if (
                    status == 403
                    and _is_google_rate_limit_403(reason, err_msg)
                    and attempt < self._max_read_retries
                ):
                    ra = _get_header_ci(resp.headers, "Retry-After")
                    cooldown = min(60.0 * (2**attempt), 300.0)
                    try:
                        delay = min(max(1.0, float(ra)), 300.0) if ra else cooldown
                    except ValueError:
                        delay = cooldown
                    logger.warning(
                        "Google Tasks REST quota/rate limit (HTTP 403, reason=%s); "
                        "pausing %.0fs before retry %s/%s.",
                        reason or "quotaExceeded",
                        delay,
                        attempt + 1,
                        self._max_read_retries,
                    )
                    self._sleep(delay)
                    attempt += 1
                    continue
                raise DestinationAuthError(
                    f"Google Tasks REST auth error (HTTP {status}): {err_msg}",
                    status_code=status,
                )

            if (
                not is_create
                and status in RETRYABLE_HTTP_STATUS
                and attempt < self._max_read_retries
            ):
                ra = _get_header_ci(resp.headers, "Retry-After")
                backoff = min(self._base_delay * (2**attempt), self._max_delay)
                try:
                    delay = min(max(0.0, float(ra)), self._max_delay) if ra else backoff
                except ValueError:
                    delay = backoff
                logger.warning(
                    "Google Tasks REST HTTP %s on read; retry %s/%s in %.1fs",
                    status,
                    attempt + 1,
                    self._max_read_retries,
                    delay,
                )
                self._sleep(delay)
                attempt += 1
                continue

            # On create: 429 means server rejected before committing (not ambiguous);
            # 5xx may have committed server-side, so flag ambiguous and halt without blind retry.
            is_ambiguous = is_create and status >= 500
            _, err_msg = _extract_google_error_info(resp)
            raise DestinationError(
                f"Google Tasks REST {method} failed (HTTP {status}): {err_msg}",
                status_code=status,
                ambiguous=is_ambiguous,
            )

    def verify_access(self) -> bool:
        """Verify Google Tasks access without reading task bodies."""
        self._request_json("GET", f"{self._base_url}/users/@me/lists?maxResults=1")
        return True

    def list_task_lists(self) -> list[dict[str, Any]]:
        """List all Google Tasks lists, following `nextPageToken`."""
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            params: dict[str, str] = {"maxResults": "1000"}
            if page_token:
                params["pageToken"] = page_token
            payload = self._request_json(
                "GET", f"{self._base_url}/users/@me/lists?{urlencode(params)}"
            )
            raw_items = payload.get("items", [])
            if isinstance(raw_items, list):
                items.extend(i for i in raw_items if isinstance(i, dict))
            raw_next = payload.get("nextPageToken")
            if not isinstance(raw_next, str) or not raw_next:
                break
            if raw_next in seen_tokens:
                raise DestinationError("Circular nextPageToken in Google Tasks list_task_lists.")
            seen_tokens.add(raw_next)
            page_token = raw_next
        return items

    def create_task_list(self, title: str) -> dict[str, Any]:
        """Create a new Google Tasks list (no blind retry on ambiguous failure)."""
        return self._request_json(
            "POST",
            f"{self._base_url}/users/@me/lists",
            json_body={"title": title},
            is_create=True,
        )

    def list_tasks(
        self,
        task_list_id: str,
        *,
        show_completed: bool = True,
        show_hidden: bool = True,
    ) -> list[dict[str, Any]]:
        """List all tasks in a list. Defaults include completed AND hidden tasks (UI default)."""
        enc_list = quote(task_list_id, safe="")
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            params: dict[str, str] = {
                "maxResults": "100",
                "showCompleted": "true" if show_completed else "false",
                "showHidden": "true" if show_hidden else "false",
            }
            if page_token:
                params["pageToken"] = page_token
            url = f"{self._base_url}/lists/{enc_list}/tasks?{urlencode(params)}"
            payload = self._request_json("GET", url)
            raw_items = payload.get("items", [])
            if isinstance(raw_items, list):
                items.extend(i for i in raw_items if isinstance(i, dict))
            raw_next = payload.get("nextPageToken")
            if not isinstance(raw_next, str) or not raw_next:
                break
            if raw_next in seen_tokens:
                raise DestinationError("Circular nextPageToken in Google Tasks list_tasks.")
            seen_tokens.add(raw_next)
            page_token = raw_next
        return items

    def create_task(
        self,
        task_list_id: str,
        *,
        title: str,
        notes: str = "",
        due_rfc3339: str | None = None,
        status: str = "needsAction",
        parent_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a task or single-level subtask (no blind retry on ambiguous failure)."""
        enc_list = quote(task_list_id, safe="")
        url = f"{self._base_url}/lists/{enc_list}/tasks"
        if parent_task_id:
            url = f"{url}?{urlencode({'parent': parent_task_id})}"
        body: dict[str, Any] = {"title": title, "status": status}
        if notes:
            body["notes"] = notes
        if due_rfc3339:
            body["due"] = due_rfc3339
        return self._request_json("POST", url, json_body=body, is_create=True)
