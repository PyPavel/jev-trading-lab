from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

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


def _exit_signal(
    *,
    signal_id: str,
    target_notional_micros: int | None = None,
    quantity_micros: int | None = None,
    target_weight_bps: int | None = None,
) -> object:
    return _signal(
        side=SignalSide.SELL,
        signal_id=signal_id,
        target_notional_micros=target_notional_micros,
        quantity_micros=quantity_micros,
        target_weight_bps=target_weight_bps,
    )


@pytest.mark.parametrize(
    "quote",
    (
        _quote(),
        _quote(quote_ts_us=NOW_US - (60 * MICRO + 1)),
        None,
        _quote(quote_ts_us=NOW_US + MAX_FUTURE_SKEW_US + 1),
    ),
)
@pytest.mark.parametrize(
    ("mode", "oversell_kwargs", "exit_kwargs"),
    (
        (
            "qty",
            {"quantity_micros": HELD_QTY + 1, "target_notional_micros": None},
            {"quantity_micros": HELD_QTY // 2, "target_notional_micros": None},
        ),
        (
            "notional",
            {"target_notional_micros": 20_000 * MICRO},
            {"target_notional_micros": 4_000 * MICRO},
        ),
        (
            "weight",
            {"target_weight_bps": 2_000, "target_notional_micros": None},
            {"target_weight_bps": 400, "target_notional_micros": None},
        ),
    ),
)
def test_oversell_rejected_and_valid_exit_approved_in_all_sizing_modes(
    mode: str,
    oversell_kwargs: dict[str, int | None],
    exit_kwargs: dict[str, int | None],
    quote: object,
) -> None:
    oversell_layer = DeterministicRiskLayer()
    oversell = oversell_layer.evaluate(
        _exit_signal(signal_id=f"oversell-{mode}", **oversell_kwargs),
        _long_state(),
        quote,
        now_ts_us=NOW_US,
    )
    assert oversell.status is RiskStatus.REJECTED
    assert oversell.approved is False

    exit_layer = DeterministicRiskLayer()
    approved = exit_layer.evaluate(
        _exit_signal(signal_id=f"exit-{mode}", **exit_kwargs),
        _long_state(),
        quote,
        now_ts_us=NOW_US,
    )
    assert approved.status is RiskStatus.APPROVED
    full = DeterministicRiskLayer().evaluate(
        _exit_signal(
            signal_id=f"full-{mode}",
            target_notional_micros=HELD_NOTIONAL,
        ),
        _long_state(),
        quote,
        now_ts_us=NOW_US,
    )
    assert full.status is RiskStatus.APPROVED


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


def test_unknown_qty_derives_held_qty_from_fresh_quote_rounding_down() -> None:
    layer = DeterministicRiskLayer()
    price = 3 * MICRO
    notional = 10 * MICRO
    derived_qty = (notional * MICRO) // price
    assert derived_qty == 3_333_333
    state = _state(positions={"AAPL": notional})
    quote = _quote(price_micros=price)
    approved = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="derived-partial",
            quantity_micros=derived_qty,
            target_notional_micros=None,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert approved.status is RiskStatus.APPROVED
    assert approved.approved_quantity_micros == derived_qty
    oversell = DeterministicRiskLayer().evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="derived-oversell",
            quantity_micros=derived_qty + 1,
            target_notional_micros=None,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert oversell.status is RiskStatus.REJECTED
    assert oversell.approved is False


@pytest.mark.parametrize(
    "quote",
    (
        None,
        _quote(quote_ts_us=NOW_US - (60 * MICRO + 1)),
        _quote(quote_ts_us=NOW_US + MAX_FUTURE_SKEW_US + 1),
    ),
)
def test_unknown_qty_with_unusable_quote_is_rejected(quote: object) -> None:
    layer = DeterministicRiskLayer()
    verdict = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="unknown-qty-unusable",
            quantity_micros=HELD_QTY // 2,
            target_notional_micros=None,
        ),
        _state(positions={"AAPL": HELD_NOTIONAL}),
        quote,
        now_ts_us=NOW_US,
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.approved is False
