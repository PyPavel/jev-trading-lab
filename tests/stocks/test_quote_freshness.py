"""Quote freshness: last-trade time, not the daily bar open."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jev_trading_lab.core.manifest import parse_manifest_bytes
from jev_trading_lab.exporter import MetricsExporter
from jev_trading_lab.stocks import slice as stock_slice

FIXTURE = (
    Path(__file__).parents[1] / "fixtures/stocks/yahoo-aapl-chart-v8-2026-12-08.json"
)
# Synthetic: today's bar close is 100.0 while regularMarketPrice is 351.55.
# The captured chart has both at 351.75, so it cannot prove the price source.
SYNTHETIC = (
    Path(__file__).parents[1]
    / "fixtures/stocks/yahoo-aapl-synthetic-divergent-close.json"
)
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


def _meta(payload: dict[str, object]) -> dict[str, object]:
    chart = payload["chart"]
    assert isinstance(chart, dict)
    result = chart["result"]
    assert isinstance(result, list)
    item = result[0]
    assert isinstance(item, dict)
    meta = item["meta"]
    assert isinstance(meta, dict)
    return meta


def test_recorded_aapl_uses_regular_market_price_and_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _chart()
    _install_chart(monkeypatch, payload)
    meta = _meta(payload)
    expected_ts = datetime.fromtimestamp(int(meta["regularMarketTime"]), UTC)

    quote = stock_slice._fetch_quote("AAPL")

    assert quote["price_micros"] == stock_slice._microdollars(
        float(meta["regularMarketPrice"])
    )
    assert quote["timestamp"] == expected_ts.isoformat().replace("+00:00", "Z")
    trade = stock_slice._last_trade_quote("AAPL", payload["chart"]["result"][0])
    assert trade.ts_utc == expected_ts
    assert trade.source == "yahoo_chart_v8.regularMarket"
    assert trade.ts_utc != BAR_OPEN


def test_synthetic_bar_close_is_not_the_quote_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic fixture: bar close 100.0, regularMarketPrice 351.55."""
    payload = json.loads(SYNTHETIC.read_text())
    assert isinstance(payload, dict)
    _install_chart(monkeypatch, payload)

    quote = stock_slice._fetch_quote("AAPL")

    assert quote["price_micros"] == 351_550_000
    assert quote["price_micros"] != 100_000_000


def test_recorded_last_trade_passes_gate_at_observed_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _chart()
    _install_chart(monkeypatch, payload)
    quote = stock_slice._fetch_quote("AAPL")
    meta = _meta(payload)
    observed = datetime.fromtimestamp(int(meta["regularMarketTime"]), UTC) + timedelta(
        seconds=1
    )

    validated = stock_slice._validate_quotes(
        [quote], ("AAPL",), fetched_at={"AAPL": observed}
    )

    assert validated[0]["timestamp"] == quote["timestamp"]
    assert validated[0]["price_micros"] == quote["price_micros"]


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

    validated = stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})

    assert validated[0]["symbol"] == "AAPL"


def test_age_one_second_past_threshold_is_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    quote = _snapshot(CLOCK - timedelta(seconds=61))
    caplog.set_level(logging.WARNING, logger="jev_trading_lab.stocks.slice")

    with pytest.raises(ValueError, match="stale"):
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})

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
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})

    monkeypatch.setenv("JEV_MAX_QUOTE_AGE_S", "120")
    stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})


def test_two_seconds_in_the_future_is_accepted() -> None:
    quote = _snapshot(CLOCK + timedelta(seconds=2))

    stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})


def test_more_than_two_seconds_in_the_future_is_rejected() -> None:
    quote = _snapshot(CLOCK + timedelta(seconds=3))

    with pytest.raises(ValueError, match="future"):
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})


def test_future_skew_constant_is_two_seconds() -> None:
    assert stock_slice.MAX_FUTURE_SKEW_S == 2.0


def test_future_skew_at_limit_is_accepted() -> None:
    quote = _snapshot(CLOCK + timedelta(seconds=2))

    stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})


def test_future_skew_just_past_limit_is_rejected() -> None:
    quote = _snapshot(CLOCK + timedelta(milliseconds=2001))

    with pytest.raises(ValueError, match="future") as caught:
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})

    assert "stale" not in str(caught.value)


