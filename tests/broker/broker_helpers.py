"""Shared offline helpers for broker tests."""

from __future__ import annotations

import json

from jev_trading_lab.broker.alpaca_paper import AlpacaCredentials
from jev_trading_lab.broker.http import HttpRequest, HttpResponse

TEST_CREDENTIALS = AlpacaCredentials(
    key_id="test-key-id-value",
    secret_key="test-secret-key-value",
)


class ScriptedTransport:
    """Deterministic in-memory transport. Never opens a socket."""

    def __init__(self, responses: list[HttpResponse | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request)
        if not self._responses:
            raise AssertionError("scripted transport has no remaining responses")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def json_response(
    status: int,
    payload: object,
    *,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    merged = {"content-type": "application/json"}
    if headers:
        merged.update(headers)
    return HttpResponse(status_code=status, headers=merged, body=body)
