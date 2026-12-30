"""Offline Alpaca IEX quote provider tests. No sockets, no live hosts."""

from __future__ import annotations

import ast
import json
import socket
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from jev_trading_lab.broker.alpaca_paper import (
    KEY_ID_ENV,
    KEY_ID_FILE_ENV,
    SECRET_ENV,
    SECRET_FILE_ENV,
    AlpacaCredentials,
)
from jev_trading_lab.broker.http import (
    BrokerConfigError,
    BrokerHttpError,
    BrokerProtocolError,
    HttpRequest,
    HttpResponse,
    RetryPolicy,
    SecureHttpTransport,
)
from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.exporter import MetricsExporter
from jev_trading_lab.risk.contracts import MAX_FUTURE_SKEW_US
from jev_trading_lab.risk.layer import DeterministicRiskLayer
from jev_trading_lab.stocks.slice import Quote, QuoteRejected

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures/stocks"
SRC = ROOT / "src/jev_trading_lab"
CLOCK = datetime(2026, 12, 8, 16, 52, 40, tzinfo=UTC)
TRADE_TS = datetime(2026, 12, 8, 16, 52, 39, 111055, tzinfo=UTC)
TEST_CREDENTIALS = AlpacaCredentials(
    key_id="test-key-id-value",
    secret_key="test-secret-key-value",
)
QUOTE_URL = "https://data.alpaca.markets/v2/stocks/AAPL/quotes/latest?feed=iex"
TRADE_URL = "https://data.alpaca.markets/v2/stocks/AAPL/trades/latest?feed=iex"


class ScriptedTransport:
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


def _json_response(status: int, payload: object) -> HttpResponse:
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    return HttpResponse(
        status_code=status,
        headers={"content-type": "application/json"},
        body=body,
    )


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _load_decimal(name: str) -> object:
    return json.loads(
        (FIXTURES / name).read_text(encoding="utf-8"),
        parse_float=Decimal,
    )


def _ok_pair() -> list[HttpResponse]:
    return [
        _json_response(200, _load("alpaca-aapl-quote-normal.json")),
        _json_response(200, _load("alpaca-aapl-trade-normal.json")),
    ]


def _provider(transport: ScriptedTransport, **kwargs: object):
    from jev_trading_lab.stocks.alpaca_quotes import AlpacaQuoteProvider

    return AlpacaQuoteProvider(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        retry_policy=RetryPolicy(max_attempts=3),
        sleep_fn=lambda _s: None,
        **kwargs,
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("alpaca quote tests attempted network access")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)


def test_recorded_normal_quote_uses_last_trade_price_and_utc_timestamp() -> None:
    transport = ScriptedTransport(_ok_pair())
    quote = _provider(transport).get_quote("AAPL")

    assert isinstance(quote, Quote)
    assert quote.price == 173_060_000
    assert quote.ts_utc == TRADE_TS
    assert quote.ts_utc.tzinfo is not None
    assert quote.ts_utc.utcoffset() == timedelta(0)
    assert quote.source == "alpaca_iex"
    assert quote.symbol == "AAPL"
    assert [call.method for call in transport.calls] == ["GET", "GET"]
    assert transport.calls[0].url == QUOTE_URL
    assert transport.calls[1].url == TRADE_URL
    assert "APCA-API-KEY-ID" in transport.calls[0].headers
    assert "APCA-API-SECRET-KEY" in transport.calls[0].headers