def test_unparseable_timestamp_is_invalid_not_missing() -> None:
    quote = _snapshot(CLOCK)
    quote["timestamp"] = "not-a-timestamp"

    with pytest.raises(ValueError, match="invalid_timestamp") as caught:
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})

    assert "missing_timestamp" not in str(caught.value)


def test_naive_timestamp_is_rejected() -> None:
    quote = _snapshot(datetime(2026, 12, 8, 16, 52, 40))

    with pytest.raises(ValueError, match="naive_timestamp"):
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})


def test_absent_fetch_time_is_not_a_missing_timestamp() -> None:
    quote = _snapshot(CLOCK)

    with pytest.raises(ValueError, match="missing_fetch_time") as caught:
        stock_slice._validate_quotes([quote], ("AAPL",), fetched_at={})

    assert "missing_timestamp" not in str(caught.value)


def test_missing_timestamp_is_rejected() -> None:
    quote = _snapshot(None)

    with pytest.raises(ValueError, match="missing_timestamp"):
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": CLOCK})


def test_outside_session_blocks_a_fresh_quote() -> None:
    quote = _snapshot(AFTER_CLOSE - timedelta(seconds=1))

    with pytest.raises(ValueError, match="outside_session") as caught:
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": AFTER_CLOSE})

    assert "stale" not in str(caught.value)


def test_off_session_stale_quote_reports_age_and_session() -> None:
    quote = _snapshot(BAR_OPEN)

    with pytest.raises(ValueError, match="outside_session") as caught:
        stock_slice._validate_quotes([quote], fetched_at={"AAPL": AFTER_CLOSE})

    assert "stale" not in str(caught.value)


def _rejecting_fetch(monkeypatch: pytest.MonkeyPatch, quote: dict[str, object]) -> None:
    monkeypatch.setattr(stock_slice, "_fetch_quote", lambda _symbol: quote)
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: CLOCK)


def test_rejection_counter_accumulates_across_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK - timedelta(seconds=61)))

    stock_slice.observe_public("AAPL", tmp_path)
    stock_slice.observe_public("AAPL", tmp_path)

    prom = (tmp_path / "stocks.prom").read_text()
    rows = [
        json.loads(line)
        for line in (tmp_path / "results.jsonl").read_text().splitlines()
    ]
    assert [row["rejection_reasons"] for row in rows] == [["stale"], ["stale"]]
    assert 'trader_quote_rejections_total{venue="stocks",reason="stale"} 2' in prom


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
    assert 'trader_quote_rejections_total{venue="stocks",reason="stale"} 1' in prom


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
    assert (
        'trader_quote_rejections_total{venue="stocks",reason="outside_session"} 1'
        in prom
    )


def test_closed_session_last_trade_is_outside_session_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """16:00 ET close print, clock 20:00 ET. Age is not also labeled stale."""
    close = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
    evening = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    monkeypatch.setattr(stock_slice, "_fetch_quote", lambda _symbol: _snapshot(close))
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: evening)

    stock_slice.observe_public("AAPL", tmp_path)

    row = json.loads((tmp_path / "results.jsonl").read_text().splitlines()[0])
    prom = (tmp_path / "stocks.prom").read_text()
    assert row["rejection_reasons"] == ["outside_session"]
    assert 'reason="stale"' not in prom


def test_each_symbol_is_aged_at_its_own_fetch_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = datetime(2026, 12, 8, 16, 52, 40, tzinfo=UTC)
    state = {"at": origin}

    def clock() -> datetime:
        return state["at"]

    def fetch(symbol: str) -> dict[str, object]:
        state["at"] = state["at"] + timedelta(seconds=5)
        return _snapshot(state["at"], symbol=symbol)

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(stock_slice, "_utc_now", clock)
    monkeypatch.setattr(stock_slice, "_fetch_quote", fetch)

    stock_slice.observe_public("AAPL,MSFT,NVDA", tmp_path)

    text = (tmp_path / "results.jsonl").read_text()
    assert "future" not in text
    assert "stale" not in text
    row = json.loads(text.splitlines()[0])
    assert row["quote_age_ms"] == {"AAPL": 0, "MSFT": 0, "NVDA": 0}


