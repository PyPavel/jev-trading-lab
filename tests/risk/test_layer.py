from __future__ import annotations

import ast
from pathlib import Path

import pytest

from jev_trading_lab.risk import (
    MICRO,
    DeterministicRiskLayer,
    PortfolioRiskState,
    QuoteSnapshot,
    RiskConfig,
    RiskRejectionReason,
    RiskStatus,
    Signal,
    SignalSide,
    derive_client_order_id,
)

ROOT = Path(__file__).resolve().parents[2]
RISK_DIR = ROOT / "src/jev_trading_lab/risk"

NOW_US = 1_760_000_000_000_000
EQUITY_100K = 100_000 * MICRO
PRICE_100 = 100 * MICRO


def _state(
    *,
    equity_micros: int = EQUITY_100K,
    peak_equity_micros: int | None = None,
    day_start_equity_micros: int | None = None,
    positions: dict[str, int] | None = None,
    quantities: dict[str, int] | None = None,
) -> PortfolioRiskState:
    return PortfolioRiskState(
        equity_micros=equity_micros,
        peak_equity_micros=(
            equity_micros if peak_equity_micros is None else peak_equity_micros
        ),
        day_start_equity_micros=(
            equity_micros
            if day_start_equity_micros is None
            else day_start_equity_micros
        ),
        positions_notional_micros={} if positions is None else positions,
        positions_quantity_micros={} if quantities is None else quantities,
    )


def _quote(
    symbol: str = "AAPL",
    *,
    price_micros: int = PRICE_100,
    quote_ts_us: int = NOW_US,
) -> QuoteSnapshot:
    return QuoteSnapshot(
        symbol=symbol,
        price_micros=price_micros,
        quote_ts_us=quote_ts_us,
        source="test_feed",
    )


def _signal(
    *,
    symbol: str = "AAPL",
    side: SignalSide = SignalSide.BUY,
    signal_id: str = "sig-001",
    asof_ts_us: int = NOW_US,
    strategy_id: str = "strat-1",
    target_notional_micros: int | None = None,
    quantity_micros: int | None = None,
    target_weight_bps: int | None = None,
) -> Signal:
    return Signal(
        symbol=symbol,
        side=side,
        asof_ts_us=asof_ts_us,
        strategy_id=strategy_id,
        signal_id=signal_id,
        target_notional_micros=target_notional_micros,
        quantity_micros=quantity_micros,
        target_weight_bps=target_weight_bps,
    )


# ---------------------------------------------------------------------------
# Max position size boundary tests (<= 10% equity per ticker)
# ---------------------------------------------------------------------------


