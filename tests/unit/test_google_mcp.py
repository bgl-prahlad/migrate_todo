"""Unit tests for GoogleTasksMcpClient transport, SSE parsing, capability probe, and safety."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from migrate_todo.auth.google import GOOGLE_SCOPE_TASKS, GoogleAccountSummary
from migrate_todo.destinations.base import DestinationError
from migrate_todo.destinations.google_mcp import (
    GOOGLE_MCP_SELF_URL,
    GoogleTasksMcpClient,
    McpToolError,
    parse_mcp_response_body,
)


class _FakeGoogleTokenProvider:
    def __init__(self) -> None:
        self.refresh_calls = 0

    def get_access_token(self, force_refresh: bool = False) -> str:
        if force_refresh:
            self.refresh_calls += 1
        return "synthetic-google-token"

    def get_session_summary(self) -> GoogleAccountSummary:
        return GoogleAccountSummary(
            backend="mcp",
            scopes=(GOOGLE_SCOPE_TASKS,),
            token_cache_key="google_tasks_mcp_write",
            client_id_hash="abcdef0123456789",
        )


@dataclass
class _FakeMcpResp:
    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=lambda: {"Content-Type": "application/json"})


class _FakeMcpTransport:
    def __init__(self, items: list[_FakeMcpResp | Exception]) -> None:
        self._items = list(items)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(
        self,
        url: str,
        *,
        headers: Any = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> _FakeMcpResp:
        self.calls.append((url, json))
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _rpc_ok(rpc_id: int, result: dict[str, Any]) -> _FakeMcpResp:
    return _FakeMcpResp(200, json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result}))


def test_parse_mcp_response_supports_json_and_sse() -> None:
    plain = parse_mcp_response_body(
        '{"jsonrpc":"2.0","id":1,"result":{"ok":true}}',
        "application/json",
    )
    assert plain["result"]["ok"] is True

    sse = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":2,"result":{"from":"sse"}}\n\n'
    )
    parsed_sse = parse_mcp_response_body(sse, "text/event-stream")
    assert parsed_sse["result"]["from"] == "sse"


def test_rejects_non_google_mcp_endpoint() -> None:
    with pytest.raises(DestinationError, match="non-Google Tasks MCP endpoint"):
        GoogleTasksMcpClient(
            _FakeGoogleTokenProvider(),
            _FakeMcpTransport([]),
            endpoint="https://evil.example.test/mcp/v1",
        )


def test_probe_capabilities_expands_refs_and_detects_v1self() -> None:
    tools_payload = {
        "tools": [
            {"name": "list_tasks", "inputSchema": {"type": "object"}},
            {
                "name": "create_task",
                "inputSchema": {
                    "type": "object",
                    "$defs": {
                        "RecurrenceRule": {
                            "type": "object",
                            "properties": {
                                "weeklySchedule": {
                                    "type": "object",
                                    "properties": {"daysOfWeek": {"type": "array"}},
                                },
                                "monthlySchedule": {"$ref": "#/$defs/MonthlySchedule"},
                            },
                        },
                        "MonthlySchedule": {
                            "type": "object",
                            "properties": {"dayOfMonth": {"type": "integer"}},
                        },
                    },
                    "properties": {
                        "title": {"type": "string"},
                        "scheduledDate": {"type": "string"},
                        "scheduledTime": {"type": "string"},
                        "deadlineDate": {"type": "string"},
                        "parentTaskId": {"type": "string"},
                        "recurrenceRule": {"$ref": "#/$defs/RecurrenceRule"},
                    },
                },
            },
        ]
    }
    transport = _FakeMcpTransport(
        [
            _rpc_ok(1, {"protocolVersion": "2025-03-26", "capabilities": {}}),
            _rpc_ok(2, tools_payload),
        ]
    )
    client = GoogleTasksMcpClient(
        _FakeGoogleTokenProvider(),
        transport,
        endpoint=GOOGLE_MCP_SELF_URL,
    )
    caps = client.probe_capabilities()
    assert caps.supports_delete_task is False
    assert caps.has_recurrence_rule is True
    assert caps.has_scheduled_time is True
    assert caps.has_deadline_date is True
    assert caps.has_parent_task_id is True
    assert "dayOfMonth" in json.dumps(caps.recurrence_rule_schema)


def test_create_task_does_not_blindly_retry_on_network_timeout() -> None:
    transport = _FakeMcpTransport([TimeoutError("connection reset")])
    client = GoogleTasksMcpClient(_FakeGoogleTokenProvider(), transport)
    with pytest.raises(McpToolError) as exc_info:
        client.create_task({"title": "Synthetic"})
    assert exc_info.value.ambiguous is True
    assert len(transport.calls) == 1


def test_read_only_tool_retries_transient_503() -> None:
    sleeps: list[float] = []
    transport = _FakeMcpTransport(
        [
            _FakeMcpResp(503, "temporary outage"),
            _rpc_ok(1, {"structuredContent": {"tasks": [{"id": "t1"}]}}),
        ]
    )
    client = GoogleTasksMcpClient(
        _FakeGoogleTokenProvider(),
        transport,
        sleep_fn=sleeps.append,
    )
    res = client.list_tasks("list-1")
    assert res == {"tasks": [{"id": "t1"}]}
    assert len(transport.calls) == 2
    assert len(sleeps) == 1


def test_tool_is_error_raises_mcp_tool_error() -> None:
    transport = _FakeMcpTransport(
        [
            _rpc_ok(
                1,
                {
                    "isError": True,
                    "content": [{"type": "text", "text": "invalid recurrenceRule"}],
                },
            )
        ]
    )
    client = GoogleTasksMcpClient(_FakeGoogleTokenProvider(), transport)
    with pytest.raises(McpToolError, match="invalid recurrenceRule"):
        client.create_task({"title": "Bad"})


def test_probe_capabilities_accepts_403_only_when_tools_list_has_valid_schema() -> None:
    tools_payload = {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {
            "tools": [
                {"name": "list_task_lists", "inputSchema": {"type": "object"}},
                {
                    "name": "create_task",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "recurrenceRule": {"type": "object"},
                        },
                    },
                },
            ]
        },
    }
    transport = _FakeMcpTransport(
        [
            _rpc_ok(1, {"protocolVersion": "2025-03-26", "capabilities": {}}),
            _FakeMcpResp(403, json.dumps(tools_payload)),
        ]
    )
    client = GoogleTasksMcpClient(_FakeGoogleTokenProvider(), transport)
    caps = client.probe_capabilities()
    assert caps.has_recurrence_rule is True
    assert any("HTTP 403" in note for note in caps.notes)
