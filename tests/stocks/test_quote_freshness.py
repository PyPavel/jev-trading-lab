"""Quote freshness: last-trade time, not the daily bar open."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jev_trading_lab.core.manifest import parse_manifest_bytes
from jev_trading_lab.stocks import slice as stock_slice

FIXTURE = Path(__file__).parents[1] / "fixtures/stocks/yahoo-aapl-2026-12-08.json"
EXAMPLE = Path(__file__).parents[2] / "config/phase1.example.json"
CLOCK = datetime(2026, 12, 8, 16, 52, 40, tzinfo=UTC)
LAST_TRADE = datetime(2026, 12, 8, 16, 52, 39, tzinfo=UTC)
BAR_OPEN = datetime(2026, 12, 8, 14, 30, tzinfo=UTC)
AFTER_CLOSE = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)
NEW_SEMANTICS = "regular_market_time_utc"
OLD_SEMANTICS = "exchange_date_and_first_successful_retrieval_utc"


class _YahooResponse:
    status = 200

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.headers = self

    def get_content_type(self) -> str:
        return "application/json"

    def __enter__(self) -> _YahooResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return self._payload


def _chart() -> dict[str, object]:
    value = json.loads(FIXTURE.read_text())
    assert isinstance(value, dict)
    return value


def _install_chart(monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]) -> None:
    raw = json.dumps(payload).encode()

    def urlopen(*_args: object, **_kwargs: object) -> _YahooResponse:
        return _YahooResponse(raw)

    monkeypatch.setattr(stock_slice.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: CLOCK, raising=False)


def _snapshot(timestamp: datetime | None, *, symbol: str = "AAPL") -> dict[str, object]:
    if timestamp is None:
        text: object = None
    elif timestamp.tzinfo is None:
        text = timestamp.isoformat()
    else:
        text = timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {
        "symbol": symbol,
        "timestamp": text,
        "price_micros": 351_550_000,
        "previous_close_micros": 349_460_000,
        "request_status": "success",
        "request_latency_ms": 1,
        "age_seconds": 0,
    }


def test_recorded_aapl_uses_regular_market_price_and_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_chart(monkeypatch, _chart())

    quote = stock_slice._fetch_quote("AAPL")

    assert quote["price_micros"] == 351_550_000
    assert quote["timestamp"] == "2026-12-08T16:52:39Z"
    trade = stock_slice._last_trade_quote("AAPL", _chart()["chart"]["result"][0])
    assert trade == stock_slice.Quote(
        price=351_550_000,
        ts_utc=LAST_TRADE,
        source="yahoo_chart_v8.regularMarket",
    )
    assert trade.ts_utc != BAR_OPEN


def test_recorded_last_trade_passes_gate_at_observed_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_chart(monkeypatch, _chart())
    quote = stock_slice._fetch_quote("AAPL")

    validated = stock_slice._validate_quotes([quote], ("AAPL",), clock=lambda: CLOCK)

    assert validated[0]["timestamp"] == "2026-12-08T16:52:39Z"
    assert validated[0]["price_micros"] == 351_550_000


@pytest.mark.parametrize("stamp", [None, 0])
def test_missing_regular_market_time_is_rejected(
    monkeypatch: pytest.MonkeyPatch, stamp: object
) -> None:
    payload = _chart()
    meta = payload["chart"]["result"][0]["meta"]
    assert isinstance(meta, dict)
    meta["regularMarketTime"] = stamp
    _install_chart(monkeypatch, payload)

    with pytest.raises(ValueError, match="missing_regular_market_time"):
        stock_slice._fetch_quote("AAPL")


def test_absent_regular_market_time_does_not_fall_back_to_bar_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _chart()
    meta = payload["chart"]["result"][0]["meta"]
    assert isinstance(meta, dict)
    del meta["regularMarketTime"]
    _install_chart(monkeypatch, payload)

    with pytest.raises(ValueError, match="missing_regular_market_time"):
        stock_slice._fetch_quote("AAPL")


def test_age_exactly_at_threshold_is_accepted() -> None:
    quote = _snapshot(CLOCK - timedelta(seconds=60))

    validated = stock_slice._validate_quotes([quote], clock=lambda: CLOCK)

    assert validated[0]["symbol"] == "AAPL"


def test_age_one_second_past_threshold_is_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    quote = _snapshot(CLOCK - timedelta(seconds=61))
    caplog.set_level(logging.WARNING, logger="jev_trading_lab.stocks.slice")

    with pytest.raises(ValueError, match="stale"):
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)

    assert any(
        "AAPL" in record.message and "stale" in record.message
        for record in caplog.records
    )


def test_max_quote_age_s_override_changes_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_MAX_QUOTE_AGE_S", "30")
    quote = _snapshot(CLOCK - timedelta(seconds=45))

    with pytest.raises(ValueError, match="stale"):
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)

    monkeypatch.setenv("JEV_MAX_QUOTE_AGE_S", "120")
    stock_slice._validate_quotes([quote], clock=lambda: CLOCK)


def test_two_seconds_in_the_future_is_accepted() -> None:
    quote = _snapshot(CLOCK + timedelta(seconds=2))

    stock_slice._validate_quotes([quote], clock=lambda: CLOCK)


def test_more_than_two_seconds_in_the_future_is_rejected() -> None:
    quote = _snapshot(CLOCK + timedelta(seconds=3))

    with pytest.raises(ValueError, match="future"):
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)


def test_future_skew_constant_is_two_seconds() -> None:
    assert stock_slice.MAX_FUTURE_SKEW_S == 2.0


def test_future_skew_at_limit_is_accepted() -> None:
    quote = _snapshot(CLOCK + timedelta(seconds=2))

    stock_slice._validate_quotes([quote], clock=lambda: CLOCK)


def test_future_skew_just_past_limit_is_rejected() -> None:
    quote = _snapshot(CLOCK + timedelta(milliseconds=2001))

    with pytest.raises(ValueError, match="future") as caught:
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)

    assert "stale" not in str(caught.value)


def test_unparseable_timestamp_is_invalid_not_missing() -> None:
    quote = _snapshot(CLOCK)
    quote["timestamp"] = "not-a-timestamp"

    with pytest.raises(ValueError, match="invalid_timestamp") as caught:
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)

    assert "missing_timestamp" not in str(caught.value)


def test_naive_timestamp_is_rejected() -> None:
    quote = _snapshot(datetime(2026, 12, 8, 16, 52, 40))

    with pytest.raises(ValueError, match="naive_timestamp"):
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)


def test_missing_timestamp_is_rejected() -> None:
    quote = _snapshot(None)

    with pytest.raises(ValueError, match="missing_timestamp"):
        stock_slice._validate_quotes([quote], clock=lambda: CLOCK)


def test_outside_session_blocks_a_fresh_quote() -> None:
    quote = _snapshot(AFTER_CLOSE - timedelta(seconds=1))

    with pytest.raises(ValueError, match="outside_session") as caught:
        stock_slice._validate_quotes([quote], clock=lambda: AFTER_CLOSE)

    assert "stale" not in str(caught.value)


def test_off_session_stale_quote_reports_age_and_session() -> None:
    quote = _snapshot(BAR_OPEN)

    with pytest.raises(ValueError, match="stale") as caught:
        stock_slice._validate_quotes([quote], clock=lambda: AFTER_CLOSE)

    message = str(caught.value)
    assert "outside_session" in message


def _rejecting_fetch(monkeypatch: pytest.MonkeyPatch, quote: dict[str, object]) -> None:
    monkeypatch.setattr(stock_slice, "_fetch_quote", lambda _symbol: quote)
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: CLOCK)


def test_rejection_counter_accumulates_across_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK - timedelta(seconds=61)))

    stock_slice.observe_public("AAPL", tmp_path)
    if hasattr(stock_slice, "_QUOTE_REJECTIONS"):
        stock_slice._QUOTE_REJECTIONS.clear()
    stock_slice.observe_public("AAPL", tmp_path)

    prom = (tmp_path / "stocks.prom").read_text()
    rows = [
        json.loads(line)
        for line in (tmp_path / "results.jsonl").read_text().splitlines()
    ]
    assert [row["rejection_reasons"] for row in rows] == [["stale"], ["stale"]]
    assert 'jev_stocks_stale_quote_rejections_total{reason="stale"} 2' in prom


def test_in_session_stale_quote_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK - timedelta(seconds=61)))

    summary = stock_slice.observe_public("AAPL", tmp_path)

    prom = (tmp_path / "stocks.prom").read_text()
    row = json.loads((tmp_path / "results.jsonl").read_text().splitlines()[0])
    assert summary["arms"] == {"cycle": "failed"}
    assert row["terminal_status"] == "failed"
    assert row["rejection_reasons"] == ["stale"]
    assert 'jev_stocks_failures_total{arm="cycle"} 1' in prom
    assert 'jev_stocks_cycle_status{status="failure"} 1' in prom
    assert 'jev_stocks_stale_quote_rejections_total{reason="stale"} 1' in prom


def test_outside_session_is_skipped_and_not_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        stock_slice,
        "_fetch_quote",
        lambda _symbol: _snapshot(AFTER_CLOSE - timedelta(seconds=1)),
    )
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: AFTER_CLOSE)

    summary = stock_slice.observe_public("AAPL", tmp_path)

    prom = (tmp_path / "stocks.prom").read_text()
    row = json.loads((tmp_path / "results.jsonl").read_text().splitlines()[0])
    assert summary["arms"] == {"cycle": "skipped"}
    assert row["terminal_status"] == "skipped"
    assert row["rejection_reasons"] == ["outside_session"]
    assert 'jev_stocks_failures_total{arm="cycle"} 0' in prom
    assert 'jev_stocks_cycle_status{status="skipped"} 1' in prom
    assert 'jev_stocks_cycle_status{status="failure"}' not in prom
    assert 'jev_stocks_stale_quote_rejections_total{reason="outside_session"} 1' in prom


def test_manifest_rejects_exchange_date_quote_semantics() -> None:
    example = json.loads(EXAMPLE.read_text())
    assert (
        example["providers"]["stock_ohlcv_actions"]["timestamp_semantics"]
        == NEW_SEMANTICS
    )
    example["providers"]["stock_ohlcv_actions"]["timestamp_semantics"] = OLD_SEMANTICS

    with pytest.raises(ValueError, match="timestamp"):
        parse_manifest_bytes(json.dumps(example).encode())