def test_quote_age_ms_on_accepted_and_rejected_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = tmp_path / "fresh"
    rejected = tmp_path / "rejected"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: CLOCK)
    monkeypatch.setattr(
        stock_slice,
        "_fetch_quote",
        lambda _symbol: _snapshot(CLOCK - timedelta(milliseconds=1500)),
    )

    stock_slice.observe_public("AAPL", fresh)

    fresh_rows = [
        json.loads(line) for line in (fresh / "results.jsonl").read_text().splitlines()
    ]
    assert fresh_rows
    assert all(row["quote_age_ms"] == {"AAPL": 1500} for row in fresh_rows)

    monkeypatch.setattr(
        stock_slice,
        "_fetch_quote",
        lambda _symbol: _snapshot(CLOCK) | {"timestamp": "not-a-timestamp"},
    )
    stock_slice.observe_public("AAPL", rejected)
    rejected_row = json.loads((rejected / "results.jsonl").read_text().splitlines()[0])
    assert rejected_row["quote_age_ms"] == {"AAPL": None}
    assert "quote_age_ms" not in (rejected / "stocks.prom").read_text()


def test_manifest_rejects_exchange_date_quote_semantics() -> None:
    example = json.loads(EXAMPLE.read_text())
    assert (
        example["providers"]["stock_ohlcv_actions"]["timestamp_semantics"]
        == NEW_SEMANTICS
    )
    example["providers"]["stock_ohlcv_actions"]["timestamp_semantics"] = OLD_SEMANTICS

    with pytest.raises(ValueError, match="timestamp"):
        parse_manifest_bytes(json.dumps(example).encode())


def _sample_lines(text: str, metric: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if line.startswith(f"{metric}{{") or line.startswith(f"{metric} ")
    ]


def _spy_observe_quote_age(
    monkeypatch: pytest.MonkeyPatch, exporter: MetricsExporter
) -> list[tuple[str, float]]:
    calls: list[tuple[str, float]] = []
    original = exporter.observe_quote_age

    def wrapped(venue: str, age_seconds: float) -> None:
        calls.append((venue, age_seconds))
        original(venue, age_seconds)

    monkeypatch.setattr(exporter, "observe_quote_age", wrapped)
    return calls


def test_observe_public_exporter_stale_records_rejection_and_exact_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = MetricsExporter()
    age_calls = _spy_observe_quote_age(monkeypatch, exporter)
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK - timedelta(seconds=61)))

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    assert summary["arms"] == {"cycle": "failed"}
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_rejections_total",
            {"venue": "stocks", "reason": "stale"},
        )
        == 1.0
    )
    assert len(_sample_lines(exporter.render(), "trader_quote_rejections_total")) == 1
    assert age_calls == [("stocks", 61.0)]
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        == 1.0
    )
    assert exporter.registry.get_sample_value(
        "trader_quote_age_seconds_sum", {"venue": "stocks"}
    ) == pytest.approx(61.0)
    assert "trader_quote_age_seconds" not in (tmp_path / "stocks.prom").read_text()


def test_observe_public_exporter_future_skips_quote_age_without_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = MetricsExporter()
    age_calls = _spy_observe_quote_age(monkeypatch, exporter)
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK + timedelta(seconds=3)))

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    assert summary["arms"] == {"cycle": "failed"}
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_rejections_total",
            {"venue": "stocks", "reason": "future"},
        )
        == 1.0
    )
    assert len(_sample_lines(exporter.render(), "trader_quote_rejections_total")) == 1
    assert age_calls == []
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        is None
    )


@pytest.mark.parametrize(
    "reason",
    [
        "naive_timestamp",
        "missing_timestamp",
        "invalid_timestamp",
        "missing_regular_market_time",
        "missing_fetch_time",
    ],
)
def test_observe_public_exporter_non_age_rejections_record_reason_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    exporter = MetricsExporter()
    age_calls = _spy_observe_quote_age(monkeypatch, exporter)

    if reason == "naive_timestamp":
        _rejecting_fetch(monkeypatch, _snapshot(datetime(2026, 12, 8, 16, 52, 40)))
    elif reason == "missing_timestamp":
        _rejecting_fetch(monkeypatch, _snapshot(None))
    elif reason == "invalid_timestamp":
        _rejecting_fetch(
            monkeypatch, _snapshot(CLOCK) | {"timestamp": "not-a-timestamp"}
        )
    elif reason == "missing_regular_market_time":
        payload = _chart()
        meta = _meta(payload)
        meta["regularMarketTime"] = None
        _install_chart(monkeypatch, payload)
    elif reason == "missing_fetch_time":
        _rejecting_fetch(monkeypatch, _snapshot(CLOCK, symbol="MSFT"))

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    assert summary["arms"] == {"cycle": "failed"}
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_rejections_total",
            {"venue": "stocks", "reason": reason},
        )
        == 1.0
    )
    assert len(_sample_lines(exporter.render(), "trader_quote_rejections_total")) == 1
    assert age_calls == []
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        is None
    )


