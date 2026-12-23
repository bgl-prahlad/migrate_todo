"""Unit tests for MicrosoftGraphTodoClient pagination, retries, token refresh, and guards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from conftest import FakeResponse, FakeTokenProvider, SequenceTransport
from migrate_todo.sources.ms_todo import (
    AuthenticationError,
    GraphAPIError,
    MicrosoftGraphTodoClient,
    RetryPolicy,
)


def test_pagination_follows_odata_nextlink_verbatim() -> None:
    page1_url = "https://graph.microsoft.com/v1.0/me/todo/lists"
    page2_url = "https://graph.microsoft.com/v1.0/me/todo/lists?$skiptoken=page2tok"
    transport = SequenceTransport(
        {
            page1_url: [FakeResponse(200, {"value": [{"id": "l1"}], "@odata.nextLink": page2_url})],
            page2_url: [FakeResponse(200, {"value": [{"id": "l2"}]})],
        }
    )
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    lists = client.list_todo_lists()
    assert [item["id"] for item in lists] == ["l1", "l2"]
    assert [url for url, _ in transport.requests] == [page1_url, page2_url]


def test_pagination_detects_loop() -> None:
    url = "https://graph.microsoft.com/v1.0/me/todo/lists"
    transport = SequenceTransport({url: [FakeResponse(200, {"value": [], "@odata.nextLink": url})]})
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    with pytest.raises(GraphAPIError, match=r"circular @odata\.nextLink"):
        client.list_todo_lists()


def test_rejects_delta_endpoints_and_foreign_nextlink_host() -> None:
    transport = SequenceTransport(
        [
            FakeResponse(
                200,
                {"value": [], "@odata.nextLink": "https://evil.example.test/steal-token"},
            )
        ]
    )
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    with pytest.raises(GraphAPIError, match="non-Graph URL host"):
        client.list_todo_lists()

    with pytest.raises(GraphAPIError, match="Delta endpoints are forbidden"):
        client._get_json("https://graph.microsoft.com/v1.0/me/todo/lists/delta")


def test_retries_429_honoring_numeric_and_http_date_retry_after() -> None:
    sleeps: list[float] = []
    future_date = format_datetime(datetime.now(UTC) + timedelta(seconds=5), usegmt=True)
    transport = SequenceTransport(
        [
            FakeResponse(
                429,
                {"error": {"code": "activityLimitReached", "message": "Slow down"}},
                headers={"Retry-After": "3"},
            ),
            FakeResponse(
                429,
                {"error": {"code": "activityLimitReached", "message": "Still slow"}},
                headers={"Retry-After": future_date},
            ),
            FakeResponse(503, {"error": {"code": "ServiceUnavailable", "message": "Retry"}}),
            FakeResponse(200, {"value": [{"id": "ok"}]}),
        ]
    )
    client = MicrosoftGraphTodoClient(
        FakeTokenProvider(),
        transport,
        retry_policy=RetryPolicy(max_retries=4, base_delay_seconds=0.5, jitter_ratio=0.0),
        sleep_fn=sleeps.append,
        rng_fn=lambda: 0.0,
    )
    result = client.list_todo_lists()
    assert result == [{"id": "ok"}]
    assert sleeps[0] == pytest.approx(3.0)
    assert 0.0 < sleeps[1] <= 5.5
    assert sleeps[2] == pytest.approx(2.0)


def test_401_triggers_single_forced_token_refresh() -> None:
    tokens = FakeTokenProvider(tokens=["expired-tok", "fresh-tok"])
    transport = SequenceTransport(
        [
            FakeResponse(
                401,
                {"error": {"code": "InvalidAuthenticationToken", "message": "Expired"}},
            ),
            FakeResponse(200, {"value": [{"id": "list-after-refresh"}]}),
        ]
    )
    client = MicrosoftGraphTodoClient(tokens, transport)
    lists = client.list_todo_lists()
    assert lists == [{"id": "list-after-refresh"}]
    assert tokens.calls == [False, True]
    assert transport.requests[1][1]["Authorization"] == "Bearer fresh-tok"


def test_401_after_refresh_raises_authentication_error() -> None:
    tokens = FakeTokenProvider(tokens=["expired-tok", "still-bad-tok"])
    transport = SequenceTransport(
        [
            FakeResponse(
                401,
                {"error": {"code": "InvalidAuthenticationToken", "message": "Expired"}},
            ),
            FakeResponse(
                401,
                {"error": {"code": "InvalidAuthenticationToken", "message": "Revoked"}},
            ),
        ]
    )
    client = MicrosoftGraphTodoClient(tokens, transport)
    with pytest.raises(AuthenticationError, match="after refresh"):
        client.list_todo_lists()


def test_list_tasks_filters_completed_when_excluded() -> None:
    transport = SequenceTransport(
        [
            FakeResponse(
                200,
                {
                    "value": [
                        {"id": "open-1", "status": "notStarted"},
                        {"id": "done-1", "status": "completed"},
                    ]
                },
            )
        ]
    )
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    tasks = client.list_tasks("list-1", include_completed=False)
    assert [t["id"] for t in tasks] == ["open-1"]
    assert "%24filter" in transport.requests[0][0] or "$filter" in transport.requests[0][0]


def test_verify_tasks_access_avoids_me_endpoint() -> None:
    transport = SequenceTransport([FakeResponse(200, {"value": [{"id": "l1"}]})])
    client = MicrosoftGraphTodoClient(FakeTokenProvider(), transport)
    assert client.verify_tasks_access() is True
    url = transport.requests[0][0]
    assert "/me/todo/lists" in url
    assert "%24top=1" in url
    assert "%24select=id" in url
    assert "/me?" not in url


def test_repeated_401_on_attachments_does_not_repeat_token_refresh() -> None:
    tokens = FakeTokenProvider(tokens=["tok-1", "tok-2"])
    transport = SequenceTransport(
        [
            FakeResponse(401, {"error": {"code": "Unauthorized", "message": "Denied"}}),
            FakeResponse(401, {"error": {"code": "Unauthorized", "message": "Still denied"}}),
            FakeResponse(401, {"error": {"code": "Unauthorized", "message": "Still denied 2"}}),
        ]
    )
    client = MicrosoftGraphTodoClient(tokens, transport)
    with pytest.raises(AuthenticationError):
        client.list_attachments_meta("l1", "t1")
    with pytest.raises(AuthenticationError):
        client.list_attachments_meta("l1", "t2")
    # Forced refresh was attempted only ONCE across both failing /attachments calls.
    assert tokens.calls.count(True) == 1


def test_batch_chains_depends_on_to_four_lanes_and_follows_nextlink() -> None:
    page2_url = "https://graph.microsoft.com/v1.0/me/todo/lists/l1/tasks/t0/checklistItems?$skip=2"
    items = [(f"chk:{i}", f"/me/todo/lists/l1/tasks/t{i}/checklistItems") for i in range(6)]
    first_batch_resps = [
        {
            "id": "chk:0",
            "status": 200,
            "body": {"value": [{"id": "c0"}], "@odata.nextLink": page2_url},
        },
        *[
            {"id": f"chk:{i}", "status": 200, "body": {"value": [{"id": f"c{i}"}]}}
            for i in range(1, 6)
        ],
    ]
    transport = SequenceTransport(
        {page2_url: [FakeResponse(200, {"value": [{"id": "c0b"}]})]},
        post_responses=[FakeResponse(200, {"responses": first_batch_resps})],
    )
    client = MicrosoftGraphTodoClient(
        FakeTokenProvider(),
        transport,
        retry_policy=RetryPolicy(batch_pause_seconds=0.0),
    )
    out = client.get_collections_batched(items, batch_size=20, max_concurrency=4)
    assert len(transport.post_calls) == 1
    sent_reqs = transport.post_calls[0][1]["requests"]
    assert len(sent_reqs) == 6
    # First 4 items have no dependsOn (4 parallel lanes); items 4 & 5 chain onto 0 & 1.
    assert "dependsOn" not in sent_reqs[0]
    assert "dependsOn" not in sent_reqs[3]
    assert sent_reqs[4]["dependsOn"] == ["chk:0"]
    assert sent_reqs[5]["dependsOn"] == ["chk:1"]
    assert out["chk:0"] == [{"id": "c0"}, {"id": "c0b"}]
    assert out["chk:5"] == [{"id": "c5"}]


def test_batch_handles_per_item_429_retry_after_and_isolates_401() -> None:
    sleeps: list[float] = []
    items = [
        ("ok", "/me/todo/lists/l1/tasks/t1/checklistItems"),
        ("throttled", "/me/todo/lists/l1/tasks/t2/checklistItems"),
        ("att401", "/me/todo/lists/l1/tasks/t3/attachments"),
    ]
    transport = SequenceTransport(
        {},
        post_responses=[
            FakeResponse(
                200,
                {
                    "responses": [
                        {"id": "ok", "status": 200, "body": {"value": [{"id": "c1"}]}},
                        {
                            "id": "throttled",
                            "status": 429,
                            "headers": {"Retry-After": "120"},
                            "body": {"error": {"code": "activityLimitReached", "message": "Wait"}},
                        },
                        {
                            "id": "att401",
                            "status": 401,
                            "body": {"error": {"code": "Unauthorized", "message": "Denied"}},
                        },
                    ]
                },
            ),
            # Second batch retries throttled + att401 (after one silent refresh attempt).
            FakeResponse(
                200,
                {
                    "responses": [
                        {"id": "throttled", "status": 200, "body": {"value": [{"id": "c2"}]}},
                        {
                            "id": "att401",
                            "status": 401,
                            "body": {"error": {"code": "Unauthorized", "message": "Still denied"}},
                        },
                    ]
                },
            ),
        ],
    )
    tokens = FakeTokenProvider(tokens=["tok-1", "tok-2"])
    client = MicrosoftGraphTodoClient(
        tokens,
        transport,
        retry_policy=RetryPolicy(max_retries=3, max_delay_seconds=600.0, batch_pause_seconds=0.0),
        sleep_fn=sleeps.append,
        rng_fn=lambda: 0.0,
    )
    out = client.get_collections_batched(items)
    assert out["ok"] == [{"id": "c1"}]
    assert out["throttled"] == [{"id": "c2"}]
    assert isinstance(out["att401"], AuthenticationError)
    # Full 120s Retry-After honored (not capped at 60s!).
    assert sleeps == [pytest.approx(120.0)]
    assert tokens.calls.count(True) == 1


def test_batch_rejects_write_or_delta_and_falls_back_on_405() -> None:
    client = MicrosoftGraphTodoClient(
        FakeTokenProvider(),
        SequenceTransport({}),
        retry_policy=RetryPolicy(batch_pause_seconds=0.0),
    )
    with pytest.raises(GraphAPIError, match="Only GET sub-requests"):
        client._post_batch_raw(
            [{"id": "1", "method": "DELETE", "url": "/me/todo/lists/l1"}]
        )
    with pytest.raises(GraphAPIError, match="Delta endpoints are forbidden"):
        client._post_batch_raw(
            [{"id": "1", "method": "GET", "url": "/me/todo/lists/delta"}]
        )

    fallback_url = "https://graph.microsoft.com/v1.0/me/todo/lists/l1/tasks/t1/checklistItems"
    fb_transport = SequenceTransport(
        {fallback_url: [FakeResponse(200, {"value": [{"id": "fb1"}]})]},
        post_responses=[
            FakeResponse(405, {"error": {"code": "NotAllowed", "message": "No batch"}})
        ],
    )
    fb_client = MicrosoftGraphTodoClient(
        FakeTokenProvider(),
        fb_transport,
        retry_policy=RetryPolicy(batch_pause_seconds=0.0),
    )
    out = fb_client.get_collections_batched(
        [("chk:0", "/me/todo/lists/l1/tasks/t1/checklistItems")]
    )
    assert out["chk:0"] == [{"id": "fb1"}]
