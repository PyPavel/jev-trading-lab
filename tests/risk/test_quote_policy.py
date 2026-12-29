from __future__ import annotations

from datetime import UTC, datetime, timedelta

from jev_trading_lab.risk import (
    QuoteSnapshot,
    RiskRejectionReason,
    RiskStatus,
    SignalSide,
)
from jev_trading_lab.risk.contracts import MAX_FUTURE_SKEW_US
from jev_trading_lab.risk.layer import DeterministicRiskLayer
from jev_trading_lab.stocks import slice as stock_slice
from tests.risk.test_layer import (
    MICRO,
    NOW_US,
    PRICE_100,
    _quote,
    _signal,
    _state,
)

HELD_QTY = 80 * MICRO
HELD_NOTIONAL = 8_000 * MICRO


def _long_state() -> object:
    return _state(
        positions={"AAPL": HELD_NOTIONAL},
        quantities={"AAPL": HELD_QTY},
    )


def test_future_skew_boundary_matches_shared_constant() -> None:
    layer = DeterministicRiskLayer()
    state = _state()
    accepted = layer.evaluate(
        _signal(signal_id="skew-ok", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US + MAX_FUTURE_SKEW_US),
        now_ts_us=NOW_US,
    )
    assert accepted.status is RiskStatus.APPROVED
    rejected = layer.evaluate(
        _signal(signal_id="skew-over", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US + MAX_FUTURE_SKEW_US + 1),
        now_ts_us=NOW_US,
    )
    assert rejected.status is RiskStatus.REJECTED
    assert rejected.reasons == (RiskRejectionReason.FUTURE_QUOTE,)
    slightly_future = layer.evaluate(
        _signal(signal_id="skew-201", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US + 2_010_000),
        now_ts_us=NOW_US,
    )
    assert slightly_future.reasons == (RiskRejectionReason.FUTURE_QUOTE,)


def test_slice_and_risk_share_future_skew_constant() -> None:
    assert MAX_FUTURE_SKEW_US == 2_000_000
    assert stock_slice.MAX_FUTURE_SKEW_S == 2
    clock = datetime(2026, 12, 8, 16, 52, 40, tzinfo=UTC)
    accepted = {
        "symbol": "AAPL",
        "timestamp": (clock + timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
        "price_micros": 351_550_000,
        "previous_close_micros": 349_460_000,
        "request_status": "success",
        "request_latency_ms": 1,
        "age_seconds": 0,
    }
    stock_slice._validate_quotes([accepted], fetched_at={"AAPL": clock})
    rejected = dict(accepted)
    rejected["timestamp"] = (
        (clock + timedelta(seconds=2, microseconds=1))
        .isoformat()
        .replace("+00:00", "Z")
    )
    try:
        stock_slice._validate_quotes([rejected], fetched_at={"AAPL": clock})
    except ValueError as error:
        assert "future" in str(error)
    else:
        raise AssertionError("slice must reject quotes beyond the shared skew")


def test_stale_missing_future_quote_allows_risk_reducing_sell() -> None:
    layer = DeterministicRiskLayer()
    state = _long_state()
    stale = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="stale-exit",
            target_notional_micros=1_000 * MICRO,
        ),
        state,
        _quote(quote_ts_us=NOW_US - (60 * MICRO + 1)),
        now_ts_us=NOW_US,
    )
    assert stale.status is RiskStatus.APPROVED
    assert stale.approved_quantity_micros == HELD_QTY
    missing = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="missing-exit",
            quantity_micros=10 * MICRO,
            target_notional_micros=None,
        ),
        state,
        None,
        now_ts_us=NOW_US,
    )
    assert missing.status is RiskStatus.APPROVED
    assert missing.approved_quantity_micros == HELD_QTY
    future = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="future-exit",
            target_notional_micros=1_000 * MICRO,
        ),
        state,
        _quote(quote_ts_us=NOW_US + MAX_FUTURE_SKEW_US + 1),
        now_ts_us=NOW_US,
    )
    assert future.status is RiskStatus.APPROVED
    assert future.approved_quantity_micros == HELD_QTY


def test_stale_quote_still_rejects_entry_buy() -> None:
    layer = DeterministicRiskLayer()
    verdict = layer.evaluate(
        _signal(signal_id="stale-buy", target_notional_micros=5_000 * MICRO),
        _state(),
        _quote(quote_ts_us=NOW_US - (60 * MICRO + 1)),
        now_ts_us=NOW_US,
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.reasons == (RiskRejectionReason.STALE_QUOTE,)


def test_oversell_is_not_treated_as_stale_exit() -> None:
    layer = DeterministicRiskLayer()
    verdict = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="stale-oversell",
            quantity_micros=HELD_QTY + 1,
            target_notional_micros=None,
        ),
        _long_state(),
        _quote(quote_ts_us=NOW_US - (60 * MICRO + 1)),
        now_ts_us=NOW_US,
    )
    assert verdict.status is RiskStatus.REJECTED
    assert RiskRejectionReason.STALE_QUOTE in verdict.reasons
    assert verdict.approved is False


def test_missing_price_flatten_uses_ledger_quantity() -> None:
    layer = DeterministicRiskLayer()
    verdict = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="flatten-missing",
            target_notional_micros=HELD_NOTIONAL,
        ),
        _long_state(),
        QuoteSnapshot(
            symbol="AAPL",
            price_micros=0,
            quote_ts_us=NOW_US,
            source="test_feed",
        ),
        now_ts_us=NOW_US,
    )
    # Invalid price is not a stale/missing/future exception; keep fail-closed.
    assert verdict.status is RiskStatus.REJECTED
    flatten = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="flatten-none",
            target_notional_micros=HELD_NOTIONAL,
        ),
        _long_state(),
        None,
        now_ts_us=NOW_US,
    )
    assert flatten.status is RiskStatus.APPROVED
    assert flatten.approved_quantity_micros == HELD_QTY
    assert flatten.approved_notional_micros == HELD_NOTIONAL
    assert PRICE_100 > 0