def test_max_position_size_exact_boundary_passes_and_plus_one_micro_fails() -> None:
    layer = DeterministicRiskLayer()
    state = _state(equity_micros=EQUITY_100K)
    quote = _quote("AAPL", price_micros=PRICE_100)

    exact_10pct = 10_000 * MICRO  # exactly 10% of $100,000
    v_pass = layer.evaluate(
        _signal(signal_id="pos-exact", target_notional_micros=exact_10pct),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_pass.status is RiskStatus.APPROVED
    assert v_pass.approved is True
    assert v_pass.reasons == ()
    assert v_pass.approved_notional_micros == exact_10pct
    assert v_pass.approved_quantity_micros == 100 * MICRO
    assert type(v_pass.approved_notional_micros) is int
    assert type(v_pass.approved_quantity_micros) is int

    v_fail = layer.evaluate(
        _signal(signal_id="pos-over", target_notional_micros=exact_10pct + 1),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_fail.status is RiskStatus.REJECTED
    assert v_fail.approved is False
    assert v_fail.reasons == (RiskRejectionReason.MAX_POSITION_SIZE,)
    assert v_fail.approved_notional_micros == 0
    assert v_fail.approved_quantity_micros == 0


def test_max_position_size_additive_with_existing_position() -> None:
    layer = DeterministicRiskLayer()
    state = _state(
        equity_micros=EQUITY_100K,
        positions={"AAPL": 6_000 * MICRO},
    )
    quote = _quote("AAPL", price_micros=PRICE_100)

    # 6k + 4k = 10k (exact 10%) -> PASS
    v_pass = layer.evaluate(
        _signal(signal_id="add-ok", target_notional_micros=4_000 * MICRO),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_pass.status is RiskStatus.APPROVED

    # 6k + 4k + 1 micro -> FAIL
    v_fail = layer.evaluate(
        _signal(signal_id="add-over", target_notional_micros=4_000 * MICRO + 1),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_fail.status is RiskStatus.REJECTED
    assert v_fail.reasons == (RiskRejectionReason.MAX_POSITION_SIZE,)


def test_max_position_size_exact_for_quantity_and_weight_modes() -> None:
    layer = DeterministicRiskLayer()
    state = _state(equity_micros=EQUITY_100K)
    quote = _quote("AAPL", price_micros=PRICE_100)

    # Quantity mode: 100 shares @ $100 = $10,000 exact -> PASS; +1 micro-share -> FAIL
    v_qty_ok = layer.evaluate(
        _signal(signal_id="qty-ok", quantity_micros=100 * MICRO),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_qty_ok.status is RiskStatus.APPROVED
    assert v_qty_ok.approved_quantity_micros == 100 * MICRO
    assert v_qty_ok.approved_notional_micros == 10_000 * MICRO

    v_qty_over = layer.evaluate(
        _signal(signal_id="qty-over", quantity_micros=100 * MICRO + 1),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_qty_over.status is RiskStatus.REJECTED
    assert v_qty_over.reasons == (RiskRejectionReason.MAX_POSITION_SIZE,)

    # Weight mode: 1000 bps -> PASS; 1001 bps -> FAIL (even on tiny equity!)
    tiny_state = _state(equity_micros=100 * MICRO)  # $100
    v_wt_ok = layer.evaluate(
        _signal(signal_id="wt-ok", target_weight_bps=1_000),
        tiny_state,
        _quote("AAPL", price_micros=1 * MICRO),
        now_ts_us=NOW_US,
    )
    assert v_wt_ok.status is RiskStatus.APPROVED

    v_wt_over = layer.evaluate(
        _signal(signal_id="wt-over", target_weight_bps=1_001),
        tiny_state,
        _quote("AAPL", price_micros=1 * MICRO),
        now_ts_us=NOW_US,
    )
    assert v_wt_over.status is RiskStatus.REJECTED
    assert v_wt_over.reasons == (RiskRejectionReason.MAX_POSITION_SIZE,)


# ---------------------------------------------------------------------------
# Max gross exposure boundary tests (<= 100% equity default)
# ---------------------------------------------------------------------------


def test_max_gross_exposure_exact_boundary_passes_and_plus_one_micro_fails() -> None:
    layer = DeterministicRiskLayer()
    existing = {f"SYM{i}": 10_000 * MICRO for i in range(9)}  # $90,000 gross
    state = _state(equity_micros=EQUITY_100K, positions=existing)
    quote = _quote("NVDA", price_micros=PRICE_100)

    # $90k + $10k = $100k (exact 100% gross, and NVDA = 10% <= 10%) -> PASS
    v_pass = layer.evaluate(
        _signal(
            symbol="NVDA",
            signal_id="gross-exact",
            target_notional_micros=10_000 * MICRO,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_pass.status is RiskStatus.APPROVED

    # Existing $90k + 1 micro, adding $10k -> NVDA is 10% (passes position cap)
    # but gross is $100k + 1 micro (fails gross exposure cap)
    existing_plus_1 = {**existing, "SYM0": 10_000 * MICRO + 1}
    state_over = _state(equity_micros=EQUITY_100K, positions=existing_plus_1)
    v_fail = layer.evaluate(
        _signal(
            symbol="NVDA", signal_id="gross-over", target_notional_micros=10_000 * MICRO
        ),
        state_over,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_fail.status is RiskStatus.REJECTED
    assert v_fail.reasons == (RiskRejectionReason.MAX_GROSS_EXPOSURE,)


def test_max_gross_exposure_counts_absolute_value_of_short_positions() -> None:
    layer = DeterministicRiskLayer(
        RiskConfig(max_position_bps=5_000, max_gross_exposure_bps=10_000)
    )
    # Long $50k + Short $45k = $95k gross
    state = _state(
        equity_micros=EQUITY_100K,
        positions={"AAPL": 50_000 * MICRO, "MSFT": -45_000 * MICRO},
    )
    quote = _quote("NVDA", price_micros=PRICE_100)

    v_ok = layer.evaluate(
        _signal(
            symbol="NVDA",
            signal_id="gross-abs-ok",
            target_notional_micros=5_000 * MICRO,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_ok.status is RiskStatus.APPROVED

    v_fail = layer.evaluate(
        _signal(
            symbol="NVDA",
            signal_id="gross-abs-over",
            target_notional_micros=5_000 * MICRO + 1,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_fail.status is RiskStatus.REJECTED
    assert v_fail.reasons == (RiskRejectionReason.MAX_GROSS_EXPOSURE,)


# ---------------------------------------------------------------------------
# Daily loss limit boundary tests (-2% / day)
# ---------------------------------------------------------------------------


def test_daily_loss_limit_exact_2pct_blocks_and_1_9999pct_passes() -> None:
    layer = DeterministicRiskLayer()
    quote = _quote("AAPL", price_micros=PRICE_100)

    # -1.9999% daily loss: $98,000.10 on $100,000 day-start -> PASS
    state_under = _state(
        equity_micros=98_000_100_000,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=EQUITY_100K,
    )
    v_under = layer.evaluate(
        _signal(signal_id="dl-under", target_notional_micros=5_000 * MICRO),
        state_under,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_under.status is RiskStatus.APPROVED

    # -2% + 1 micro ($98,000.000001) -> PASS
    state_one_micro_safe = _state(
        equity_micros=98_000 * MICRO + 1,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=EQUITY_100K,
    )
    v_safe = layer.evaluate(
        _signal(signal_id="dl-safe", target_notional_micros=5_000 * MICRO),
        state_one_micro_safe,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_safe.status is RiskStatus.APPROVED

    # Exact -2% daily loss ($98,000.00) -> REJECTED with DAILY_LOSS_LIMIT
    state_breach = _state(
        equity_micros=98_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=EQUITY_100K,
    )
    v_breach = layer.evaluate(
        _signal(signal_id="dl-breach", target_notional_micros=5_000 * MICRO),
        state_breach,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_breach.status is RiskStatus.REJECTED
    assert v_breach.reasons == (RiskRejectionReason.DAILY_LOSS_LIMIT,)
    assert layer.is_halted is False


def test_daily_loss_limit_allows_risk_reducing_exit() -> None:
    layer = DeterministicRiskLayer()
    state = _state(
        equity_micros=97_000 * MICRO,  # -3% daily loss
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=EQUITY_100K,
        positions={"AAPL": 8_000 * MICRO},
    )
    quote = _quote("AAPL", price_micros=PRICE_100)

    v_exit = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="dl-exit",
            target_notional_micros=8_000 * MICRO,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_exit.status is RiskStatus.APPROVED
    assert v_exit.approved_notional_micros == 8_000 * MICRO


# ---------------------------------------------------------------------------
# Drawdown HALT boundary, latching, exit allowance, and operator reset tests
# ---------------------------------------------------------------------------


def test_drawdown_halt_boundary_exact_10pct_triggers_and_9_9999pct_does_not() -> None:
    layer = DeterministicRiskLayer()
    quote = _quote("AAPL", price_micros=PRICE_100)

    # -9.9999% drawdown (day_start == current equity so daily loss is 0) -> PASS
    state_under = _state(
        equity_micros=90_000_100_000,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000_100_000,
    )
    v_under = layer.evaluate(
        _signal(signal_id="dd-under", target_notional_micros=5_000 * MICRO),
        state_under,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_under.status is RiskStatus.APPROVED
    assert layer.is_halted is False

    # -10% + 1 micro ($90,000.000001) -> PASS
    state_one_micro_safe = _state(
        equity_micros=90_000 * MICRO + 1,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO + 1,
    )
    v_safe = layer.evaluate(
        _signal(signal_id="dd-safe", target_notional_micros=5_000 * MICRO),
        state_one_micro_safe,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_safe.status is RiskStatus.APPROVED
    assert layer.is_halted is False

    # Exact -10% drawdown ($90,000.00) -> HALTED!
    state_halt = _state(
        equity_micros=90_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO,
    )
    v_halt = layer.evaluate(
        _signal(signal_id="dd-halt", target_notional_micros=5_000 * MICRO),
        state_halt,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_halt.status is RiskStatus.HALTED
    assert v_halt.approved is False
    assert v_halt.reasons == (RiskRejectionReason.HALTED_DRAWDOWN,)
    assert layer.is_halted is True


def test_halt_latches_allows_exit_and_clears_on_operator_reset() -> None:
    layer = DeterministicRiskLayer()
    quote = _quote("AAPL", price_micros=PRICE_100)

    # 1. Equity drops -10% -> HALT triggered
    halted_state = _state(
        equity_micros=90_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO,
        positions={"AAPL": 10_000 * MICRO},  # Now 11.1% of $90k equity!
    )
    entry_sig = _signal(signal_id="entry-1", target_notional_micros=2_000 * MICRO)
    v1 = layer.evaluate(entry_sig, halted_state, quote, now_ts_us=NOW_US)
    assert v1.status is RiskStatus.HALTED
    assert RiskRejectionReason.HALTED_DRAWDOWN in v1.reasons
    assert layer.is_halted is True

    # 2. Equity recovers to $99,000 (-1% drawdown) -> STILL HALTED (latching!)
    recovered_state = _state(
        equity_micros=99_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=99_000 * MICRO,
        positions={"AAPL": 10_000 * MICRO},
    )
    v2 = layer.evaluate(
        _signal(
            symbol="MSFT",
            signal_id="entry-2",
            target_notional_micros=2_000 * MICRO,
        ),
        recovered_state,
        _quote("MSFT", price_micros=PRICE_100),
        now_ts_us=NOW_US,
    )
    assert v2.status is RiskStatus.HALTED
    assert v2.reasons == (RiskRejectionReason.HALTED_DRAWDOWN,)
    assert layer.is_halted is True

    # 3. Risk-reducing exit (even partial trim) is ALLOWED while HALTED
    v_partial_exit = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="exit-trim",
            target_notional_micros=1_000 * MICRO,
        ),
        halted_state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_partial_exit.status is RiskStatus.APPROVED
    assert v_partial_exit.approved_notional_micros == 1_000 * MICRO
    assert layer.is_halted is True

    # Over-selling beyond existing long is NOT risk-reducing and is blocked during HALT
    v_oversell = layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="exit-oversell",
            target_notional_micros=12_000 * MICRO,
        ),
        halted_state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_oversell.status is RiskStatus.HALTED
    assert RiskRejectionReason.HALTED_DRAWDOWN in v_oversell.reasons
    assert RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED in v_oversell.reasons

    # 4. Operator reset rejects blank reason
    with pytest.raises(ValueError):
        layer.reset_halt("   ")

    # 5. Explicit operator reset clears HALT and records audit history
    layer.reset_halt("post-incident review approved", reset_ts_us=NOW_US + 10)
    assert layer.is_halted is False
    assert [ev.action for ev in layer.halt_history] == [
        "HALT_TRIGGERED",
        "HALT_RESET",
    ]
    assert layer.halt_history[1].reason == "post-incident review approved"

    # 6. New entry succeeds on recovered equity (unapproved entry_sig still usable)
    v3 = layer.evaluate(
        entry_sig,
        _state(
            equity_micros=99_000 * MICRO,
            peak_equity_micros=EQUITY_100K,
            day_start_equity_micros=99_000 * MICRO,
        ),
        quote,
        now_ts_us=NOW_US + 10,
    )
    assert v3.status is RiskStatus.APPROVED
    assert v3.client_order_id == v1.client_order_id


def test_halt_latches_even_when_observed_during_hold_or_exit() -> None:
    layer = DeterministicRiskLayer()
    halted_state = _state(
        equity_micros=90_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO,
    )
    v_hold = layer.evaluate(
        _signal(side=SignalSide.HOLD, signal_id="hold-1"),
        halted_state,
        None,
        now_ts_us=NOW_US,
    )
    assert v_hold.status is RiskStatus.APPROVED
    assert v_hold.approved_quantity_micros == 0
    assert v_hold.approved_notional_micros == 0
    assert layer.is_halted is True

    # Next BUY on recovered equity is blocked by the latched HALT
    v_buy = layer.evaluate(
        _signal(signal_id="buy-after-hold", target_notional_micros=1_000 * MICRO),
        _state(equity_micros=98_000 * MICRO, peak_equity_micros=EQUITY_100K),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert v_buy.status is RiskStatus.HALTED


# ---------------------------------------------------------------------------
# Order-time stale-quote block tests (C4: 60s max age, fail-closed)
# ---------------------------------------------------------------------------


def test_stale_quote_c4_boundaries_missing_stale_future_and_invalid_price() -> None:
    layer = DeterministicRiskLayer()  # default max_quote_age_s=60, enforce=True
    state = _state()

    # Missing quote -> MISSING_QUOTE
    v_missing = layer.evaluate(
        _signal(signal_id="q-missing", target_notional_micros=5_000 * MICRO),
        state,
        None,
        now_ts_us=NOW_US,
    )
    assert v_missing.status is RiskStatus.REJECTED
    assert v_missing.reasons == (RiskRejectionReason.MISSING_QUOTE,)

    # Age == 0 -> APPROVED
    v_zero_age = layer.evaluate(
        _signal(signal_id="q-zero-age", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US),
        now_ts_us=NOW_US,
    )
    assert v_zero_age.status is RiskStatus.APPROVED

    # Age == exact 60s (60_000_000 us) -> APPROVED
    v_exact_60s = layer.evaluate(
        _signal(signal_id="q-60s", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US - 60 * MICRO),
        now_ts_us=NOW_US,
    )
    assert v_exact_60s.status is RiskStatus.APPROVED

    # Age == 60s + 1us (60_000_001 us) -> REJECTED (STALE_QUOTE)
    v_stale = layer.evaluate(
        _signal(signal_id="q-stale", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US - (60 * MICRO + 1)),
        now_ts_us=NOW_US,
    )
    assert v_stale.status is RiskStatus.REJECTED
    assert v_stale.reasons == (RiskRejectionReason.STALE_QUOTE,)

    # Future quote beyond the shared 2s skew -> FUTURE_QUOTE
    v_future = layer.evaluate(
        _signal(signal_id="q-future", target_notional_micros=5_000 * MICRO),
        state,
        _quote(quote_ts_us=NOW_US + 2_000_000 + 1),
        now_ts_us=NOW_US,
    )
    assert v_future.status is RiskStatus.REJECTED
    assert v_future.reasons == (RiskRejectionReason.FUTURE_QUOTE,)

    # Non-positive price (0 and negative) -> REJECTED (INVALID_QUOTE_PRICE)
    for bad_px in (0, -PRICE_100):
        v_bad_px = layer.evaluate(
            _signal(signal_id=f"q-px-{bad_px}", target_notional_micros=5_000 * MICRO),
            state,
            _quote(price_micros=bad_px, quote_ts_us=NOW_US),
            now_ts_us=NOW_US,
        )
        assert v_bad_px.status is RiskStatus.REJECTED
        assert v_bad_px.reasons == (RiskRejectionReason.INVALID_QUOTE_PRICE,)

    # Mismatched quote symbol -> REJECTED (QUOTE_SYMBOL_MISMATCH)
    v_mismatch = layer.evaluate(
        _signal(symbol="AAPL", signal_id="q-sym", target_notional_micros=5_000 * MICRO),
        state,
        _quote("MSFT", quote_ts_us=NOW_US),
        now_ts_us=NOW_US,
    )
    assert v_mismatch.status is RiskStatus.REJECTED
    assert v_mismatch.reasons == (RiskRejectionReason.QUOTE_SYMBOL_MISMATCH,)


def test_offline_mode_enforce_quote_freshness_false() -> None:
    layer = DeterministicRiskLayer(RiskConfig(enforce_quote_freshness=False))
    state = _state()

    # Notional-based signal passes without quote in offline mode
    v_notional = layer.evaluate(
        _signal(signal_id="off-notional", target_notional_micros=5_000 * MICRO),
        state,
        None,
        now_ts_us=NOW_US,
    )
    assert v_notional.status is RiskStatus.APPROVED
    assert v_notional.approved_notional_micros == 5_000 * MICRO
    assert v_notional.approved_quantity_micros == 0

    # Quantity-based signal STILL requires a valid quote price to value notional
    v_qty = layer.evaluate(
        _signal(signal_id="off-qty", quantity_micros=10 * MICRO),
        state,
        None,
        now_ts_us=NOW_US,
    )
    assert v_qty.status is RiskStatus.REJECTED
    assert v_qty.reasons == (RiskRejectionReason.MISSING_QUOTE,)


# ---------------------------------------------------------------------------
# Idempotency & duplicate signal tests
# ---------------------------------------------------------------------------


def test_idempotent_client_order_id_and_duplicate_signal_rejection() -> None:
    layer = DeterministicRiskLayer()
    state = _state()
    quote = _quote()

    sig1 = _signal(signal_id="dup-1", target_notional_micros=5_000 * MICRO)
    sig1_copy = _signal(signal_id="dup-1", target_notional_micros=5_000 * MICRO)

    expected_coid = derive_client_order_id(sig1)
    assert derive_client_order_id(sig1_copy) == expected_coid

    v1 = layer.evaluate(sig1, state, quote, now_ts_us=NOW_US)
    assert v1.status is RiskStatus.APPROVED
    assert v1.client_order_id == expected_coid
    assert layer.has_approved_client_order_id(expected_coid) is True

    # Re-submitting identical signal MUST NOT produce a duplicate approved order
    v2 = layer.evaluate(sig1_copy, state, quote, now_ts_us=NOW_US)
    assert v2.status is RiskStatus.REJECTED
    assert v2.approved is False
    assert v2.reasons == (RiskRejectionReason.DUPLICATE_SIGNAL,)
    assert v2.client_order_id == expected_coid
    assert v2.approved_notional_micros == 0
    assert v2.approved_quantity_micros == 0

    # Different signal_id is approved with a distinct client_order_id
    sig2 = _signal(signal_id="dup-2", target_notional_micros=5_000 * MICRO)
    v3 = layer.evaluate(sig2, state, quote, now_ts_us=NOW_US)
    assert v3.status is RiskStatus.APPROVED
    assert v3.client_order_id != expected_coid


# ---------------------------------------------------------------------------
# Non-positive equity & short-selling guard tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_equity", [0, -1_000 * MICRO])
def test_non_positive_equity_rejected_fail_closed(bad_equity: int) -> None:
    layer = DeterministicRiskLayer()
    state = PortfolioRiskState(
        equity_micros=bad_equity,
        peak_equity_micros=0,
        day_start_equity_micros=0,
    )
    v = layer.evaluate(
        _signal(signal_id=f"eq-{bad_equity}", target_notional_micros=1_000 * MICRO),
        state,
        _quote(),
        now_ts_us=NOW_US,
    )
    assert v.status is RiskStatus.REJECTED
    assert RiskRejectionReason.NON_POSITIVE_EQUITY in v.reasons


def test_short_selling_blocked_by_default_and_allowed_when_configured() -> None:
    quote = _quote()
    state = _state()

    default_layer = DeterministicRiskLayer()
    v_blocked = default_layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="short-1",
            target_notional_micros=5_000 * MICRO,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_blocked.status is RiskStatus.REJECTED
    assert v_blocked.reasons == (RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED,)

    short_layer = DeterministicRiskLayer(RiskConfig(allow_shorting=True))
    v_ok = short_layer.evaluate(
        _signal(
            side=SignalSide.SELL,
            signal_id="short-2",
            target_notional_micros=5_000 * MICRO,
        ),
        state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_ok.status is RiskStatus.APPROVED


def test_zero_approved_quantity_rejected_for_tiny_notional() -> None:
    layer = DeterministicRiskLayer()
    # Price = $10,000, target notional = 1 micro-dollar -> floor qty = 0 micro-shares
    v = layer.evaluate(
        _signal(signal_id="tiny-1", target_notional_micros=1),
        _state(),
        _quote(price_micros=10_000 * MICRO),
        now_ts_us=NOW_US,
    )
    assert v.status is RiskStatus.REJECTED
    assert v.reasons == (RiskRejectionReason.ZERO_APPROVED_QUANTITY,)


def test_reset_halt_while_still_in_drawdown_relatches_immediately() -> None:
    layer = DeterministicRiskLayer()
    halted_state = _state(
        equity_micros=90_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO,
    )
    v1 = layer.evaluate(
        _signal(signal_id="relatch-1", target_notional_micros=1_000 * MICRO),
        halted_state,
        _quote(),
        now_ts_us=NOW_US,
    )
    assert v1.status is RiskStatus.HALTED
    layer.reset_halt("premature reset", reset_ts_us=NOW_US + 1)
    assert layer.is_halted is False

    # Evaluating again while still at -10% drawdown immediately re-latches HALT
    v2 = layer.evaluate(
        _signal(signal_id="relatch-2", target_notional_micros=1_000 * MICRO),
        halted_state,
        _quote(),
        now_ts_us=NOW_US + 2,
    )
    assert v2.status is RiskStatus.HALTED
    assert layer.is_halted is True
    assert [ev.action for ev in layer.halt_history] == [
        "HALT_TRIGGERED",
        "HALT_RESET",
        "HALT_TRIGGERED",
    ]


def test_short_cover_buy_is_risk_reducing_during_halt_and_default_now_ts() -> None:
    layer = DeterministicRiskLayer()
    halted_state = _state(
        equity_micros=90_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO,
        positions={"AAPL": -5_000 * MICRO},
    )
    # Default now_ts_us omitted -> uses signal.asof_ts_us
    v_cover = layer.evaluate(
        _signal(
            side=SignalSide.BUY,
            signal_id="cover-1",
            target_notional_micros=5_000 * MICRO,
        ),
        halted_state,
        _quote(quote_ts_us=NOW_US),
    )
    assert v_cover.status is RiskStatus.APPROVED
    assert v_cover.asof_ts_us == NOW_US
    assert layer.is_halted is True


def test_exact_integer_cross_multiplication_on_prime_equity() -> None:
    layer = DeterministicRiskLayer(RiskConfig(max_position_bps=1_000))
    # Equity = 100_000_009 micros ($100.000009); 10% exact = 10_000_000.9 micros
    # So 10_000_000 passes (10_000_000 * 10_000 = 100_000_000_000 <= 100_000_009_000),
    # while 10_000_001 fails (10_000_001 * 10_000 = 100_000_010_000 > 100_000_009_000).
    prime_state = _state(equity_micros=100_000_009)
    quote = _quote("AAPL", price_micros=1 * MICRO)

    v_ok = layer.evaluate(
        _signal(signal_id="prime-ok", target_notional_micros=10_000_000),
        prime_state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_ok.status is RiskStatus.APPROVED

    v_fail = layer.evaluate(
        _signal(signal_id="prime-fail", target_notional_micros=10_000_001),
        prime_state,
        quote,
        now_ts_us=NOW_US,
    )
    assert v_fail.status is RiskStatus.REJECTED
    assert v_fail.reasons == (RiskRejectionReason.MAX_POSITION_SIZE,)


# ---------------------------------------------------------------------------
# Architecture & strict integer math boundary tests
# ---------------------------------------------------------------------------


def test_risk_package_has_zero_broker_llm_network_or_wall_clock_imports() -> None:
    py_files = sorted(RISK_DIR.rglob("*.py"))
    assert py_files, "expected Python files under src/jev_trading_lab/risk/"

    forbidden_modules = (
        "openai",
        "anthropic",
        "httpx",
        "requests",
        "urllib",
        "aiohttp",
        "alpaca",
        "ib_insync",
        "ccxt",
        "py_clob_client",
        "jev_trading_lab.llm",
        "jev_trading_lab.stocks",
        "jev_trading_lab.polymarket",
        "jev_trading_lab.broker",
        "jev_trading_lab.execution",
        "time",
    )

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for forbidden in forbidden_modules:
                        assert not (
                            alias.name == forbidden
                            or alias.name.startswith(f"{forbidden}.")
                        ), f"{path.name} imports forbidden module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for forbidden in forbidden_modules:
                    assert not (
                        module == forbidden or module.startswith(f"{forbidden}.")
                    ), f"{path.name} imports from forbidden module {module!r}"
            elif isinstance(node, ast.Attribute):
                # Never call datetime.now / datetime.utcnow inside risk layer
                assert node.attr not in {"now", "utcnow"}, (
                    f"{path.name} references wall-clock attribute .{node.attr}"
                )


def test_risk_package_uses_zero_floats_and_zero_true_division() -> None:
    py_files = sorted(RISK_DIR.rglob("*.py"))
    assert py_files

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant):
                assert type(node.value) is not float, (
                    f"{path.name} contains float literal {node.value!r}"
                )
            elif isinstance(node, ast.BinOp):
                assert not isinstance(node.op, ast.Div), (
                    f"{path.name} uses float true-division operator '/'"
                )
            elif isinstance(node, ast.Name):
                assert node.id != "float", f"{path.name} references builtin 'float'"
