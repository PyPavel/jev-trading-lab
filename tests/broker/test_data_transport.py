"""GET-only Alpaca market-data transport factory."""

from __future__ import annotations

import math
import traceback

import pytest

from jev_trading_lab.broker.data_transport import make_data_transport
from jev_trading_lab.broker.http import (
    BrokerConfigError,
    BrokerHttpError,
    BrokerRedirectError,
    HttpRequest,
    HttpResponse,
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


def _refuse_connect(*_a: object, **_k: object) -> None:
    raise AssertionError("must not connect")


def test_make_data_transport_allows_get_on_data_host() -> None:
    fake = _FakeHttpsConnection(
        _FakeHttpsResponse(200, [("Content-Type", "application/json")], b"{}")
    )
    transport = make_data_transport(connection_factory=lambda *_a, **_k: fake)
    response = transport(
        HttpRequest("GET", "https://data.alpaca.markets/v2/stocks/AAPL/quotes/latest")
    )
    assert isinstance(response, HttpResponse)
    assert response.status_code == 200
    assert fake.requests == [("GET", "/v2/stocks/AAPL/quotes/latest")]


@pytest.mark.parametrize("method", ("POST", "DELETE", "PATCH", "PUT", "HEAD"))
def test_make_data_transport_refuses_non_get_before_io(method: str) -> None:
    transport = make_data_transport(connection_factory=_refuse_connect)
    with pytest.raises(BrokerConfigError, match="GET-only"):
        transport(
            HttpRequest(
                method,
                "https://data.alpaca.markets/v2/stocks/AAPL/quotes/latest",
            )
        )


@pytest.mark.parametrize(
    "url",
    (
        "https://paper-api.alpaca.markets/v2/account",
        "https://api.alpaca.markets/v2/account",
        "https://data.alpaca.markets.evil.test/v2/stocks/AAPL/quotes/latest",
        "https://example.com/v2/stocks/AAPL/quotes/latest",
        "http://data.alpaca.markets/v2/stocks/AAPL/quotes/latest",
    ),
)
def test_make_data_transport_refuses_other_and_trading_hosts(url: str) -> None:
    transport = make_data_transport(connection_factory=_refuse_connect)
    with pytest.raises(BrokerConfigError):
        transport(HttpRequest("GET", url))


def test_make_data_transport_refuses_redirect_without_following() -> None:
    fake = _FakeHttpsConnection(
        _FakeHttpsResponse(
            302,
            [("Location", "https://api.alpaca.markets/v2/account")],
            b"",
        )
    )
    transport = make_data_transport(connection_factory=lambda *_a, **_k: fake)
    with pytest.raises(BrokerRedirectError, match="redirect"):
        transport(
            HttpRequest(
                "GET",
                "https://data.alpaca.markets/v2/stocks/AAPL/quotes/latest",
                headers={"APCA-API-KEY-ID": "secret-should-not-follow"},
            )
        )
    assert fake.requests == [("GET", "/v2/stocks/AAPL/quotes/latest")]


def test_make_data_transport_rejects_unsafe_paths() -> None:
    transport = make_data_transport(connection_factory=_refuse_connect)
    with pytest.raises(BrokerConfigError, match="path"):
        transport(
            HttpRequest(
                "GET",
                "https://data.alpaca.markets/v2/stocks/../account",
            )
        )


def test_make_data_transport_header_error_does_not_leak_secret() -> None:
    secret = "super-secret-header-value-do-not-leak"

    class BoomConnection:
        def request(self, *_a: object, **_k: object) -> None:
            raise ValueError(f"Invalid header value {secret}")

        def close(self) -> None:
            return None

    transport = make_data_transport(
        connection_factory=lambda *_a, **_k: BoomConnection()
    )
    with pytest.raises(BrokerHttpError, match="HTTPS request failed") as error:
        transport(
            HttpRequest(
                "GET",
                "https://data.alpaca.markets/v2/stocks/AAPL/quotes/latest",
                headers={"APCA-API-SECRET-KEY": secret},
            )
        )
    rendered = "".join(
        traceback.format_exception(
            type(error.value), error.value, error.value.__traceback__
        )
    )
    assert secret not in str(error.value)
    assert secret not in rendered
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


def test_make_data_transport_hides_inner_transport() -> None:
    fake = _FakeHttpsConnection(
        _FakeHttpsResponse(200, [("Content-Type", "application/json")], b"{}")
    )
    transport = make_data_transport(connection_factory=lambda *_a, **_k: fake)
    with pytest.raises(AttributeError):
        transport._inner  # type: ignore[attr-defined]
    assert not hasattr(transport, "_inner")
    assert not hasattr(transport, "__dict__")
    with pytest.raises(TypeError):
        vars(transport)

    reachable: list[object] = [transport]
    for name in dir(transport):
        try:
            value = getattr(transport, name)
        except Exception:
            continue
        reachable.append(value)
        nested_dict = getattr(value, "__dict__", None)
        if isinstance(nested_dict, dict):
            reachable.extend(nested_dict.values())
        if name == "__dict__":
            raise AssertionError("transport exposed __dict__")
        assert name != "_inner"

    from jev_trading_lab.broker.http import SecureHttpTransport

    post = HttpRequest("POST", "https://paper-api.alpaca.markets/v2/orders")
    data_post = HttpRequest(
        "POST", "https://data.alpaca.markets/v2/stocks/AAPL/quotes/latest"
    )
    for value in reachable:
        assert not isinstance(value, SecureHttpTransport)
        if value is transport or value == transport.__call__:
            for request in (post, data_post):
                with pytest.raises(BrokerConfigError, match="GET-only"):
                    value(request)
            continue
        if not callable(value):
            continue
        for request in (post, data_post):
            try:
                value(request)
            except Exception:
                continue
    assert fake.requests == []


@pytest.mark.parametrize(
    "timeout_seconds",
    (math.nan, math.inf, -math.inf, 0, 0.0, -1, -0.5, True, False),
)
def test_make_data_transport_rejects_invalid_timeout(timeout_seconds: object) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        make_data_transport(
            timeout_seconds=timeout_seconds,  # type: ignore[arg-type]
            connection_factory=_refuse_connect,
        )
