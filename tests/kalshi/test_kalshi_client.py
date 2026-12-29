"""Demo-only Kalshi client: signing, retries, auth, and URL pinning."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.kalshi.client import (
    DEMO_READ_BASE_URL,
    HttpRequest,
    HttpResponse,
    KalshiAuthError,
    KalshiDemoClient,
    KalshiHttpError,
    KalshiTimeoutError,
    load_credentials,
    validate_demo_base_url,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kalshi"


class ScriptedTransport:
    def __init__(self, responses: list[HttpResponse | BaseException]) -> None:
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected extra Kalshi request")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _json_response(
    status: int,
    payload: object,
    *,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    body = json.dumps(payload).encode("utf-8")
    return HttpResponse(
        status_code=status,
        headers=dict(headers or {"content-type": "application/json"}),
        body=body,
        retrieved_at=datetime(2026, 1, 5, 12, 0, 1, tzinfo=UTC),
    )


def _client(
    demo_key_files: tuple[Path, Path],
    transport: ScriptedTransport,
    *,
    sleeps: list[float] | None = None,
    base_url: str = DEMO_READ_BASE_URL,
) -> KalshiDemoClient:
    recorded = sleeps if sleeps is not None else []
    return KalshiDemoClient(
        load_credentials(),
        base_url=base_url,
        transport=transport,
        sleep_fn=recorded.append,
        now_fn=lambda: datetime(2026, 1, 5, 12, 0, 1, tzinfo=UTC),
        max_retries=3,
        initial_backoff_seconds=1.0,
        max_backoff_seconds=8.0,
    )


def test_default_base_url_is_demo_read_host() -> None:
    assert DEMO_READ_BASE_URL == (
        "https://external-api-read.demo.kalshi.co/trade-api/v2"
    )
    validate_demo_base_url(DEMO_READ_BASE_URL)
    with pytest.raises(ValueError, match="demo"):
        validate_demo_base_url("https://demo-api.kalshi.co/trade-api/v2")


@pytest.mark.parametrize(
    "url",
    [
        "https://external-api-read.kalshi.com/trade-api/v2",
        "https://external-api.kalshi.com/trade-api/v2",
        "https://api.elections.kalshi.com/trade-api/v2",
        "https://external-api.demo.kalshi.co/trade-api/v2",
        "https://demo-api.kalshi.co/trade-api/v2",
        "http://external-api-read.demo.kalshi.co/trade-api/v2",
        "https://example.test/trade-api/v2",
    ],
)
def test_non_demo_or_trading_base_url_is_rejected(url: str) -> None:
    with pytest.raises(ValueError, match="demo"):
        validate_demo_base_url(url)


def test_client_refuses_prod_base_url(demo_key_files: tuple[Path, Path]) -> None:
    transport = ScriptedTransport([])
    with pytest.raises(ValueError, match="demo"):
        KalshiDemoClient(
            load_credentials(),
            base_url="https://api.elections.kalshi.com/trade-api/v2",
            transport=transport,
        )


def test_get_markets_signs_and_returns_payload(
    demo_key_files: tuple[Path, Path],
) -> None:
    payload = json.loads((FIXTURES / "markets_normal.json").read_text(encoding="utf-8"))
    transport = ScriptedTransport([_json_response(200, payload)])
    client = _client(demo_key_files, transport)
    result = client.get_markets(series_ticker="KXTEST")
    assert result["markets"][0]["ticker"] == "KXTEST-26JAN10-T50"
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request.method == "GET"
    assert request.url.startswith(DEMO_READ_BASE_URL + "/markets")
    assert "series_ticker=KXTEST" in request.url
    assert "mve_filter=exclude" in request.url
    assert "KALSHI-ACCESS-KEY" in request.headers
    assert "KALSHI-ACCESS-TIMESTAMP" in request.headers
    assert "KALSHI-ACCESS-SIGNATURE" in request.headers
    assert request.headers["KALSHI-ACCESS-KEY"] == "kalshi-demo-test-key-id"


def test_get_markets_requires_series_or_event_scope(
    demo_key_files: tuple[Path, Path],
) -> None:
    transport = ScriptedTransport([])
    client = _client(demo_key_files, transport)
    with pytest.raises(ValueError, match="series_ticker|event_ticker"):
        client.get_markets()
    assert transport.requests == []


def test_get_markets_rejects_limit_above_documented_max(
    demo_key_files: tuple[Path, Path],
) -> None:
    transport = ScriptedTransport([])
    client = _client(demo_key_files, transport)
    with pytest.raises(ValueError, match="limit"):
        client.get_markets(series_ticker="KXTEST", limit=1001)
    assert transport.requests == []


def test_client_allows_local_mock_base_url_with_injected_transport(
    demo_key_files: tuple[Path, Path],
) -> None:
    payload = json.loads((FIXTURES / "markets_empty.json").read_text(encoding="utf-8"))
    transport = ScriptedTransport([_json_response(200, payload)])
    client = _client(
        demo_key_files,
        transport,
        base_url="http://127.0.0.1:9/trade-api/v2",
    )
    assert client.get_markets(event_ticker="KXTEST-26JAN10")["markets"] == []
    assert transport.requests[0].url.startswith("http://127.0.0.1:9/trade-api/v2/")


def test_https_transport_raises_on_redirect() -> None:
    import urllib.error
    import urllib.request

    from jev_trading_lab.kalshi.client import (
        HttpRequest,
        UrllibHttpsTransport,
        refuse_redirects,
    )

    handler = refuse_redirects()
    request = urllib.request.Request(DEMO_READ_BASE_URL + "/markets")
    with pytest.raises(urllib.error.HTTPError) as redirected:
        handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {"Location": "https://evil.example/steal"},
            "https://evil.example/steal",
        )
    assert redirected.value.code == 302

    class _RedirectOpener:
        def open(self, request: object, timeout: float | None = None) -> object:
            raise urllib.error.HTTPError(
                DEMO_READ_BASE_URL + "/markets",
                302,
                "Found",
                {"Location": "https://evil.example/steal"},
                None,
            )

    transport = UrllibHttpsTransport(opener=_RedirectOpener())
    signed = HttpRequest(
        method="GET",
        url=DEMO_READ_BASE_URL + "/markets",
        headers={"KALSHI-ACCESS-KEY": "secret-should-not-leak"},
    )
    with pytest.raises(KalshiHttpError, match="redirect|3xx"):
        transport(signed)


def test_429_honours_retry_after_then_succeeds(
    demo_key_files: tuple[Path, Path],
) -> None:
    payload = json.loads((FIXTURES / "markets_empty.json").read_text(encoding="utf-8"))
    transport = ScriptedTransport(
        [
            _json_response(429, {"error": "rate"}, headers={"Retry-After": "3"}),
            _json_response(200, payload),
        ]
    )
    sleeps: list[float] = []
    client = _client(demo_key_files, transport, sleeps=sleeps)
    assert client.get_markets(series_ticker="KXTEST")["markets"] == []
    assert sleeps == [3.0]
    assert len(transport.requests) == 2


def test_5xx_retries_with_bounded_exponential_backoff(
    demo_key_files: tuple[Path, Path],
) -> None:
    payload = json.loads((FIXTURES / "markets_empty.json").read_text(encoding="utf-8"))
    transport = ScriptedTransport(
        [
            _json_response(503, {"error": "unavailable"}),
            _json_response(502, {"error": "bad gateway"}),
            _json_response(200, payload),
        ]
    )
    sleeps: list[float] = []
    client = _client(demo_key_files, transport, sleeps=sleeps)
    client.get_markets(series_ticker="KXTEST")
    assert sleeps == [1.0, 2.0]


def test_timeout_is_retried(demo_key_files: tuple[Path, Path]) -> None:
    payload = json.loads((FIXTURES / "markets_empty.json").read_text(encoding="utf-8"))
    transport = ScriptedTransport(
        [KalshiTimeoutError("timed out"), _json_response(200, payload)]
    )
    sleeps: list[float] = []
    client = _client(demo_key_files, transport, sleeps=sleeps)
    client.get_markets(series_ticker="KXTEST")
    assert sleeps == [1.0]


def test_auth_error_is_not_retried(demo_key_files: tuple[Path, Path]) -> None:
    transport = ScriptedTransport(
        [
            _json_response(401, {"error": "unauthorized"}),
            _json_response(200, {"markets": [], "cursor": ""}),
        ]
    )
    sleeps: list[float] = []
    client = _client(demo_key_files, transport, sleeps=sleeps)
    with pytest.raises(KalshiAuthError):
        client.get_markets(series_ticker="KXTEST")
    assert sleeps == []
    assert len(transport.requests) == 1


def test_403_auth_error_is_not_retried(demo_key_files: tuple[Path, Path]) -> None:
    transport = ScriptedTransport([_json_response(403, {"error": "forbidden"})])
    client = _client(demo_key_files, transport)
    with pytest.raises(KalshiAuthError):
        client.get_markets(series_ticker="KXTEST")
    assert len(transport.requests) == 1


def test_exhausted_429_raises_http_error(demo_key_files: tuple[Path, Path]) -> None:
    transport = ScriptedTransport(
        [_json_response(429, {"error": "rate"}, headers={"Retry-After": "1"})] * 4
    )
    client = _client(demo_key_files, transport)
    with pytest.raises(KalshiHttpError) as caught:
        client.get_markets(series_ticker="KXTEST")
    assert caught.value.reason == "rate_limited"
    assert len(transport.requests) == 4


def test_client_has_no_order_methods() -> None:
    names = {name.casefold() for name in dir(KalshiDemoClient)}
    forbidden = {
        "place_order",
        "create_order",
        "cancel_order",
        "amend_order",
        "submit_order",
        "post_order",
    }
    assert names.isdisjoint(forbidden)