def test_missing_timestamp_is_rejected_with_dictionary_reason() -> None:
    transport = ScriptedTransport(
        [
            _json_response(200, _load("alpaca-aapl-quote-normal.json")),
            _json_response(200, _load("alpaca-aapl-trade-missing-ts.json")),
        ]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "missing_timestamp" in caught.value.reasons


def test_naive_timestamp_is_rejected_with_dictionary_reason() -> None:
    transport = ScriptedTransport(
        [
            _json_response(200, _load("alpaca-aapl-quote-naive-ts.json")),
            _json_response(200, _load("alpaca-aapl-trade-naive-ts.json")),
        ]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "naive_timestamp" in caught.value.reasons


@pytest.mark.parametrize(
    "stamp",
    (
        "0001-01-01T00:00:00Z",
        "0001-01-01T00:00:00+05:00",
        "0001-01-01T00:00:00-05:00",
        "0002-01-01T02:00:00+05:00",
    ),
)
def test_sentinel_timestamp_any_offset_is_rejected(stamp: str) -> None:
    quote = _load_decimal("alpaca-aapl-quote-normal.json")
    trade = _load_decimal("alpaca-aapl-trade-normal.json")
    assert isinstance(quote, dict) and isinstance(trade, dict)
    quote["quote"]["t"] = stamp
    trade["trade"]["t"] = stamp
    from jev_trading_lab.stocks.alpaca_quotes import parse_latest_quote_and_trade

    with pytest.raises(QuoteRejected) as caught:
        parse_latest_quote_and_trade("AAPL", quote, trade, clock=_clock)
    assert "sentinel_timestamp" in caught.value.reasons
    assert "invalid_timestamp" not in caught.value.reasons

    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    quote_payload["quote"]["t"] = stamp
    trade_payload["trade"]["t"] = stamp
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(QuoteRejected) as fetched:
        _provider(transport).get_quote("AAPL", clock=_clock)
    assert "sentinel_timestamp" in fetched.value.reasons
    assert "invalid_timestamp" not in fetched.value.reasons


def test_unparsable_timestamp_is_rejected_with_dictionary_reason() -> None:
    quote = _load("alpaca-aapl-quote-normal.json")
    trade = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote, dict) and isinstance(trade, dict)
    quote["quote"]["t"] = "not-a-timestamp"
    trade["trade"]["t"] = "not-a-timestamp"
    transport = ScriptedTransport(
        [_json_response(200, quote), _json_response(200, trade)]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "invalid_timestamp" in caught.value.reasons


def test_crossed_quote_is_rejected() -> None:
    transport = ScriptedTransport(
        [
            _json_response(200, _load("alpaca-aapl-quote-crossed.json")),
            _json_response(200, _load("alpaca-aapl-trade-normal.json")),
        ]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "crossed_quote" in caught.value.reasons


def test_zero_quote_is_rejected() -> None:
    transport = ScriptedTransport(
        [
            _json_response(200, _load("alpaca-aapl-quote-normal.json")),
            _json_response(200, _load("alpaca-aapl-trade-zero.json")),
        ]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "zero_quote" in caught.value.reasons


def test_sub_micro_price_uses_round_half_even() -> None:
    quote = _load("alpaca-aapl-quote-normal.json")
    trade = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(trade, dict)
    trade["trade"]["p"] = "173.0600005"
    transport = ScriptedTransport(
        [_json_response(200, quote), _json_response(200, trade)]
    )
    parsed = _provider(transport).get_quote("AAPL")
    # 173.0600005 * 1e6 = 173060000.5; 173060000 is even.
    assert parsed.price == 173_060_000


def test_429_then_success_retries_get() -> None:
    sleeps: list[float] = []
    transport = ScriptedTransport(
        [
            _json_response(429, {"message": "rate"}),
            *_ok_pair(),
        ]
    )
    from jev_trading_lab.stocks.alpaca_quotes import AlpacaQuoteProvider

    provider = AlpacaQuoteProvider(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        retry_policy=RetryPolicy(max_attempts=3),
        sleep_fn=sleeps.append,
    )
    quote = provider.get_quote("AAPL")
    assert quote.price == 173_060_000
    assert len(transport.calls) == 3
    assert sleeps


def test_5xx_retries_then_gives_up() -> None:
    transport = ScriptedTransport(
        [
            _json_response(503, {"message": "down"}),
            _json_response(503, {"message": "down"}),
            _json_response(503, {"message": "down"}),
        ]
    )
    with pytest.raises(BrokerHttpError, match="retries"):
        _provider(transport).get_quote("AAPL")
    assert len(transport.calls) == 3
    assert all(call.method == "GET" for call in transport.calls)


@pytest.mark.parametrize(
    "url",
    (
        "https://api.alpaca.markets",
        "https://paper-api.alpaca.markets",
        "https://data.alpaca.markets.evil.test",
        "http://data.alpaca.markets",
    ),
)
def test_live_or_other_host_is_refused(url: str) -> None:
    from jev_trading_lab.stocks.alpaca_quotes import AlpacaQuoteProvider

    transport = ScriptedTransport([])
    with pytest.raises(BrokerConfigError, match="paper-only|invalid|data"):
        AlpacaQuoteProvider(
            base_url=url,
            transport=transport,
            credentials=TEST_CREDENTIALS,
        )
    assert transport.calls == []


def test_secure_transport_refuses_live_and_unlisted_hosts() -> None:
    transport = SecureHttpTransport(
        allowed_hosts=frozenset({"data.alpaca.markets"}),
        connection_factory=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not connect")
        ),
    )
    with pytest.raises(BrokerConfigError):
        transport(HttpRequest("GET", "https://api.alpaca.markets/v2/account"))
    with pytest.raises(BrokerConfigError):
        transport(HttpRequest("GET", "https://paper-api.alpaca.markets/v2/account"))
    with pytest.raises(BrokerConfigError, match="live"):
        SecureHttpTransport(allowed_hosts=frozenset({"api.alpaca.markets"}))


def test_default_secure_transport_still_refuses_data_host() -> None:
    transport = SecureHttpTransport(
        connection_factory=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not connect")
        )
    )
    with pytest.raises(BrokerConfigError, match="paper-only"):
        transport(HttpRequest("GET", QUOTE_URL))


def test_provider_never_posts() -> None:
    transport = ScriptedTransport(_ok_pair())
    _provider(transport).get_quote("AAPL")
    assert transport.calls
    assert all(call.method == "GET" for call in transport.calls)
    source = (SRC / "stocks/alpaca_quotes.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "POST":
            raise AssertionError("alpaca_quotes.py contains HTTP POST")
    lowered = source.casefold()
    for marker in ("/v2/orders", "/v2/account", "/v2/positions"):
        assert marker not in lowered


@pytest.mark.parametrize(
    "symbol",
    ("../AAPL", "AAPL/../../v2/account", "AAPL%2e%2e", "..", "AAPL/../MSFT"),
)
def test_path_traversal_symbol_is_rejected(symbol: str) -> None:
    transport = ScriptedTransport([])
    with pytest.raises((BrokerConfigError, ValueError, QuoteRejected)):
        _provider(transport).get_quote(symbol)
    assert transport.calls == []


def test_credentials_come_from_files_only(tmp_path: Path) -> None:
    from jev_trading_lab.stocks.alpaca_quotes import load_quote_credentials

    key_file = tmp_path / "key"
    secret_file = tmp_path / "secret"
    key_file.write_text("file-key-id\n", encoding="utf-8")
    secret_file.write_text("file-secret\n", encoding="utf-8")
    key_file.chmod(0o600)
    secret_file.chmod(0o600)
    creds = load_quote_credentials(
        {
            KEY_ID_FILE_ENV: str(key_file),
            SECRET_FILE_ENV: str(secret_file),
            KEY_ID_ENV: "env-key-should-not-win",
            SECRET_ENV: "env-secret-should-not-win",
        }
    )
    assert creds.key_id == "file-key-id"
    assert creds.secret_key == "file-secret"

    with pytest.raises(BrokerConfigError, match="FILE"):
        load_quote_credentials(
            {
                KEY_ID_ENV: "env-only-key",
                SECRET_ENV: "env-only-secret",
            }
        )


def test_paper_loop_defaults_to_alpaca_and_yahoo_requires_explicit_config() -> None:
    from jev_trading_lab.stocks.alpaca_quotes import resolve_quote_provider

    assert resolve_quote_provider({}) == "alpaca"
    assert resolve_quote_provider({"JEV_QUOTE_PROVIDER": "alpaca"}) == "alpaca"
    assert resolve_quote_provider({"JEV_QUOTE_PROVIDER": "yahoo"}) == "yahoo"
    with pytest.raises(ValueError, match="JEV_QUOTE_PROVIDER"):
        resolve_quote_provider({"JEV_QUOTE_PROVIDER": "polygon"})


def test_alpaca_failure_does_not_silently_fall_back_to_yahoo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jev_trading_lab.stocks import alpaca_quotes

    called = {"yahoo": False}

    def boom(*_a: object, **_k: object) -> Quote:
        raise BrokerHttpError("alpaca down")

    def yahoo(_symbol: str, **_k: object) -> Quote:
        called["yahoo"] = True
        return Quote(price=1, ts_utc=CLOCK, source="yahoo_chart_v8.regularMarket")

    monkeypatch.setattr(alpaca_quotes, "_fetch_alpaca_quote", boom)
    monkeypatch.setattr(alpaca_quotes, "_fetch_yahoo_quote", yahoo)
    with pytest.raises(BrokerHttpError, match="alpaca down"):
        alpaca_quotes.fetch_paper_quote("AAPL", environ={})
    assert called["yahoo"] is False


def _buy_signal():
    from jev_trading_lab.risk.contracts import Signal, SignalSide

    return Signal(
        symbol="AAPL",
        side=SignalSide.BUY,
        asof_ts_us=datetime_to_utc_us(CLOCK),
        strategy_id="paper",
        signal_id="buy-1",
        target_notional_micros=5_000_000_000,
    )


def _state():
    from jev_trading_lab.risk.contracts import PortfolioRiskState

    equity = 100_000_000_000
    return PortfolioRiskState(
        equity_micros=equity,
        peak_equity_micros=equity,
        day_start_equity_micros=equity,
    )


def test_stale_quote_is_fail_closed_for_buy_with_stale_quote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_MAX_QUOTE_AGE_S", raising=False)
    stale_ts = CLOCK - timedelta(seconds=61)
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    stamp = stale_ts.isoformat().replace("+00:00", "Z")
    quote_payload["quote"]["t"] = stamp
    trade_payload["trade"]["t"] = stamp
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    from jev_trading_lab.stocks.alpaca_quotes import quote_to_snapshot

    quote = _provider(transport).get_quote("AAPL")
    snapshot = quote_to_snapshot("AAPL", quote)
    exporter = MetricsExporter()
    age_s = (CLOCK - quote.ts_utc).total_seconds()
    exporter.observe_quote_age("stocks", age_s)
    verdict = DeterministicRiskLayer().evaluate(
        _buy_signal(),
        _state(),
        snapshot,
        now_ts_us=datetime_to_utc_us(CLOCK),
    )
    from jev_trading_lab.risk.contracts import RiskRejectionReason, RiskStatus

    assert verdict.status is RiskStatus.REJECTED
    assert verdict.reasons == (RiskRejectionReason.STALE_QUOTE,)
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        == 1.0
    )


def test_future_quote_beyond_two_seconds_is_fail_closed_for_buy() -> None:
    future_ts = CLOCK + timedelta(microseconds=MAX_FUTURE_SKEW_US + 1)
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    stamp = future_ts.isoformat().replace("+00:00", "Z")
    quote_payload["quote"]["t"] = stamp
    trade_payload["trade"]["t"] = stamp
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    from jev_trading_lab.risk.contracts import RiskRejectionReason, RiskStatus
    from jev_trading_lab.stocks.alpaca_quotes import quote_to_snapshot

    quote = _provider(transport).get_quote("AAPL")
    snapshot = quote_to_snapshot("AAPL", quote)
    verdict = DeterministicRiskLayer().evaluate(
        _buy_signal(),
        _state(),
        snapshot,
        now_ts_us=datetime_to_utc_us(CLOCK),
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.reasons == (RiskRejectionReason.FUTURE_QUOTE,)


def test_missing_quote_is_fail_closed_for_buy() -> None:
    from jev_trading_lab.risk.contracts import RiskRejectionReason, RiskStatus

    verdict = DeterministicRiskLayer().evaluate(
        _buy_signal(),
        _state(),
        None,
        now_ts_us=datetime_to_utc_us(CLOCK),
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.reasons == (RiskRejectionReason.MISSING_QUOTE,)


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _long_state():
    from jev_trading_lab.risk.contracts import PortfolioRiskState

    equity = 100_000_000_000
    held_qty = 80_000_000
    held_notional = 8_000_000_000
    return PortfolioRiskState(
        equity_micros=equity,
        peak_equity_micros=equity,
        day_start_equity_micros=equity,
        positions_notional_micros={"AAPL": held_notional},
        positions_quantity_micros={"AAPL": held_qty},
    )


def _sell_signal():
    from jev_trading_lab.risk.contracts import Signal, SignalSide

    return Signal(
        symbol="AAPL",
        side=SignalSide.SELL,
        asof_ts_us=datetime_to_utc_us(CLOCK),
        strategy_id="paper",
        signal_id="sell-1",
        target_notional_micros=1_000_000_000,
    )


def test_stale_book_with_fresh_trade_rejects_buy_and_allows_reducing_sell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JEV_MAX_QUOTE_AGE_S", raising=False)
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    stale_book = CLOCK - timedelta(seconds=61)
    quote_payload["quote"]["t"] = _stamp(stale_book)
    trade_payload["trade"]["t"] = _stamp(CLOCK)
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    from jev_trading_lab.risk.contracts import RiskRejectionReason, RiskStatus
    from jev_trading_lab.stocks.alpaca_quotes import quote_to_snapshot

    quote = _provider(transport).get_quote("AAPL")
    assert quote.ts_utc == stale_book
    snapshot = quote_to_snapshot("AAPL", quote)
    buy = DeterministicRiskLayer().evaluate(
        _buy_signal(),
        _state(),
        snapshot,
        now_ts_us=datetime_to_utc_us(CLOCK),
    )
    assert buy.status is RiskStatus.REJECTED
    assert buy.reasons == (RiskRejectionReason.STALE_QUOTE,)
    sell = DeterministicRiskLayer().evaluate(
        _sell_signal(),
        _long_state(),
        snapshot,
        now_ts_us=datetime_to_utc_us(CLOCK),
    )
    assert sell.status is RiskStatus.APPROVED


def test_sentinel_timestamp_is_rejected_with_dictionary_reason() -> None:
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    quote_payload["quote"]["t"] = "0001-01-01T00:00:00Z"
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "sentinel_timestamp" in caught.value.reasons


def test_empty_quote_is_rejected_with_dictionary_reason() -> None:
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    quote_payload["quote"]["bp"] = 0
    quote_payload["quote"]["ap"] = 0
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL")
    assert "empty_quote" in caught.value.reasons


def test_future_quote_timestamp_beyond_two_seconds_is_fail_closed_for_buy() -> None:
    future_ts = CLOCK + timedelta(microseconds=MAX_FUTURE_SKEW_US + 1)
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    quote_payload["quote"]["t"] = _stamp(future_ts)
    trade_payload["trade"]["t"] = _stamp(CLOCK)
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    from jev_trading_lab.risk.contracts import RiskRejectionReason, RiskStatus

    with pytest.raises(QuoteRejected) as caught:
        _provider(transport).get_quote("AAPL", clock=lambda: CLOCK)
    assert "future" in caught.value.reasons

    verdict = DeterministicRiskLayer().evaluate(
        _buy_signal(),
        _state(),
        None,
        now_ts_us=datetime_to_utc_us(CLOCK),
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.reasons == (RiskRejectionReason.MISSING_QUOTE,)


def test_quote_symbol_mismatch_is_protocol_error() -> None:
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict)
    quote_payload["symbol"] = "MSFT"
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(BrokerProtocolError):
        _provider(transport).get_quote("AAPL")


def test_trade_symbol_mismatch_is_protocol_error() -> None:
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(trade_payload, dict)
    trade_payload["symbol"] = "MSFT"
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(BrokerProtocolError):
        _provider(transport).get_quote("AAPL")


def test_missing_response_symbol_is_protocol_error() -> None:
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    del quote_payload["symbol"]
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(BrokerProtocolError):
        _provider(transport).get_quote("AAPL")

    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(trade_payload, dict)
    del trade_payload["symbol"]
    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(BrokerProtocolError):
        _provider(transport).get_quote("AAPL")


def test_quote_to_snapshot_rejects_symbol_mismatch() -> None:
    from jev_trading_lab.stocks.alpaca_quotes import quote_to_snapshot

    quote = Quote(
        price=173_060_000,
        ts_utc=TRADE_TS,
        source="alpaca_iex",
        symbol="MSFT",
    )
    with pytest.raises((QuoteRejected, BrokerProtocolError, ValueError)):
        quote_to_snapshot("AAPL", quote)


def test_duplicate_json_keys_are_rejected() -> None:
    quote_body = (
        b'{"symbol":"AAPL","symbol":"MSFT","quote":{"t":"2026-12-08T16:52:39.123456789Z",'
        b'"ap":173.24,"bp":173.21}}'
    )
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    transport = ScriptedTransport(
        [
            HttpResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=quote_body,
            ),
            _json_response(200, trade_payload),
        ]
    )
    with pytest.raises(BrokerProtocolError, match="duplicate"):
        _provider(transport).get_quote("AAPL")


def test_nan_json_constant_is_rejected() -> None:
    quote_body = (
        b'{"symbol":"AAPL","quote":{"t":"2026-12-08T16:52:39.123456789Z",'
        b'"ap":NaN,"bp":173.21}}'
    )
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    transport = ScriptedTransport(
        [
            HttpResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=quote_body,
            ),
            _json_response(200, trade_payload),
        ]
    )
    with pytest.raises(BrokerProtocolError, match="constant"):
        _provider(transport).get_quote("AAPL")


def test_fetch_paper_snapshot_fails_closed_when_snapshot_conversion_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jev_trading_lab.stocks import alpaca_quotes

    monkeypatch.setattr(
        alpaca_quotes,
        "fetch_paper_quote",
        lambda *_a, **_k: Quote(
            price=173_060_000,
            ts_utc=TRADE_TS,
            source="alpaca_iex",
            symbol="AAPL",
        ),
    )

    def boom(*_a: object, **_k: object) -> object:
        raise BrokerProtocolError("snapshot conversion failed")

    monkeypatch.setattr(alpaca_quotes, "quote_to_snapshot", boom)
    assert alpaca_quotes.fetch_paper_snapshot("AAPL", environ={}) is None


def _clock() -> datetime:
    return CLOCK


def _future_pair(*, future_book: bool, future_trade: bool, skew_us: int):
    quote_payload = _load("alpaca-aapl-quote-normal.json")
    trade_payload = _load("alpaca-aapl-trade-normal.json")
    assert isinstance(quote_payload, dict) and isinstance(trade_payload, dict)
    future_ts = CLOCK + timedelta(microseconds=skew_us)
    quote_payload["quote"]["t"] = _stamp(future_ts if future_book else CLOCK)
    trade_payload["trade"]["t"] = _stamp(future_ts if future_trade else CLOCK)
    return quote_payload, trade_payload


@pytest.mark.parametrize("entry", ("parse", "get_quote", "fetch_paper_quote"))
@pytest.mark.parametrize(
    ("future_book", "future_trade"),
    ((True, False), (False, True)),
)
def test_future_timestamp_is_rejected_before_min_on_every_entry_point(
    entry: str, future_book: bool, future_trade: bool
) -> None:
    quote_payload, trade_payload = _future_pair(
        future_book=future_book,
        future_trade=future_trade,
        skew_us=MAX_FUTURE_SKEW_US + 1,
    )
    from jev_trading_lab.stocks import alpaca_quotes

    if entry == "parse":
        quote_payload = json.loads(json.dumps(quote_payload), parse_float=Decimal)
        trade_payload = json.loads(json.dumps(trade_payload), parse_float=Decimal)
        with pytest.raises(QuoteRejected) as caught:
            alpaca_quotes.parse_latest_quote_and_trade(
                "AAPL", quote_payload, trade_payload, clock=_clock
            )
        assert "future" in caught.value.reasons
        return

    transport = ScriptedTransport(
        [_json_response(200, quote_payload), _json_response(200, trade_payload)]
    )
    with pytest.raises(QuoteRejected) as caught:
        if entry == "get_quote":
            _provider(transport).get_quote("AAPL", clock=_clock)
        else:
            alpaca_quotes.fetch_paper_quote(
                "AAPL",
                environ={},
                transport=transport,
                credentials=TEST_CREDENTIALS,
                clock=_clock,
            )
    assert "future" in caught.value.reasons


@pytest.mark.parametrize("entry", ("parse", "get_quote", "fetch_paper_quote"))
@pytest.mark.parametrize(
    ("future_book", "future_trade"),
    ((True, False), (False, True)),
)
def test_future_skew_boundary_is_exactly_two_seconds(
    entry: str, future_book: bool, future_trade: bool
) -> None:
    from jev_trading_lab.stocks import alpaca_quotes

    accepted_quote, accepted_trade = _future_pair(
        future_book=future_book,
        future_trade=future_trade,
        skew_us=MAX_FUTURE_SKEW_US,
    )
    rejected_quote, rejected_trade = _future_pair(
        future_book=future_book,
        future_trade=future_trade,
        skew_us=MAX_FUTURE_SKEW_US + 1,
    )

    def _run(quote_payload: object, trade_payload: object) -> Quote:
        if entry == "parse":
            return alpaca_quotes.parse_latest_quote_and_trade(
                "AAPL",
                json.loads(json.dumps(quote_payload), parse_float=Decimal),
                json.loads(json.dumps(trade_payload), parse_float=Decimal),
                clock=_clock,
            )
        transport = ScriptedTransport(
            [_json_response(200, quote_payload), _json_response(200, trade_payload)]
        )
        if entry == "get_quote":
            return _provider(transport).get_quote("AAPL", clock=_clock)
        return alpaca_quotes.fetch_paper_quote(
            "AAPL",
            environ={},
            transport=transport,
            credentials=TEST_CREDENTIALS,
            clock=_clock,
        )

    accepted = _run(accepted_quote, accepted_trade)
    assert accepted.symbol == "AAPL"
    with pytest.raises(QuoteRejected) as caught:
        _run(rejected_quote, rejected_trade)
    assert "future" in caught.value.reasons


def test_non_utc_clock_is_rejected() -> None:
    from datetime import timedelta, timezone

    from jev_trading_lab.stocks.alpaca_quotes import parse_latest_quote_and_trade

    quote_payload = json.loads(
        json.dumps(_load("alpaca-aapl-quote-normal.json")), parse_float=Decimal
    )
    trade_payload = json.loads(
        json.dumps(_load("alpaca-aapl-trade-normal.json")), parse_float=Decimal
    )
    eastern = timezone(timedelta(hours=-5))
    with pytest.raises(ValueError, match="UTC"):
        parse_latest_quote_and_trade(
            "AAPL",
            quote_payload,
            trade_payload,
            clock=lambda: datetime(2026, 12, 8, 11, 52, 40, tzinfo=eastern),
        )
    transport = ScriptedTransport(_ok_pair())
    with pytest.raises(ValueError, match="UTC"):
        _provider(transport).get_quote(
            "AAPL",
            clock=lambda: datetime(2026, 12, 8, 11, 52, 40, tzinfo=eastern),
        )
    assert transport.calls == []


def test_naive_clock_is_rejected() -> None:
    from jev_trading_lab.stocks.alpaca_quotes import parse_latest_quote_and_trade

    quote_payload = json.loads(
        json.dumps(_load("alpaca-aapl-quote-normal.json")), parse_float=Decimal
    )
    trade_payload = json.loads(
        json.dumps(_load("alpaca-aapl-trade-normal.json")), parse_float=Decimal
    )
    with pytest.raises((ValueError, QuoteRejected)):
        parse_latest_quote_and_trade(
            "AAPL",
            quote_payload,
            trade_payload,
            clock=lambda: datetime(2026, 12, 8, 16, 52, 40),
        )


def test_fetch_paper_snapshot_propagates_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jev_trading_lab.stocks import alpaca_quotes

    def boom(*_a: object, **_k: object) -> Quote:
        raise RuntimeError("quote provider crashed")

    monkeypatch.setattr(alpaca_quotes, "fetch_paper_quote", boom)
    with pytest.raises(RuntimeError, match="crashed"):
        alpaca_quotes.fetch_paper_snapshot("AAPL", environ={})


def test_fetch_paper_snapshot_propagates_missing_credentials() -> None:
    from jev_trading_lab.stocks.alpaca_quotes import fetch_paper_snapshot

    with pytest.raises(BrokerConfigError, match="FILE"):
        fetch_paper_snapshot("AAPL", environ={})


def test_json_prices_are_decimal_before_micros_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jev_trading_lab.stocks import alpaca_quotes

    seen: list[object] = []
    original = alpaca_quotes._price_to_micros

    def spy(symbol: str, value: object) -> int:
        seen.append(value)
        assert type(value) is not float
        return original(symbol, value)

    monkeypatch.setattr(alpaca_quotes, "_price_to_micros", spy)
    transport = ScriptedTransport(_ok_pair())
    quote = _provider(transport).get_quote("AAPL", clock=_clock)
    assert quote.price == 173_060_000
    assert seen
    assert all(type(value) is Decimal for value in seen)


def test_yahoo_quote_path_uses_injected_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jev_trading_lab.stocks import alpaca_quotes
    from jev_trading_lab.stocks import slice as stock_slice

    payload = json.loads(
        (FIXTURES / "yahoo-aapl-chart-v8-2026-12-08.json").read_text(encoding="utf-8")
    )
    raw = json.dumps(payload).encode("utf-8")

    class _YahooResponse:
        status = 200

        def __init__(self) -> None:
            self.headers = self

        def get_content_type(self) -> str:
            return "application/json"

        def __enter__(self) -> _YahooResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, _limit: int) -> bytes:
            return raw

    seen: list[datetime] = []

    def clock() -> datetime:
        seen.append(CLOCK)
        return CLOCK

    monkeypatch.setattr(
        stock_slice.urllib.request,
        "urlopen",
        lambda *_a, **_k: _YahooResponse(),
    )
    quote = alpaca_quotes.fetch_paper_quote(
        "AAPL",
        provider="yahoo",
        clock=clock,
    )
    assert seen
    assert quote.source == "yahoo_chart_v8.regularMarket"
    snapshot = stock_slice._fetch_quote("AAPL", clock=clock)
    assert snapshot["age_seconds"] == max(
        0, int((CLOCK - quote.ts_utc).total_seconds())
    )


def test_yahoo_naive_clock_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from jev_trading_lab.stocks import alpaca_quotes
    from jev_trading_lab.stocks import slice as stock_slice

    payload = json.loads(
        (FIXTURES / "yahoo-aapl-chart-v8-2026-12-08.json").read_text(encoding="utf-8")
    )
    raw = json.dumps(payload).encode("utf-8")

    class _YahooResponse:
        status = 200

        def __init__(self) -> None:
            self.headers = self

        def get_content_type(self) -> str:
            return "application/json"

        def __enter__(self) -> _YahooResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, _limit: int) -> bytes:
            return raw

    monkeypatch.setattr(
        stock_slice.urllib.request,
        "urlopen",
        lambda *_a, **_k: _YahooResponse(),
    )
    with pytest.raises(ValueError, match="clock"):
        alpaca_quotes.fetch_paper_quote(
            "AAPL",
            provider="yahoo",
            clock=lambda: datetime(2026, 12, 8, 16, 52, 40),
        )


