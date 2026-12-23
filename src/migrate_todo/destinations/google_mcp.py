"""Optional Google Tasks MCP Streamable HTTP client with `tools/list` capability probing."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import urlparse

from migrate_todo.auth.google import GoogleTokenProvider
from migrate_todo.config import TOOL_VERSION, redact_secrets
from migrate_todo.destinations.base import (
    DestinationAuthError,
    DestinationError,
    McpCapabilities,
)

logger = logging.getLogger(__name__)

GOOGLE_MCP_PUBLIC_URL = "https://tasksmcp.googleapis.com/mcp/v1"
GOOGLE_MCP_SELF_URL = "https://tasksmcp.googleapis.com/mcp/v1self"
GOOGLE_MCP_ALLOWED_HOST = "tasksmcp.googleapis.com"
MCP_PROTOCOL_VERSION = "2025-03-26"

READ_ONLY_MCP_TOOLS = {
    "list_task_lists",
    "list_tasks",
    "get_task",
}
RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}


class McpHttpResponse(Protocol):
    """Minimal HTTP response protocol returned by `McpTransport`."""

    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    @property
    def text(self) -> str: ...


class McpTransport(Protocol):
    """Dependency-injection interface satisfied by `httpx.Client` or test fakes."""

    def post(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> McpHttpResponse: ...


class McpToolError(DestinationError):
    """Raised when an MCP JSON-RPC call returns a protocol or tool-level error."""

    def __init__(
        self,
        message: str,
        *,
        rpc_code: int | None = None,
        tool_name: str | None = None,
        status_code: int | None = None,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(message, status_code=status_code, ambiguous=ambiguous)
        self.rpc_code = rpc_code
        self.tool_name = tool_name


def _validate_mcp_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != GOOGLE_MCP_ALLOWED_HOST:
        raise DestinationError(
            f"Refusing to connect to non-Google Tasks MCP endpoint host '{parsed.hostname}'."
        )


def _get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return val
    return None


def parse_mcp_response_body(text: str, content_type: str | None) -> dict[str, Any]:
    """Parse Streamable HTTP MCP response formatted as either JSON or SSE (`text/event-stream`)."""
    ct = (content_type or "").lower()
    stripped = text.strip()
    if not stripped:
        raise McpToolError("Google Tasks MCP returned an empty response body.")

    if "text/event-stream" in ct or stripped.startswith(("event:", "data:")):
        data_lines: list[str] = []
        last_json: dict[str, Any] | None = None
        for line in stripped.splitlines():
            line_stripped = line.strip()
            if line_stripped.startswith("data:"):
                payload = line_stripped[5:].strip()
                if payload and payload != "[DONE]":
                    data_lines.append(payload)
            elif line_stripped == "" and data_lines:
                raw_chunk = "\n".join(data_lines)
                data_lines.clear()
                parsed = json.loads(raw_chunk)
                if isinstance(parsed, dict):
                    last_json = parsed
        if data_lines:
            raw_chunk = "\n".join(data_lines)
            parsed = json.loads(raw_chunk)
            if isinstance(parsed, dict):
                last_json = parsed
        if last_json is None:
            raise McpToolError("Could not locate JSON-RPC message inside SSE MCP response.")
        return last_json

    parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise McpToolError("Google Tasks MCP returned non-object JSON-RPC response.")
    return parsed


def _extract_tool_payload(result: dict[str, Any], tool_name: str) -> Any:
    """Extract structured or JSON-text content from an MCP `tools/call` result."""
    if result.get("isError") is True:
        content = result.get("content", [])
        detail = _extract_text_blocks(content) or "MCP tool returned isError=true."
        raise McpToolError(f"MCP tool '{tool_name}' failed: {detail}", tool_name=tool_name)

    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]

    content = result.get("content")
    if isinstance(content, list):
        text = _extract_text_blocks(content)
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return {"text": text}
    return result


def _extract_text_blocks(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    texts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text")
            if isinstance(txt, str):
                texts.append(txt)
    return "\n".join(texts)


def _deref_schema(
    node: dict[str, Any],
    defs: Mapping[str, Any],
    seen: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Expand local `#/$defs/...` or `#/definitions/...` refs safely for schema inspection."""
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/")):
        name = ref.rsplit("/", 1)[-1]
        if name in seen:
            return {"$circularRef": name}
        target = defs.get(name)
        if isinstance(target, dict):
            return _deref_schema(target, defs, seen | {name})
    expanded: dict[str, Any] = {}
    for key, val in node.items():
        if key in {"$defs", "definitions"}:
            continue
        if isinstance(val, dict):
            expanded[key] = _deref_schema(val, defs, seen)
        elif isinstance(val, list):
            expanded[key] = [
                _deref_schema(item, defs, seen) if isinstance(item, dict) else item
                for item in val
            ]
        else:
            expanded[key] = val
    return expanded


