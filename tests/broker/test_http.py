from __future__ import annotations

import time
import traceback
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from broker_helpers import TEST_CREDENTIALS, ScriptedTransport, json_response

from jev_trading_lab.broker.alpaca_paper import AlpacaPaperAdapter
from jev_trading_lab.broker.http import (
    BrokerAuthError,
    BrokerConfigError,
    BrokerHttpError,
    BrokerRedirectError,
    HttpRequest,
    HttpResponse,
    RetryingHttpClient,
    RetryPolicy,
    SecureHttpTransport,
    parse_retry_after_seconds,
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


def test_default_adapter_sleeper_is_time_sleep() -> None:
    adapter = AlpacaPaperAdapter(
        transport=ScriptedTransport([]),
        credentials=TEST_CREDENTIALS,
    )
    assert adapter._client._sleep is time.sleep


@pytest.mark.parametrize(
    "path",
    (
        "/v2/orders/../positions",
        "/v2/orders/../orders",
        "/v2/orders/%2e%2e/positions",
        "/v2/orders//positions",
        "/v2/orders/123%3Fstatus=all",
        "/v2/account%23frag",
    ),
)
def test_secure_transport_rejects_unsafe_paths(path: str) -> None:
    transport = SecureHttpTransport(
        connection_factory=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not connect")
        )
    )
    with pytest.raises(BrokerConfigError, match="path"):
        transport(HttpRequest("GET", f"https://paper-api.alpaca.markets{path}"))


def test_header_valueerror_does_not_leak_secret() -> None:
    secret = "super-secret-header-value-do-not-leak"

    class BoomConnection:
        def request(self, *_a: object, **_k: object) -> None:
            raise ValueError(f"Invalid header value {secret}")

        def close(self) -> None:
            return None

    transport = SecureHttpTransport(
        connection_factory=lambda *_a, **_k: BoomConnection()
    )
    with pytest.raises(BrokerHttpError, match="HTTPS request failed") as error:
        transport(
            HttpRequest(
                "GET",
                "https://paper-api.alpaca.markets/v2/account",
                headers={"APCA-API-SECRET-KEY": secret},
            )
        )
    rendered = "".join(
        traceback.format_exception(
            type(error.value), error.value, error.value.__traceback__
        )
    )
    assert secret not in str(error.value)
    assert secret not in repr(error.value)
    assert secret not in rendered
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


def test_retry_after_naive_http_date_is_treated_as_utc() -> None:
    when = datetime.now(UTC) + timedelta(seconds=30)
    naive = when.replace(tzinfo=None)
    header = format_datetime(naive, usegmt=False)
    delay = parse_retry_after_seconds({"Retry-After": header})
    assert delay is not None
    assert 0 <= delay <= 31


def test_secure_transport_rejects_live_request_url() -> None:
    transport = SecureHttpTransport(
        connection_factory=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not connect")
        )
    )
    with pytest.raises(Exception, match="paper-only"):
        transport(HttpRequest("GET", "https://api.alpaca.markets/v2/account"))