def test_yahoo_non_utc_clock_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta, timezone

    from jev_trading_lab.stocks import alpaca_quotes
    from jev_trading_lab.stocks import slice as stock_slice

    called = {"urlopen": False}

    def boom(*_a: object, **_k: object) -> object:
        called["urlopen"] = True
        raise AssertionError("Yahoo request must not run for a non-UTC clock")

    monkeypatch.setattr(stock_slice.urllib.request, "urlopen", boom)
    eastern = timezone(timedelta(hours=-5))
    with pytest.raises(ValueError, match="UTC"):
        alpaca_quotes.fetch_paper_quote(
            "AAPL",
            provider="yahoo",
            clock=lambda: datetime(2026, 12, 8, 11, 52, 40, tzinfo=eastern),
        )
    with pytest.raises(ValueError, match="UTC"):
        stock_slice._fetch_quote(
            "AAPL",
            clock=lambda: datetime(2026, 12, 8, 11, 52, 40, tzinfo=eastern),
        )
    assert called["urlopen"] is False


def test_yahoo_invalid_clock_is_rejected_before_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jev_trading_lab.stocks import slice as stock_slice

    called = {"urlopen": False}

    def boom(*_a: object, **_k: object) -> object:
        called["urlopen"] = True
        raise AssertionError("Yahoo request must not run for an invalid clock")

    monkeypatch.setattr(stock_slice.urllib.request, "urlopen", boom)
    with pytest.raises(ValueError, match="clock"):
        stock_slice._fetch_quote(
            "AAPL",
            clock=lambda: datetime(2026, 12, 8, 16, 52, 40),
        )
    assert called["urlopen"] is False


def test_stocks_alpaca_quotes_does_not_import_llm_or_kalshi() -> None:
    path = SRC / "stocks/alpaca_quotes.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
        for name in names:
            segments = name.split(".")
            assert "llm" not in segments
            assert "kalshi" not in segments
