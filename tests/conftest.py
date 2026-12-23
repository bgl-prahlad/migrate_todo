"""Shared test fakes and synthetic fixture helpers (zero live network or credentials)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from migrate_todo.auth.microsoft import AccountSummary

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "synthetic_graph.json"


def load_synthetic_graph() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


@dataclass
class FakeResponse:
    status_code: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    raw_text: str = ""

    def json(self) -> Any:
        if self.payload is None:
            raise ValueError("No JSON payload")
        return self.payload

    @property
    def text(self) -> str:
        if self.raw_text:
            return self.raw_text
        if self.payload is None:
            return ""
        return json.dumps(self.payload)


class FakeTokenProvider:
    def __init__(self, tokens: list[str] | None = None) -> None:
        self._tokens = list(tokens or ["synthetic-token-1"])
        self.calls: list[bool] = []

    def get_access_token(self, force_refresh: bool = False) -> str:
        self.calls.append(force_refresh)
        if force_refresh and len(self._tokens) > 1:
            return self._tokens.pop(1)
        return self._tokens[0]

    def get_account_summary(self) -> AccountSummary:
        return AccountSummary(
            username_masked="s***@example.test",
            home_account_id_hash="0123456789abcdef",
            scopes=("Tasks.Read",),
            authority="https://login.microsoftonline.com/consumers",
        )


class SequenceTransport:
    """Fake HTTP transport returning scripted responses and recording requests."""

    def __init__(
        self,
        responses: dict[str, list[FakeResponse]] | list[FakeResponse],
        *,
        post_responses: list[FakeResponse] | None = None,
    ) -> None:
        self._by_url = responses if isinstance(responses, dict) else None
        self._queue = list(responses) if isinstance(responses, list) else []
        self._post_queue = list(post_responses) if post_responses is not None else None
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.post_calls: list[tuple[str, Any]] = []

    def get(
        self,
        url: str,
        *,
        headers: Any = None,
        timeout: float | None = None,
    ) -> FakeResponse:
        self.requests.append((url, dict(headers or {})))
        if self._by_url is not None:
            bucket = self._by_url.get(url)
            if not bucket:
                return FakeResponse(
                    404,
                    {"error": {"code": "NotFound", "message": f"No fake for {url}"}},
                )
            return bucket.pop(0) if len(bucket) > 1 else bucket[0]
        if not self._queue:
            raise AssertionError(f"Unexpected extra HTTP request to {url}")
        return self._queue.pop(0)

    def post(
        self,
        url: str,
        *,
        headers: Any = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> FakeResponse:
        self.post_calls.append((url, json))
        if self._post_queue is not None:
            if not self._post_queue:
                raise AssertionError(f"Unexpected extra POST request to {url}")
            return self._post_queue.pop(0)
        # Default simulation for Graph /$batch using the URL map.
        if url.endswith("/$batch") and self._by_url is not None and isinstance(json, dict):
            base = url[: -len("/$batch")]
            sub_responses: list[dict[str, Any]] = []
            for req in json.get("requests", []):
                full_url = f"{base}{req['url']}"
                resp = self.get(full_url, headers=headers, timeout=timeout)
                sub_responses.append(
                    {
                        "id": req["id"],
                        "status": resp.status_code,
                        "headers": dict(resp.headers),
                        "body": resp.payload,
                    }
                )
            return FakeResponse(200, {"responses": sub_responses})
        raise AssertionError(f"Unexpected POST request to {url}")