class GoogleTasksMcpClient:
    """JSON-RPC 2.0 client for `tasksmcp.googleapis.com` with strict mutation safety."""

    def __init__(
        self,
        token_provider: GoogleTokenProvider,
        transport: McpTransport,
        *,
        endpoint: str = GOOGLE_MCP_PUBLIC_URL,
        timeout_seconds: float = 30.0,
        max_read_retries: int = 3,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        _validate_mcp_url(endpoint)
        self._token_provider = token_provider
        self._transport = transport
        self._endpoint = endpoint
        self._timeout = timeout_seconds
        self._max_read_retries = max_read_retries
        self._sleep = sleep_fn
        self._next_id = 1
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._last_tools_list_http_status: int | None = None

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        is_read_only: bool,
        tool_name: str | None = None,
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params

        attempt = 0
        refreshed_once = False
        while True:
            token = self._token_provider.get_access_token(force_refresh=False)
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id

            try:
                resp = self._transport.post(
                    self._endpoint,
                    headers=headers,
                    json=body,
                    timeout=self._timeout,
                )
            except Exception as exc:
                # Never blindly retry mutations on network timeout/drop.
                raise McpToolError(
                    f"Network error calling MCP '{method}' ({type(exc).__name__}): "
                    f"{redact_secrets(str(exc))}",
                    tool_name=tool_name,
                    ambiguous=not is_read_only,
                ) from exc

            sid = _get_header_ci(resp.headers, "Mcp-Session-Id")
            if sid:
                self._session_id = sid

            if resp.status_code == 401 and not refreshed_once:
                refreshed_once = True
                logger.info("Google Tasks MCP returned 401; attempting one token refresh.")
                self._token_provider.get_access_token(force_refresh=True)
                continue
            if resp.status_code in {401, 403}:
                # Google Tasks MCP may return HTTP 403 with a valid `tools/list` JSON-RPC schema
                # when queried with `tasks.readonly`. Capture schema strictly for discovery while
                # still rejecting 403 on all other calls.
                if method == "tools/list" and resp.status_code == 403:
                    try:
                        ct = _get_header_ci(resp.headers, "Content-Type")
                        candidate = parse_mcp_response_body(resp.text, ct)
                        candidate_result = candidate.get("result")
                        if isinstance(candidate_result, dict) and isinstance(
                            candidate_result.get("tools"), list
                        ):
                            logger.warning(
                                "Google Tasks MCP tools/list returned HTTP 403 with a valid "
                                "tool schema payload (likely tasks.readonly or client setting)."
                            )
                            self._last_tools_list_http_status = 403
                            return candidate_result
                    except (ValueError, McpToolError):
                        pass
                raise DestinationAuthError(
                    f"Google Tasks MCP rejected access (HTTP {resp.status_code}): "
                    f"{redact_secrets(resp.text[:300])}",
                    status_code=resp.status_code,
                )
            if (
                is_read_only
                and resp.status_code in RETRYABLE_HTTP_STATUS
                and attempt < self._max_read_retries
            ):
                delay = min(0.5 * (2**attempt), 15.0)
                logger.warning(
                    "Transient MCP HTTP %s on read '%s'; retry %s/%s in %.1fs",
                    resp.status_code,
                    method,
                    attempt + 1,
                    self._max_read_retries,
                    delay,
                )
                self._sleep(delay)
                attempt += 1
                continue
            if not (200 <= resp.status_code < 300):
                raise McpToolError(
                    f"Google Tasks MCP HTTP {resp.status_code} on '{method}': "
                    f"{redact_secrets(resp.text[:300])}",
                    tool_name=tool_name,
                    status_code=resp.status_code,
                    ambiguous=(not is_read_only and resp.status_code >= 500),
                )

            ct = _get_header_ci(resp.headers, "Content-Type")
            envelope = parse_mcp_response_body(resp.text, ct)
            if "error" in envelope and isinstance(envelope["error"], dict):
                err = envelope["error"]
                rpc_code = err.get("code") if isinstance(err.get("code"), int) else None
                msg = str(err.get("message", "Unknown MCP JSON-RPC error"))
                raise McpToolError(
                    f"MCP error on '{method}' (code={rpc_code}): {redact_secrets(msg)}",
                    rpc_code=rpc_code,
                    tool_name=tool_name,
                    status_code=resp.status_code,
                )
            result = envelope.get("result")
            if not isinstance(result, dict):
                raise McpToolError(
                    f"MCP response for '{method}' missing object 'result'.",
                    tool_name=tool_name,
                )
            return result

    def initialize(self) -> dict[str, Any]:
        """Perform MCP initialize handshake."""
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "migrate-todo-probe", "version": TOOL_VERSION},
            },
            is_read_only=True,
        )
        pv = result.get("protocolVersion")
        if isinstance(pv, str):
            self._protocol_version = pv
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        """Call `tools/list` to discover live tool schemas."""
        result = self._rpc("tools/list", {}, is_read_only=True)
        tools = result.get("tools", [])
        if not isinstance(tools, list):
            raise McpToolError("MCP `tools/list` returned non-list 'tools'.")
        return [t for t in tools if isinstance(t, dict)]

    def probe_capabilities(self) -> McpCapabilities:
        """Initialize and inspect the live `create_task` schema without writing any tasks."""
        self.initialize()
        tools = self.list_tools()
        tool_names = sorted(str(t["name"]) for t in tools if isinstance(t.get("name"), str))
        create_tool = next((t for t in tools if t.get("name") == "create_task"), None)
        notes: list[str] = []
        if self._last_tools_list_http_status == 403:
            notes.append(
                "tools/list returned HTTP 403 alongside a valid schema payload; verify whether "
                "`tasksmcp.googleapis.com` is enabled, the OAuth client allows AI-powered agents, "
                "or full `tasks` scope is required for `tools/call`."
            )
        raw_schema: dict[str, Any] = {}
        props: dict[str, Any] = {}
        rec_schema: dict[str, Any] = {}

        if create_tool is None:
            notes.append("create_task tool not exposed on this endpoint.")
        else:
            schema = create_tool.get("inputSchema")
            if isinstance(schema, dict):
                raw_schema = schema
                raw_props = schema.get("properties")
                if isinstance(raw_props, dict):
                    props = raw_props
                defs: dict[str, Any] = {}
                if isinstance(schema.get("$defs"), dict):
                    defs.update(schema["$defs"])
                if isinstance(schema.get("definitions"), dict):
                    defs.update(schema["definitions"])
                rec_prop = props.get("recurrenceRule")
                if isinstance(rec_prop, dict):
                    rec_schema = _deref_schema(rec_prop, defs)
            else:
                notes.append("create_task returned no inputSchema object.")

        return McpCapabilities(
            endpoint=self._endpoint,
            protocol_version=self._protocol_version,
            tool_names=tool_names,
            supports_delete_task="delete_task" in tool_names,
            supports_delete_task_list="delete_task_list" in tool_names,
            create_task_fields=sorted(props.keys()),
            has_recurrence_rule="recurrenceRule" in props,
            has_scheduled_date="scheduledDate" in props,
            has_scheduled_time="scheduledTime" in props,
            has_deadline_date="deadlineDate" in props,
            has_parent_task_id="parentTaskId" in props,
            recurrence_rule_schema=rec_schema,
            raw_create_task_schema=raw_schema,
            notes=notes,
        )

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        result = self._rpc(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            is_read_only=name in READ_ONLY_MCP_TOOLS,
            tool_name=name,
        )
        return _extract_tool_payload(result, name)

    def list_task_lists(self) -> Any:
        return self.call_tool("list_task_lists", {})

    def create_task_list(self, title: str) -> Any:
        return self.call_tool("create_task_list", {"title": title})

    def list_tasks(self, task_list_id: str) -> Any:
        return self.call_tool("list_tasks", {"taskListId": task_list_id})

    def get_task(self, task_id: str, task_list_id: str | None = None) -> Any:
        # Verified live on tasksmcp.googleapis.com/mcp/v1: `get_task` rejects `taskListId`.
        del task_list_id
        return self.call_tool("get_task", {"taskId": task_id})

    def create_task(self, arguments: dict[str, Any]) -> Any:
        return self.call_tool("create_task", arguments)

    def complete_task(self, task_id: str, task_list_id: str | None = None) -> Any:
        # Verified schema: `complete_task` identifies task by `taskId` only.
        del task_list_id
        return self.call_tool("complete_task", {"taskId": task_id})

    def delete_task(self, task_id: str, task_list_id: str | None = None) -> Any:
        # Verified schema: `delete_task` identifies task by `taskId` only.
        del task_list_id
        return self.call_tool("delete_task", {"taskId": task_id})

    def delete_task_list(self, task_list_id: str) -> Any:
        return self.call_tool("delete_task_list", {"taskListId": task_list_id})