def test_observe_public_exporter_outside_session_old_quote_records_only_outside_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = MetricsExporter()
    age_calls = _spy_observe_quote_age(monkeypatch, exporter)
    monkeypatch.setattr(
        stock_slice, "_fetch_quote", lambda _symbol: _snapshot(BAR_OPEN)
    )
    monkeypatch.setattr(stock_slice, "_utc_now", lambda: AFTER_CLOSE)

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    expected_age_s = (AFTER_CLOSE - BAR_OPEN).total_seconds()
    assert expected_age_s > 60
    assert summary["arms"] == {"cycle": "skipped"}
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_rejections_total",
            {"venue": "stocks", "reason": "outside_session"},
        )
        == 1.0
    )
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_rejections_total",
            {"venue": "stocks", "reason": "stale"},
        )
        is None
    )
    assert len(_sample_lines(exporter.render(), "trader_quote_rejections_total")) == 1
    assert age_calls == [("stocks", expected_age_s)]
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        == 1.0
    )
    assert exporter.registry.get_sample_value(
        "trader_quote_age_seconds_sum", {"venue": "stocks"}
    ) == pytest.approx(expected_age_s)


def test_observe_public_exporter_accepted_fresh_quote_observes_age_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = MetricsExporter()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK - timedelta(seconds=10)))

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    assert summary["arms"] == {"ai": "failed", "deterministic": "completed"}
    assert _sample_lines(exporter.render(), "trader_quote_rejections_total") == []
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        == 1.0
    )
    assert exporter.registry.get_sample_value(
        "trader_quote_age_seconds_sum", {"venue": "stocks"}
    ) == pytest.approx(10.0)
    assert "trader_quote_age_seconds" not in (tmp_path / "stocks.prom").read_text()


def test_observe_public_exporter_accepted_future_skew_does_not_observe_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = MetricsExporter()
    age_calls = _spy_observe_quote_age(monkeypatch, exporter)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    _rejecting_fetch(monkeypatch, _snapshot(CLOCK + timedelta(seconds=1)))

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    assert summary["arms"] == {"ai": "failed", "deterministic": "completed"}
    assert _sample_lines(exporter.render(), "trader_quote_rejections_total") == []
    assert age_calls == []
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_age_seconds_count", {"venue": "stocks"}
        )
        is None
    )


@pytest.mark.parametrize("price", [None, "bad", False])
def test_missing_regular_market_price_raises_value_error_not_quote_rejected(
    price: object,
) -> None:
    payload = _chart()
    chart = payload["chart"]["result"][0]
    assert isinstance(chart, dict)
    meta = chart["meta"]
    assert isinstance(meta, dict)
    meta["regularMarketPrice"] = price

    with pytest.raises(ValueError, match="missing_regular_market_price") as caught:
        stock_slice._last_trade_quote("AAPL", chart)

    assert not isinstance(caught.value, stock_slice.QuoteRejected)


def test_observe_public_missing_regular_market_price_fails_without_rejection_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exporter = MetricsExporter()
    age_calls = _spy_observe_quote_age(monkeypatch, exporter)
    payload = _chart()
    meta = _meta(payload)
    del meta["regularMarketPrice"]
    _install_chart(monkeypatch, payload)

    summary = stock_slice.observe_public("AAPL", tmp_path, exporter=exporter)

    row = json.loads((tmp_path / "results.jsonl").read_text().splitlines()[0])
    prom = (tmp_path / "stocks.prom").read_text()
    assert summary["arms"] == {"cycle": "failed"}
    assert row["terminal_status"] == "failed"
    assert "rejection_reasons" not in row
    assert _sample_lines(exporter.render(), "trader_quote_rejections_total") == []
    assert "trader_quote_rejections_total" not in prom
    assert age_calls == []
