"""Unit tests for GoogleTasksRestClient pagination, retries, and ambiguous create safety."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from migrate_todo.auth.google import GOOGLE_SCOPE_TASKS, GoogleAccountSummary
from migrate_todo.destinations.base import DestinationError
from migrate_todo.destinations.google_rest import GoogleTasksRestClient


class _FakeGoogleToken:
    def __init__(self) -> None:
        self.refresh_calls = 0

    def get_access_token(self, force_refresh: bool = False) -> str:
        if force_refresh:
            self.refresh_calls += 1
        return "synthetic-rest-token"

    def get_session_summary(self) -> GoogleAccountSummary:
        return GoogleAccountSummary(
            backend="rest",
            scopes=(GOOGLE_SCOPE_TASKS,),
            token_cache_key="google_tasks_rest_write",
            client_id_hash="1234567890abcdef",
        )


@dataclass
class _FakeResp:
    status_code: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        return self.payload

    @property
    def text(self) -> str:
        return str(self.payload)


class _FakeRestTransport:
    def __init__(self, items: list[_FakeResp | Exception]) -> None:
        self._items = list(items)
        self.calls: list[tuple[str, str, Any]] = []

    def get(self, url: str, *, headers: Any = None, timeout: float | None = None) -> _FakeResp:
        self.calls.append(("GET", url, None))
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(
        self,
        url: str,
        *,
        headers: Any = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> _FakeResp:
        self.calls.append(("POST", url, json))
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_list_tasks_passes_show_completed_and_hidden_and_paginates() -> None:
    transport = _FakeRestTransport(
        [
            _FakeResp(200, {"items": [{"id": "t1"}], "nextPageToken": "pg2"}),
            _FakeResp(200, {"items": [{"id": "t2"}]}),
        ]
    )
    client = GoogleTasksRestClient(_FakeGoogleToken(), transport)
    items = client.list_tasks("list-1", show_completed=True, show_hidden=True)
    assert [i["id"] for i in items] == ["t1", "t2"]
    first_url = transport.calls[0][1]
    assert "showCompleted=true" in first_url
    assert "showHidden=true" in first_url
    assert "pageToken=pg2" in transport.calls[1][1]


def test_create_task_does_not_blindly_retry_on_timeout_or_500() -> None:
    t1 = _FakeRestTransport([TimeoutError("read timed out")])
    c1 = GoogleTasksRestClient(_FakeGoogleToken(), t1)
    with pytest.raises(DestinationError) as exc1:
        c1.create_task("list-1", title="Test")
    assert exc1.value.ambiguous is True
    assert len(t1.calls) == 1

    t2 = _FakeRestTransport([_FakeResp(503, {"error": {"message": "backend error"}})])
    c2 = GoogleTasksRestClient(_FakeGoogleToken(), t2)
    with pytest.raises(DestinationError) as exc2:
        c2.create_task("list-1", title="Test")
    assert exc2.value.ambiguous is True
    assert len(t2.calls) == 1


def test_read_retries_429_and_respects_retry_after() -> None:
    sleeps: list[float] = []
    transport = _FakeRestTransport(
        [
            _FakeResp(429, {"error": {"message": "Quota"}}, headers={"Retry-After": "4"}),
            _FakeResp(200, {"items": [{"id": "l1"}]}),
        ]
    )
    client = GoogleTasksRestClient(_FakeGoogleToken(), transport, sleep_fn=sleeps.append)
    lists = client.list_task_lists()
    assert lists == [{"id": "l1"}]
    assert sleeps == [4.0]


def test_create_subtask_passes_parent_query_param() -> None:
    transport = _FakeRestTransport([_FakeResp(200, {"id": "sub-1", "parent": "parent-1"})])
    client = GoogleTasksRestClient(_FakeGoogleToken(), transport)
    res = client.create_task("list-1", title="Child", parent_task_id="parent-1")
    assert res["id"] == "sub-1"
    assert "parent=parent-1" in transport.calls[0][1]


def test_rejects_foreign_rest_host() -> None:
    with pytest.raises(DestinationError, match="host"):
        GoogleTasksRestClient(
            _FakeGoogleToken(),
            _FakeRestTransport([]),
            base_url="https://evil.example.test/tasks/v1",
        )


def test_create_retries_403_quota_exceeded_after_cooldown() -> None:
    sleeps: list[float] = []
    transport = _FakeRestTransport(
        [
            _FakeResp(
                403,
                {
                    "error": {
                        "message": "Quota Exceeded",
                        "errors": [{"reason": "rateLimitExceeded"}],
                    }
                },
            ),
            _FakeResp(200, {"id": "t-after-wait"}),
        ]
    )
    client = GoogleTasksRestClient(_FakeGoogleToken(), transport, sleep_fn=sleeps.append)
    res = client.create_task("list-1", title="Delayed task")
    assert res["id"] == "t-after-wait"
    assert sleeps == [60.0]
