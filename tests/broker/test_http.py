from __future__ import annotations

import pytest
from broker_helpers import TEST_CREDENTIALS, ScriptedTransport, json_response

from jev_trading_lab.broker.alpaca_paper import AlpacaPaperAdapter
from jev_trading_lab.broker.http import (
    BrokerAuthError,
    BrokerHttpError,
    BrokerRedirectError,
    HttpRequest,
    HttpResponse,
    RetryingHttpClient,
    RetryPolicy,
    SecureHttpTransport,
)


class _FakeHttpsResponse:
    def __init__(
        self, status: int, headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status = status
        self._headers = headers
        self._body = body

    def getheaders(self) -> list[tuple[str, str]]:
        return self._headers

    def read(self, _n: int = -1) -> bytes:
        return self._body


class _FakeHttpsConnection:
    def __init__(self, response: _FakeHttpsResponse) -> None:
        self.response = response
        self.requests: list[tuple[str, str]] = []
        self.closed = False

    def request(
        self,
        method: str,
        target: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.requests.append((method, target))

    def getresponse(self) -> _FakeHttpsResponse:
        return self.response

    def close(self) -> None:
        self.closed = True


def test_secure_transport_refuses_redirect_without_following() -> None:
    fake = _FakeHttpsConnection(
        _FakeHttpsResponse(
            302,
            [("Location", "https://api.alpaca.markets/v2/account")],
            b"",
        )
    )
    transport = SecureHttpTransport(connection_factory=lambda *_a, **_k: fake)
    with pytest.raises(BrokerRedirectError, match="redirect"):
        transport(
            HttpRequest(
                "GET",
                "https://paper-api.alpaca.markets/v2/account",
                headers={"APCA-API-KEY-ID": "secret-should-not-follow"},
            )
        )
    assert fake.requests == [("GET", "/v2/account")]
    assert fake.closed


def test_adapter_refuses_302_from_injected_transport() -> None:
    transport = ScriptedTransport(
        [
            HttpResponse(
                302,
                {"location": "https://api.alpaca.markets/v2/account"},
                b"",
            )
        ]
    )
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    with pytest.raises(BrokerRedirectError):
        adapter.get_account()
    assert len(transport.calls) == 1


def test_429_honors_retry_after_then_succeeds() -> None:
    sleeps: list[float] = []
    transport = ScriptedTransport(
        [
            json_response(429, {"message": "rate"}, headers={"Retry-After": "1"}),
            json_response(
                200,
                {"cash": "1.00", "equity": "1.00", "buying_power": "1.00"},
            ),
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        retry_policy=RetryPolicy(
            max_attempts=3,
            initial_backoff_seconds=0.05,
            backoff_multiplier=2.0,
            max_backoff_seconds=2.0,
        ),
        sleep_fn=sleeps.append,
    )
    account = adapter.get_account()
    assert account.cash_micros == 1_000_000
    assert sleeps == [1.0]
    assert len(transport.calls) == 2


def test_5xx_retries_then_gives_up() -> None:
    sleeps: list[float] = []
    transport = ScriptedTransport(
        [
            json_response(503, {"message": "down"}),
            json_response(503, {"message": "down"}),
            json_response(503, {"message": "down"}),
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        retry_policy=RetryPolicy(max_attempts=3),
        sleep_fn=sleeps.append,
    )
    with pytest.raises(BrokerHttpError, match="retries"):
        adapter.get_account()
    assert len(transport.calls) == 3
    assert len(sleeps) == 2


def test_401_is_not_retried() -> None:
    transport = ScriptedTransport([json_response(401, {"message": "nope"})])
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        retry_policy=RetryPolicy(max_attempts=4),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerAuthError):
        adapter.get_account()
    assert len(transport.calls) == 1


def test_403_is_not_retried() -> None:
    from jev_trading_lab.broker.alpaca_paper import BrokerRejectError

    transport = ScriptedTransport([json_response(403, {"message": "forbidden"})])
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        retry_policy=RetryPolicy(max_attempts=4),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerRejectError):
        adapter.get_account()
    assert len(transport.calls) == 1


def test_retrying_client_does_not_retry_plain_4xx() -> None:
    transport = ScriptedTransport([json_response(422, {"message": "bad"})])
    client = RetryingHttpClient(
        transport, retry_policy=RetryPolicy(max_attempts=4), sleep_fn=lambda _s: None
    )
    response = client.request(
        HttpRequest("GET", "https://paper-api.alpaca.markets/v2/account")
    )
    assert response.status_code == 422
    assert len(transport.calls) == 1


def test_secure_transport_rejects_live_request_url() -> None:
    transport = SecureHttpTransport(
        connection_factory=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not connect")
        )
    )
    with pytest.raises(Exception, match="paper-only"):
        transport(HttpRequest("GET", "https://api.alpaca.markets/v2/account"))
