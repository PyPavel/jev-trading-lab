"""Unit and property tests for PortfolioLedger (P2-2a + P2-2b + P2-2c)."""

from __future__ import annotations

import random
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jev_trading_lab.ledger import (
    MICRO,
    TWO_YEARS_US,
    Bar,
    ClosedTrade,
    ConservationError,
    CorporateAction,
    CostModel,
    DelistingAction,
    DelistingHaircutSensitivity,
    DividendAction,
    EndOfRunSummary,
    ExecutionConfig,
    Fill,
    ForcedLiquidationSensitivity,
    LedgerEvent,
    MarketBar,
    Order,
    OrderCancel,
    OrderReject,
    PendingDividend,
    PortfolioLedger,
    Position,
    SplitAction,
    UniverseSurvivorshipCheck,
    UnmodelledCorporateAction,
    ceil_div,
    round_half_to_even,
    validate_raw_bars,
    validate_universe_survivorship,
)

BASE_TS = 1_700_000_000_000_000
DAY_US = 86_400 * MICRO
SESSION_US = 23_400 * MICRO


class _IntSubclass(int):
    pass


def _make_bar(
    instrument_id: str,
    day: int,
    *,
    open_px: int,
    high_px: int | None = None,
    low_px: int | None = None,
    close_px: int,
    available_offset_us: int = 0,
    volume_units: int | None = 1_000 * MICRO,
) -> MarketBar:
    bar_open = BASE_TS + day * DAY_US
    bar_close = bar_open + SESSION_US
    hi = max(open_px, close_px) if high_px is None else high_px
    lo = min(open_px, close_px) if low_px is None else low_px
    return MarketBar(
        instrument_id=instrument_id,
        bar_ts_open=bar_open,
        bar_ts_close=bar_close,
        available_ts=bar_close + available_offset_us,
        open_micros=open_px,
        high_micros=hi,
        low_micros=lo,
        close_micros=close_px,
        volume_units=volume_units,
    )


def _make_order(
    client_order_id: str,
    instrument_id: str,
    side: str,
    qty_units: int,
    *,
    created_asof_ts: int,
    earliest_fill_bar_ts: int | None = None,
    signal_id: str = "sig-1",
) -> Order:
    fill_ts = (
        created_asof_ts + 1 if earliest_fill_bar_ts is None else earliest_fill_bar_ts
    )
    return Order(
        client_order_id=client_order_id,
        signal_id=signal_id,
        instrument_id=instrument_id,
        side=side,  # type: ignore[arg-type]
        qty_units=qty_units,
        order_type="MKT_NEXT_OPEN",
        created_asof_ts=created_asof_ts,
        earliest_fill_bar_ts=fill_ts,
    )


def _assert_exact_conservation(ledger: PortfolioLedger) -> None:
    snap = ledger.check_conservation()
    lhs = snap.cash_micros + snap.positions_value_micros - snap.initial_cash_micros
    rhs_net = (
        snap.realized_pnl_micros
        + snap.unrealized_pnl_micros
        + snap.dividends_total_micros
        - snap.llm_cost_total_micros
    )
    rhs_gross = (
        snap.gross_realized_pnl_micros
        + snap.gross_unrealized_pnl_micros
        + snap.dividends_total_micros
        - snap.fees_total_micros
        - snap.llm_cost_total_micros
    )
    assert lhs == rhs_net
    assert lhs == rhs_gross
    for pos in snap.positions:
        assert pos.qty_units > 0
        assert pos.cost_basis_micros >= pos.gross_cost_basis_micros


# ---------------------------------------------------------------------------
# T2: No look-ahead / next-open fills & timestamp monotonicity
# ---------------------------------------------------------------------------


def test_t2_next_bar_open_fill_and_no_same_bar_fill() -> None:
    ledger = PortfolioLedger(initial_cash_micros=100_000 * MICRO)
    bar_t = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=105 * MICRO)
    bar_t1 = _make_bar("AAPL", day=1, open_px=110 * MICRO, close_px=112 * MICRO)

    res0 = ledger.on_bar(bar_t, asof_ts=bar_t.bar_ts_close)
    assert res0.fills == ()
    assert res0.rejects == ()
    assert ledger.asof_ts == bar_t.bar_ts_close

    # Decision at bar t close cannot create an order eligible at or before bar t close
    with pytest.raises(ValueError, match="strictly greater"):
        Order(
            client_order_id="ord-same-bar",
            signal_id="sig-0",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar_t.bar_ts_close,
            earliest_fill_bar_ts=bar_t.bar_ts_close,
        )
    with pytest.raises(ValueError, match="strictly greater"):
        Order(
            client_order_id="ord-past-bar",
            signal_id="sig-0",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar_t.bar_ts_close,
            earliest_fill_bar_ts=bar_t.bar_ts_open,
        )

    order = _make_order(
        "ord-1",
        "AAPL",
        "BUY",
        10 * MICRO,
        created_asof_ts=bar_t.bar_ts_close,
        earliest_fill_bar_ts=bar_t1.bar_ts_open,
    )
    ledger.submit_order(order)
    assert ledger.open_orders == (order,)
    assert ledger.fills == ()

    # Bar t+1 executes at open(t+1), strictly after decision asof_ts
    res1 = ledger.on_bar(bar_t1, asof_ts=bar_t1.bar_ts_close)
    assert len(res1.fills) == 1
    fill = res1.fills[0]
    assert fill.bar_ts == bar_t1.bar_ts_open
    assert fill.bar_ts > order.created_asof_ts
    assert fill.ref_px_micros == bar_t1.open_micros
    assert fill.px_micros == 110 * MICRO
    assert fill.px_micros != bar_t.close_micros
    assert fill.notional_micros == 1_100 * MICRO
    assert fill.partial is False
    assert fill.liquidity == "taker"
    assert ledger.open_orders == ()
    assert ledger.last_mark_micros["AAPL"] == bar_t1.close_micros
    assert ledger.unrealized_pnl_micros == 20 * MICRO  # 10 * ($112 - $110)
    _assert_exact_conservation(ledger)


def test_t2_order_waits_for_earliest_fill_bar_ts() -> None:
    ledger = PortfolioLedger(initial_cash_micros=50_000 * MICRO)
    bar0 = _make_bar("MSFT", day=0, open_px=200 * MICRO, close_px=202 * MICRO)
    bar1 = _make_bar("MSFT", day=1, open_px=205 * MICRO, close_px=206 * MICRO)
    bar2 = _make_bar("MSFT", day=2, open_px=210 * MICRO, close_px=215 * MICRO)

    ledger.on_bar(bar0)
    order = _make_order(
        "ord-delayed",
        "MSFT",
        "BUY",
        5 * MICRO,
        created_asof_ts=bar0.bar_ts_close,
        earliest_fill_bar_ts=bar2.bar_ts_open,
    )
    ledger.submit_order(order)

    res1 = ledger.on_bar(bar1)
    assert res1.fills == ()
    assert ledger.open_orders == (order,)

    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert res2.fills[0].bar_ts == bar2.bar_ts_open
    assert res2.fills[0].ref_px_micros == bar2.open_micros
    assert ledger.open_orders == ()
    _assert_exact_conservation(ledger)


def test_t2_rejects_future_out_of_order_and_duplicate_bars() -> None:
    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=101 * MICRO)
    bar1 = _make_bar("AAPL", day=1, open_px=102 * MICRO, close_px=103 * MICRO)

    # Future bar: available_ts > asof_ts
    with pytest.raises(ValueError, match="future bar"):
        ledger.on_bar(bar0, asof_ts=bar0.available_ts - 1)

    ledger.on_bar(bar0, asof_ts=bar0.available_ts)

    # Duplicate bar for same instrument
    with pytest.raises(ValueError, match="out-of-order or duplicate"):
        ledger.on_bar(bar0, asof_ts=bar0.available_ts + 1)

    # Backwards asof_ts on a non-future bar (another instrument after asof moved on)
    ledger_back = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    ledger_back.on_bar(bar0, asof_ts=bar0.available_ts + 100)
    bar_msft0 = _make_bar("MSFT", day=0, open_px=200 * MICRO, close_px=201 * MICRO)
    with pytest.raises(ValueError, match="monotonically non-decreasing"):
        ledger_back.on_bar(bar_msft0, asof_ts=bar0.available_ts)

    ledger.on_bar(bar1, asof_ts=bar1.available_ts)

    # Out-of-order bar_ts_open for same instrument even with future asof_ts
    bar_past = _make_bar("AAPL", day=0, open_px=99 * MICRO, close_px=100 * MICRO)
    with pytest.raises(ValueError, match="out-of-order or duplicate"):
        ledger.on_bar(bar_past, asof_ts=bar1.available_ts + 10)

    # Backwards order created_asof_ts
    with pytest.raises(ValueError, match="backwards"):
        ledger.submit_order(
            _make_order(
                "ord-past",
                "AAPL",
                "BUY",
                1 * MICRO,
                created_asof_ts=bar0.available_ts,
                earliest_fill_bar_ts=bar1.bar_ts_open + DAY_US,
            )
        )


def test_process_bars_batch_validation_is_atomic_fail_closed() -> None:
    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    bar_a = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=101 * MICRO)
    bar_b_future = _make_bar(
        "MSFT",
        day=0,
        open_px=200 * MICRO,
        close_px=201 * MICRO,
        available_offset_us=500,
    )

    with pytest.raises(ValueError, match="future bar"):
        ledger.process_bars([bar_a, bar_b_future], asof_ts=bar_a.available_ts)

    # State untouched despite bar_a being valid
    assert ledger.asof_ts is None
    assert ledger.event_seq == 0
    assert ledger.events == ()
    assert ledger.last_mark_micros == {}

    # Duplicate instrument in same batch rejected atomically
    bar_a_dup = _make_bar("AAPL", day=1, open_px=102 * MICRO, close_px=103 * MICRO)
    with pytest.raises(ValueError, match="duplicate instrument_id"):
        ledger.process_bars([bar_a, bar_a_dup], asof_ts=bar_a_dup.available_ts)
    assert ledger.event_seq == 0


# ---------------------------------------------------------------------------
# T5: Fees on/off exact delta, slippage on/off exact delta, zero-cost hand calc
# ---------------------------------------------------------------------------


def _run_reference_sequence(cost_model: CostModel) -> PortfolioLedger:
    ledger = PortfolioLedger(
        initial_cash_micros=100_000 * MICRO,
        cost_model=cost_model,
    )
    bars_by_day = [
        [
            _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=102 * MICRO),
            _make_bar("MSFT", day=0, open_px=200 * MICRO, close_px=198 * MICRO),
        ],
        [
            _make_bar("AAPL", day=1, open_px=104 * MICRO, close_px=106 * MICRO),
            _make_bar("MSFT", day=1, open_px=195 * MICRO, close_px=205 * MICRO),
        ],
        [
            _make_bar("AAPL", day=2, open_px=110 * MICRO, close_px=108 * MICRO),
            _make_bar("MSFT", day=2, open_px=210 * MICRO, close_px=212 * MICRO),
        ],
        [
            _make_bar("AAPL", day=3, open_px=107 * MICRO, close_px=115 * MICRO),
            _make_bar("MSFT", day=3, open_px=215 * MICRO, close_px=220 * MICRO),
        ],
    ]

    # Day 0: observe bars, submit buys for Day 1 open
    ledger.process_bars(bars_by_day[0], asof_ts=bars_by_day[0][0].bar_ts_close)
    t0 = bars_by_day[0][0].bar_ts_close
    ledger.submit_order(
        _make_order("o1", "AAPL", "BUY", 50 * MICRO, created_asof_ts=t0)
    )
    ledger.submit_order(
        _make_order("o2", "MSFT", "BUY", 20 * MICRO, created_asof_ts=t0)
    )

    # Day 1: fills execute, submit partial sell on AAPL and add-on buy on MSFT
    ledger.process_bars(bars_by_day[1], asof_ts=bars_by_day[1][0].bar_ts_close)
    t1 = bars_by_day[1][0].bar_ts_close
    ledger.submit_order(
        _make_order("o3", "AAPL", "SELL", 20 * MICRO, created_asof_ts=t1)
    )
    ledger.submit_order(
        _make_order("o4", "MSFT", "BUY", 10 * MICRO, created_asof_ts=t1)
    )

    # Day 2: fills execute, submit full close on AAPL and partial sell on MSFT
    ledger.process_bars(bars_by_day[2], asof_ts=bars_by_day[2][0].bar_ts_close)
    t2 = bars_by_day[2][0].bar_ts_close
    ledger.submit_order(
        _make_order("o5", "AAPL", "SELL", 30 * MICRO, created_asof_ts=t2)
    )
    ledger.submit_order(
        _make_order("o6", "MSFT", "SELL", 15 * MICRO, created_asof_ts=t2)
    )

    # Day 3: fills execute and mark
    ledger.process_bars(bars_by_day[3], asof_ts=bars_by_day[3][0].bar_ts_close)
    _assert_exact_conservation(ledger)
    return ledger


def test_t5_fees_on_vs_off_exact_zero_tolerance_delta() -> None:
    fees_off = _run_reference_sequence(
        CostModel(
            cost_model_version="spread-only",
            half_spread_bps_ppm=300,
            slippage_bps_ppm=200,
        )
    )
    fees_on = _run_reference_sequence(
        CostModel(
            cost_model_version="spread-plus-fees",
            commission_per_order_micros=1_500_000,
            commission_per_unit_micros=5_000,
            commission_bps_ppm=150,
            half_spread_bps_ppm=300,
            slippage_bps_ppm=200,
            reg_fee_bps_ppm=28,
        )
    )

    assert fees_off.fees_total_micros == 0
    assert fees_on.fees_total_micros > 0
    assert fees_off.slippage_total_micros == fees_on.slippage_total_micros
    assert fees_off.cash_micros - fees_on.cash_micros == fees_on.fees_total_micros
    assert fees_off.equity_micros - fees_on.equity_micros == fees_on.fees_total_micros

    # Verify reg_fee applied only on SELL fills
    for fill in fees_on.fills:
        if fill.side == "BUY":
            assert fill.reg_fee_micros == 0
        else:
            assert fill.reg_fee_micros > 0


def test_t5_slippage_on_vs_off_exact_zero_tolerance_delta() -> None:
    slip_off = _run_reference_sequence(CostModel.zero("zero"))
    slip_on = _run_reference_sequence(
        CostModel(
            cost_model_version="slippage-only",
            half_spread_bps_ppm=500,  # 5 bps
            slippage_bps_ppm=400,  # 4 bps
        )
    )

    assert slip_off.slippage_total_micros == 0
    assert slip_on.slippage_total_micros > 0
    assert slip_off.fees_total_micros == 0
    assert slip_on.fees_total_micros == 0
    assert slip_off.cash_micros - slip_on.cash_micros == slip_on.slippage_total_micros
    assert (
        slip_off.equity_micros - slip_on.equity_micros == slip_on.slippage_total_micros
    )


def test_t5_zero_cost_matches_hand_calculation_exactly() -> None:
    ledger = _run_reference_sequence(CostModel.zero())

    # Hand calculation:
    # Initial cash: $100,000
    # Day 1 open:
    #   BUY 50 AAPL @ $104 = -$5,200
    #   BUY 20 MSFT @ $195 = -$3,900
    #   cash = $90,900
    # Day 2 open:
    #   SELL 20 AAPL @ $110 = +$2,200 (basis 20/50 * $5,200 = $2,080; pnl +$120)
    #   BUY 10 MSFT @ $210 = -$2,100 (MSFT: 30 shares, basis = $6,000)
    #   cash = $91,000
    # Day 3 open:
    #   SELL 30 AAPL @ $107 = +$3,210 (basis rem $3,120; pnl +$90 -> AAPL +$210)
    #   SELL 15 MSFT @ $215 = +$3,225 (basis 15/30 * $6,000 = $3,000; pnl +$225)
    #   cash = $97,435
    # End of Day 3 mark:
    #   AAPL flat (qty=0, basis=0)
    #   MSFT 15 shares @ $220 = $3,300 (basis = $3,000, unrealized = +$300)
    #   realized = $120 + $90 + $225 = $435
    #   equity = $97,435 + $3,300 = $100,735
    assert ledger.cash_micros == 97_435 * MICRO
    assert ledger.realized_pnl_micros == 435 * MICRO
    assert ledger.gross_realized_pnl_micros == 435 * MICRO
    assert ledger.unrealized_pnl_micros == 300 * MICRO
    assert ledger.gross_unrealized_pnl_micros == 300 * MICRO
    assert ledger.positions_value_micros == 3_300 * MICRO
    assert ledger.equity_micros == 100_735 * MICRO
    assert ledger.fees_total_micros == 0
    assert ledger.slippage_total_micros == 0
    assert "AAPL" not in ledger.positions
    assert ledger.get_position("AAPL") == Position("AAPL", 0, 0, 0)
    assert ledger.get_position("MSFT") == Position(
        "MSFT", 15 * MICRO, 3_000 * MICRO, 3_000 * MICRO
    )


# ---------------------------------------------------------------------------
# Round-up fees & adverse spread/slippage
# ---------------------------------------------------------------------------


def test_round_up_fees_and_adverse_pricing() -> None:
    cost_model = CostModel(
        cost_model_version="tiny-ceil",
        commission_per_order_micros=0,
        commission_per_unit_micros=1,  # 1 micro per whole share
        commission_bps_ppm=100,  # 1 bps = 100 ppm
        half_spread_bps_ppm=100,  # 1 bps
        slippage_bps_ppm=0,
        reg_fee_bps_ppm=100,  # 1 bps on sells
    )
    ledger = PortfolioLedger(initial_cash_micros=10 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("TINY", day=0, open_px=100, close_px=100)
    bar1 = _make_bar("TINY", day=1, open_px=1_000_001, close_px=1_000_001)
    bar2 = _make_bar("TINY", day=2, open_px=1_000_001, close_px=1_000_001)

    ledger.on_bar(bar0)
    # Fractional qty = 10_000 micro-shares (0.01 share)
    ledger.submit_order(
        _make_order("b1", "TINY", "BUY", 10_000, created_asof_ts=bar0.bar_ts_close)
    )
    res1 = ledger.on_bar(bar1)
    buy_fill = res1.fills[0]
    # ref_px=1_000_001; adverse=ceil(1_000_001*100/1e6)=ceil(100.0001)=101
    assert buy_fill.px_micros == 1_000_102
    # notional = round_half_to_even(10_000 * 1_000_102, 1_000_000) = 10_001
    assert buy_fill.notional_micros == 10_001
    # commission = ceil((1*10_000 + 100*10_001) / 1_000_000) = ceil(1.0101) = 2
    assert buy_fill.commission_micros == 2
    assert buy_fill.reg_fee_micros == 0

    ledger.submit_order(
        _make_order("s1", "TINY", "SELL", 10_000, created_asof_ts=bar1.bar_ts_close)
    )
    res2 = ledger.on_bar(bar2)
    sell_fill = res2.fills[0]
    # SELL adverse=ceil(1_000_001*100/1e6)=101 -> px=1_000_001-101=999_900
    assert sell_fill.px_micros == 999_900
    # notional = round_half_to_even(10_000 * 999_900, 1_000_000) = 9_999
    assert sell_fill.notional_micros == 9_999
    # commission = ceil((10_000 + 100*9_999) / 1_000_000) = ceil(1.0099) = 2
    assert sell_fill.commission_micros == 2
    # reg_fee = ceil(100 * 9_999 / 1_000_000) = ceil(0.9999) = 1
    assert sell_fill.reg_fee_micros == 1
    _assert_exact_conservation(ledger)


def test_sell_negative_adverse_price_rejected_fail_closed() -> None:
    zero_ledger = PortfolioLedger(
        initial_cash_micros=1_000 * MICRO,
        cost_model=CostModel(
            cost_model_version="extreme-slip",
            half_spread_bps_ppm=600_000,
            slippage_bps_ppm=500_000,  # 110% total adverse cost
        ),
    )
    bar0 = _make_bar("X", day=0, open_px=10 * MICRO, close_px=10 * MICRO)
    bar1 = _make_bar("X", day=1, open_px=10 * MICRO, close_px=10 * MICRO)
    bar2 = _make_bar("X", day=2, open_px=10 * MICRO, close_px=10 * MICRO)
    zero_ledger.on_bar(bar0)
    zero_ledger.submit_order(
        _make_order("b1", "X", "BUY", 1 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    res1 = zero_ledger.on_bar(bar1)
    assert len(res1.fills) == 1
    assert res1.fills[0].px_micros == 21 * MICRO  # 10 + 11

    zero_ledger.submit_order(
        _make_order("s1", "X", "SELL", 1 * MICRO, created_asof_ts=bar1.bar_ts_close)
    )
    res2 = zero_ledger.on_bar(bar2)
    assert res2.fills == ()
    assert len(res2.rejects) == 1
    assert res2.rejects[0].reason == "invalid_fill_price"
    assert zero_ledger.get_position("X").qty_units == 1 * MICRO
    _assert_exact_conservation(zero_ledger)


# ---------------------------------------------------------------------------
# Oversell & insufficient cash rejections (fail-closed)
# ---------------------------------------------------------------------------


def test_oversell_unheld_and_excess_qty_rejected_fail_closed() -> None:
    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=100 * MICRO)
    bar2 = _make_bar("AAPL", day=2, open_px=105 * MICRO, close_px=105 * MICRO)

    ledger.on_bar(bar0)
    # Attempt to sell unheld instrument
    ledger.submit_order(
        _make_order(
            "sell-unheld", "AAPL", "SELL", 1 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1)
    assert res1.fills == ()
    assert len(res1.rejects) == 1
    assert res1.rejects[0].reason == "insufficient_position"
    assert ledger.cash_micros == 10_000 * MICRO
    assert ledger.positions == {}
    assert ledger.open_orders == ()

    # Buy 5 shares, then attempt to sell 6 shares
    ledger.submit_order(
        _make_order(
            "buy-5", "AAPL", "BUY", 5 * MICRO, created_asof_ts=bar1.bar_ts_close
        )
    )
    ledger.submit_order(
        _make_order(
            "sell-6", "AAPL", "SELL", 6 * MICRO, created_asof_ts=bar1.bar_ts_close
        )
    )
    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert res2.fills[0].client_order_id == "buy-5"
    assert len(res2.rejects) == 1
    assert res2.rejects[0].client_order_id == "sell-6"
    assert res2.rejects[0].reason == "insufficient_position"
    assert ledger.get_position("AAPL").qty_units == 5 * MICRO
    assert ledger.cash_micros == (10_000 - 5 * 105) * MICRO
    assert any(
        e.event_type == "ORDER_REJECTED" and e.payload["client_order_id"] == "sell-6"
        for e in ledger.events
    )
    _assert_exact_conservation(ledger)


def test_insufficient_cash_including_fees_rejected_fail_closed() -> None:
    cost_model = CostModel(
        cost_model_version="fee-boundary",
        commission_per_order_micros=500_000,  # $0.50
    )
    # Exact cash for $1,000 notional, but NOT enough for $1,000 + $0.50 fee
    ledger = PortfolioLedger(initial_cash_micros=1_000 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=100 * MICRO)
    bar2 = _make_bar("AAPL", day=2, open_px=100 * MICRO, close_px=100 * MICRO)

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order(
            "too-much", "AAPL", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1)
    assert res1.fills == ()
    assert len(res1.rejects) == 1
    assert res1.rejects[0].reason == "insufficient_cash"
    assert ledger.cash_micros == 1_000 * MICRO
    assert ledger.fees_total_micros == 0
    assert ledger.positions == {}

    # Exact boundary: 9.995 @ $100 = $999.50 + $0.50 fee = $1,000 -> cash=0
    ledger.submit_order(
        _make_order(
            "exact-fit", "AAPL", "BUY", 9_995_000, created_asof_ts=bar1.bar_ts_close
        )
    )
    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert ledger.cash_micros == 0
    assert ledger.fees_total_micros == 500_000
    assert ledger.get_position("AAPL").cost_basis_micros == 1_000 * MICRO
    assert ledger.get_position("AAPL").gross_cost_basis_micros == 999_500_000
    _assert_exact_conservation(ledger)


def test_sell_rejected_if_exit_fees_would_push_cash_negative() -> None:
    cost_model = CostModel(
        cost_model_version="high-per-order",
        commission_per_order_micros=5 * MICRO,
    )
    # Start with $15: buy 1 share @ $10 + $5 fee -> cash = 0
    ledger = PortfolioLedger(initial_cash_micros=15 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("PENNY", day=0, open_px=10 * MICRO, close_px=10 * MICRO)
    bar1 = _make_bar("PENNY", day=1, open_px=10 * MICRO, close_px=10 * MICRO)
    bar2 = _make_bar("PENNY", day=2, open_px=2 * MICRO, close_px=2 * MICRO)

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order("b1", "PENNY", "BUY", 1 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)
    assert ledger.cash_micros == 0

    # Selling @ $2 with $5 fee would require -$3 net cash while cash == 0 -> rejected
    ledger.submit_order(
        _make_order("s1", "PENNY", "SELL", 1 * MICRO, created_asof_ts=bar1.bar_ts_close)
    )
    res2 = ledger.on_bar(bar2)
    assert res2.fills == ()
    assert len(res2.rejects) == 1
    assert res2.rejects[0].reason == "insufficient_cash"
    assert ledger.cash_micros == 0
    assert ledger.get_position("PENNY").qty_units == 1 * MICRO
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# Total-cost basis half-to-even + zero residual on close
# ---------------------------------------------------------------------------


def test_round_half_to_even_ties() -> None:
    assert round_half_to_even(1, 2) == 0
    assert round_half_to_even(3, 2) == 2
    assert round_half_to_even(5, 2) == 2
    assert round_half_to_even(7, 2) == 4
    assert round_half_to_even(-1, 2) == 0
    assert round_half_to_even(-3, 2) == -2
    assert round_half_to_even(-5, 2) == -2
    assert round_half_to_even(-7, 2) == -4


def test_ceil_div_exact() -> None:
    assert ceil_div(0, 1_000_000) == 0
    assert ceil_div(1, 1_000_000) == 1
    assert ceil_div(1_000_000, 1_000_000) == 1
    assert ceil_div(1_000_001, 1_000_000) == 2


def test_partial_sell_half_to_even_and_zero_residual_on_final_close() -> None:
    # Entry: 2 shares @ $1.000001 + $0.000001 fee -> gross=2_000_002, total=2_000_003
    # Sell 1 share (1/2 of position):
    #   removed_basis = round_half_to_even(2_000_003, 2) = 1_000_002
    #   remaining_basis = 1_000_001
    #   removed_gross = round_half_to_even(2_000_002, 2) = 1_000_001
    #   remaining_gross = 1_000_001
    # Sell 0.5 share (1/2 of remaining 1 share):
    #   removed_basis = round_half_to_even(1_000_001, 2) = 500_000 (tie to even)
    #   remaining_basis = 500_001
    # Final close of remaining 0.5 share:
    #   removes exact remaining 500_001 -> residual == 0!
    cost_model = CostModel(
        cost_model_version="tie-test",
        commission_per_order_micros=1,
    )
    ledger = PortfolioLedger(initial_cash_micros=100 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("T", day=0, open_px=1_000_001, close_px=1_000_001)
    bar1 = _make_bar("T", day=1, open_px=1_000_001, close_px=1_000_001)
    bar2 = _make_bar("T", day=2, open_px=1_200_000, close_px=1_200_000)
    bar3 = _make_bar("T", day=3, open_px=1_300_000, close_px=1_300_000)
    bar4 = _make_bar("T", day=4, open_px=1_400_000, close_px=1_400_000)

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order("buy", "T", "BUY", 2 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)
    pos1 = ledger.get_position("T")
    assert pos1 == Position("T", 2 * MICRO, 2_000_003, 2_000_002)

    ledger.submit_order(
        _make_order("s1", "T", "SELL", 1 * MICRO, created_asof_ts=bar1.bar_ts_close)
    )
    ledger.on_bar(bar2)
    pos2 = ledger.get_position("T")
    assert pos2 == Position("T", 1 * MICRO, 1_000_001, 1_000_001)
    assert ledger.realized_pnl_micros == 1_200_000 - 1_000_002 - 1

    ledger.submit_order(
        _make_order("s2", "T", "SELL", 500_000, created_asof_ts=bar2.bar_ts_close)
    )
    ledger.on_bar(bar3)
    pos3 = ledger.get_position("T")
    # 1_000_001 / 2 = 500_000.5 -> tie to even = 500_000 removed, 500_001 remaining
    assert pos3 == Position("T", 500_000, 500_001, 500_001)

    ledger.submit_order(
        _make_order("s3", "T", "SELL", 500_000, created_asof_ts=bar3.bar_ts_close)
    )
    ledger.on_bar(bar4)
    assert "T" not in ledger.positions
    assert ledger.get_position("T") == Position("T", 0, 0, 0)
    # Total realized PnL = total proceeds - total entry cost - total exit fees
    total_proceeds = 1_200_000 + 650_000 + 700_000
    assert ledger.realized_pnl_micros == total_proceeds - 2_000_003 - 3
    assert ledger.gross_realized_pnl_micros == total_proceeds - 2_000_002
    assert ledger.fees_total_micros == 4
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# LLM cost accounting
# ---------------------------------------------------------------------------


def test_record_llm_cost_separate_ledger_line_and_conserved() -> None:
    ledger = PortfolioLedger(initial_cash_micros=50_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    ledger.on_bar(bar0)

    ev = ledger.record_llm_cost(
        125_000,
        bar0.bar_ts_close,
        model="gpt-test-1",
        detail="signal generation",
    )
    assert ev.event_type == "LLM_COST"
    assert ev.instrument_id is None
    assert ev.payload["cost_micros"] == 125_000
    assert ledger.cash_micros == 50_000 * MICRO - 125_000
    assert ledger.llm_cost_total_micros == 125_000
    assert ledger.fees_total_micros == 0
    assert ledger.fills == ()
    assert ledger.realized_pnl_micros == 0
    assert ledger.unrealized_pnl_micros == 0
    _assert_exact_conservation(ledger)

    # Zero LLM cost allowed
    ledger.record_llm_cost(0, bar0.bar_ts_close)
    assert ledger.llm_cost_total_micros == 125_000
    _assert_exact_conservation(ledger)

    # Backwards timestamp rejected
    with pytest.raises(ValueError, match="backwards"):
        ledger.record_llm_cost(1, bar0.bar_ts_close - 1)


# ---------------------------------------------------------------------------
# Strict int-only / no float / no bool / no Decimal validation everywhere
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    (1.0, 0.5, Decimal("1"), True, False, _IntSubclass(1), "1", None),
)
def test_strict_int_rejects_non_builtin_int_inputs(bad_value: Any) -> None:
    with pytest.raises(TypeError):
        PortfolioLedger(initial_cash_micros=bad_value)
    with pytest.raises(TypeError):
        CostModel(commission_per_order_micros=bad_value)
    with pytest.raises(TypeError):
        CostModel(commission_per_unit_micros=bad_value)
    with pytest.raises(TypeError):
        CostModel(commission_bps_ppm=bad_value)
    with pytest.raises(TypeError):
        CostModel(half_spread_bps_ppm=bad_value)
    with pytest.raises(TypeError):
        CostModel(slippage_bps_ppm=bad_value)
    with pytest.raises(TypeError):
        CostModel(impact_coeff_ppm=bad_value)
    with pytest.raises(TypeError):
        CostModel(reg_fee_bps_ppm=bad_value)
    with pytest.raises(TypeError):
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + 10,
            available_ts=BASE_TS + 10,
            open_micros=bad_value,
            high_micros=100,
            low_micros=100,
            close_micros=100,
        )
    with pytest.raises(TypeError):
        Order(
            client_order_id="o1",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=bad_value,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
        )
    with pytest.raises(TypeError):
        Position("AAPL", bad_value, 0, 0)
    with pytest.raises(TypeError):
        ceil_div(bad_value, 10)
    with pytest.raises(TypeError):
        round_half_to_even(bad_value, 10)
    ledger = PortfolioLedger(initial_cash_micros=1_000)
    with pytest.raises(TypeError):
        ledger.record_llm_cost(bad_value, BASE_TS)


def test_negative_and_domain_invariants_rejected() -> None:
    with pytest.raises(ValueError):
        PortfolioLedger(initial_cash_micros=-1)
    with pytest.raises(ValueError):
        CostModel(commission_per_order_micros=-1)
    with pytest.raises(ValueError):
        CostModel(commission_bps_ppm=-1)
    with pytest.raises(ValueError):
        CostModel(reg_fee_bps_ppm=-1)
    with pytest.raises(ValueError):
        CostModel(rounding="floor")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + 10,
            available_ts=BASE_TS + 10,
            open_micros=0,
            high_micros=100,
            low_micros=100,
            close_micros=100,
        )
    with pytest.raises(ValueError):
        # low > open violates OHLC
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + 10,
            available_ts=BASE_TS + 10,
            open_micros=90,
            high_micros=110,
            low_micros=95,
            close_micros=100,
        )
    with pytest.raises(ValueError):
        # bar_ts_close < bar_ts_open
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS + 10,
            bar_ts_close=BASE_TS,
            available_ts=BASE_TS + 10,
            open_micros=100,
            high_micros=100,
            low_micros=100,
            close_micros=100,
        )
    with pytest.raises(ValueError):
        # available_ts < bar_ts_close (OHLC cannot be available before bar closes)
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + 10,
            available_ts=BASE_TS + 9,
            open_micros=100,
            high_micros=100,
            low_micros=100,
            close_micros=100,
        )
    with pytest.raises(ValueError):
        # negative volume
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + 10,
            available_ts=BASE_TS + 10,
            open_micros=100,
            high_micros=100,
            low_micros=100,
            close_micros=100,
            volume_units=-1,
        )
    with pytest.raises(ValueError):
        Position("AAPL", qty_units=0, cost_basis_micros=1, gross_cost_basis_micros=0)
    with pytest.raises(ValueError):
        Position("AAPL", qty_units=1, cost_basis_micros=10, gross_cost_basis_micros=20)
    with pytest.raises(ValueError):
        Order(
            client_order_id="o1",
            signal_id="s1",
            instrument_id="AAPL",
            side="SHORT",  # type: ignore[arg-type]
            qty_units=1,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
        )
    with pytest.raises(ValueError):
        Order(
            client_order_id="o1",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=0,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
        )
    with pytest.raises(ValueError):
        PortfolioLedger(1_000).record_llm_cost(-1, BASE_TS)
    with pytest.raises(ValueError):
        ceil_div(-1, 10)
    with pytest.raises(ValueError):
        ceil_div(1, 0)
    with pytest.raises(ValueError):
        round_half_to_even(1, 0)
    assert Bar is MarketBar


def test_duplicate_client_order_id_rejected_fail_closed() -> None:
    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    order = _make_order("dup-1", "AAPL", "BUY", 1 * MICRO, created_asof_ts=BASE_TS)
    ledger.submit_order(order)
    with pytest.raises(ValueError, match="duplicate client_order_id"):
        ledger.submit_order(order)


def test_fill_and_event_invariants_and_immutability() -> None:
    # BUY cannot have reg_fee > 0 or px < ref_px
    with pytest.raises(ValueError):
        Fill(
            fill_id="f1",
            client_order_id="o1",
            instrument_id="AAPL",
            side="BUY",
            bar_ts=BASE_TS,
            qty_units=MICRO,
            ref_px_micros=100 * MICRO,
            px_micros=99 * MICRO,
            notional_micros=99 * MICRO,
            commission_micros=0,
            reg_fee_micros=0,
            slippage_micros=0,
        )
    with pytest.raises(ValueError):
        Fill(
            fill_id="f1",
            client_order_id="o1",
            instrument_id="AAPL",
            side="BUY",
            bar_ts=BASE_TS,
            qty_units=MICRO,
            ref_px_micros=100 * MICRO,
            px_micros=100 * MICRO,
            notional_micros=100 * MICRO,
            commission_micros=0,
            reg_fee_micros=1,
            slippage_micros=0,
        )
    # LedgerEvent rejects floats in payload
    with pytest.raises(TypeError):
        LedgerEvent(
            event_seq=1,
            event_type="LLM_COST",
            asof_ts=BASE_TS,
            instrument_id=None,
            payload={"bad": 1.25},  # type: ignore[dict-item]
        )
    # Read-only proxies reject external mutation
    ledger = _run_reference_sequence(CostModel.zero())
    with pytest.raises(TypeError):
        ledger.positions["MSFT"] = Position("MSFT", 0, 0, 0)  # type: ignore[index]
    with pytest.raises(TypeError):
        ledger.last_mark_micros["MSFT"] = 0  # type: ignore[index]
    with pytest.raises(TypeError):
        ledger.events[0].payload["mutated"] = 1  # type: ignore[index]


def test_conservation_error_detects_corrupted_state() -> None:
    ledger = _run_reference_sequence(CostModel.zero())
    ledger._cash_micros += 1  # noqa: SLF001
    with pytest.raises(ConservationError, match="net conservation"):
        ledger.check_conservation()


# ---------------------------------------------------------------------------
# Determinism across runs & shuffled bar batch ordering
# ---------------------------------------------------------------------------


def test_determinism_identical_runs_and_shuffled_bar_order() -> None:
    cost_model = CostModel(
        cost_model_version="det-v1",
        commission_per_order_micros=750_000,
        commission_per_unit_micros=2_500,
        commission_bps_ppm=125,
        half_spread_bps_ppm=250,
        slippage_bps_ppm=150,
        reg_fee_bps_ppm=22,
    )

    def run_once(*, reverse_bars: bool) -> PortfolioLedger:
        ledger = PortfolioLedger(
            initial_cash_micros=25_000 * MICRO, cost_model=cost_model
        )
        day0 = [
            _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=101 * MICRO),
            _make_bar("GOOG", day=0, open_px=150 * MICRO, close_px=152 * MICRO),
            _make_bar("MSFT", day=0, open_px=200 * MICRO, close_px=199 * MICRO),
        ]
        day1 = [
            _make_bar("AAPL", day=1, open_px=103 * MICRO, close_px=105 * MICRO),
            _make_bar("GOOG", day=1, open_px=155 * MICRO, close_px=151 * MICRO),
            _make_bar("MSFT", day=1, open_px=202 * MICRO, close_px=208 * MICRO),
        ]
        b0 = list(reversed(day0)) if reverse_bars else day0
        b1 = list(reversed(day1)) if reverse_bars else day1

        ledger.process_bars(b0, asof_ts=day0[0].bar_ts_close)
        t0 = day0[0].bar_ts_close
        ledger.submit_order(
            _make_order("o-msft", "MSFT", "BUY", 80 * MICRO, created_asof_ts=t0)
        )
        ledger.submit_order(
            _make_order("o-aapl", "AAPL", "BUY", 100 * MICRO, created_asof_ts=t0)
        )
        ledger.submit_order(
            _make_order("o-goog", "GOOG", "BUY", 50 * MICRO, created_asof_ts=t0)
        )
        ledger.record_llm_cost(42_000, t0, model="det-model")
        ledger.process_bars(b1, asof_ts=day1[0].bar_ts_close)
        return ledger

    run_a = run_once(reverse_bars=False)
    run_b = run_once(reverse_bars=True)

    assert run_a.events == run_b.events
    assert run_a.fills == run_b.fills
    assert run_a.rejects == run_b.rejects
    assert run_a.events_hash() == run_b.events_hash()
    assert run_a.state_hash() == run_b.state_hash()
    assert run_a.snapshot().state_hash() == run_b.snapshot().state_hash()
    assert [e.event_seq for e in run_a.events] == list(range(1, run_a.event_seq + 1))


# ---------------------------------------------------------------------------
# T6: Seeded randomized & Hypothesis conservation property tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", (1, 7, 42, 1337, 20261221))
def test_t6_seeded_multi_instrument_conservation_property(seed: int) -> None:
    rng = random.Random(seed)
    instruments = ("AAPL", "GOOG", "MSFT", "NVDA")
    cost_model = CostModel(
        cost_model_version=f"prop-{seed}",
        commission_per_order_micros=rng.choice((0, 500_000, 1_234_567)),
        commission_per_unit_micros=rng.choice((0, 1, 3_333)),
        commission_bps_ppm=rng.choice((0, 100, 275)),
        half_spread_bps_ppm=rng.choice((0, 150, 500)),
        slippage_bps_ppm=rng.choice((0, 100, 350)),
        reg_fee_bps_ppm=rng.choice((0, 28, 100)),
    )
    ledger = PortfolioLedger(
        initial_cash_micros=rng.randint(10_000, 250_000) * MICRO,
        cost_model=cost_model,
    )
    prices = {sym: rng.randint(20, 300) * MICRO for sym in instruments}
    order_counter = 0

    for day in range(40):
        batch: list[MarketBar] = []
        for sym in instruments:
            op = max(
                1 * MICRO,
                prices[sym]
                + rng.randint(-15, 15) * MICRO
                + rng.randint(-50_000, 50_000),
            )
            cl = max(
                1 * MICRO,
                op + rng.randint(-15, 15) * MICRO + rng.randint(-50_000, 50_000),
            )
            hi = max(op, cl) + rng.randint(0, 5 * MICRO)
            lo = max(1, min(op, cl) - rng.randint(0, min(5 * MICRO, min(op, cl) - 1)))
            prices[sym] = cl
            batch.append(
                _make_bar(
                    sym,
                    day=day,
                    open_px=op,
                    high_px=hi,
                    low_px=lo,
                    close_px=cl,
                )
            )
        rng.shuffle(batch)
        asof = batch[0].bar_ts_close
        ledger.process_bars(batch, asof_ts=asof)
        _assert_exact_conservation(ledger)

        # Verify closed positions have strictly zero residual basis
        for sym in instruments:
            pos = ledger.get_position(sym)
            if pos.qty_units == 0:
                assert sym not in ledger.positions
                assert pos.cost_basis_micros == 0
                assert pos.gross_cost_basis_micros == 0

        # Random LLM spend on some days
        if rng.random() < 0.35:
            ledger.record_llm_cost(rng.randint(0, 250_000), asof, model="prop-llm")
            _assert_exact_conservation(ledger)

        # Random orders for next day: buys (incl. oversized for insufficient_cash),
        # partial sells, full closes, and oversells
        for _ in range(rng.randint(1, 5)):
            sym = rng.choice(instruments)
            held = ledger.get_position(sym).qty_units
            action = rng.choice(
                (
                    "buy",
                    "buy_fractional",
                    "buy_oversized",
                    "partial_sell",
                    "full_sell",
                    "oversell",
                )
            )
            if action == "buy":
                side = "BUY"
                qty = rng.randint(1, 40) * MICRO
            elif action == "buy_fractional":
                side = "BUY"
                qty = rng.randint(1, 5 * MICRO)
            elif action == "buy_oversized":
                side = "BUY"
                qty = 500_000 * MICRO
            elif action == "partial_sell" and held > 1:
                side = "SELL"
                qty = rng.randint(1, held - 1)
            elif action == "full_sell" and held > 0:
                side = "SELL"
                qty = held
            else:
                side = "SELL"
                qty = held + rng.randint(1, 10 * MICRO)
            order_counter += 1
            ledger.submit_order(
                _make_order(
                    f"ord-{seed}-{order_counter}",
                    sym,
                    side,
                    qty,
                    created_asof_ts=asof,
                )
            )

    # Final full liquidation of all remaining open positions
    final_asof = ledger.asof_ts
    assert final_asof is not None
    for sym in sorted(ledger.positions):
        held = ledger.get_position(sym).qty_units
        order_counter += 1
        ledger.submit_order(
            _make_order(
                f"ord-close-{seed}-{order_counter}",
                sym,
                "SELL",
                held,
                created_asof_ts=final_asof,
            )
        )
    close_batch = [
        _make_bar(sym, day=40, open_px=prices[sym], close_px=prices[sym])
        for sym in instruments
    ]
    ledger.process_bars(close_batch, asof_ts=close_batch[0].bar_ts_close)
    _assert_exact_conservation(ledger)
    # If all sells succeeded, positions are empty and unrealized == 0
    if not ledger.positions:
        assert ledger.unrealized_pnl_micros == 0
        assert ledger.gross_unrealized_pnl_micros == 0
        assert (
            ledger.cash_micros - ledger.initial_cash_micros
            == ledger.realized_pnl_micros - ledger.llm_cost_total_micros
        )
        assert (
            ledger.cash_micros - ledger.initial_cash_micros
            == ledger.gross_realized_pnl_micros
            - ledger.fees_total_micros
            - ledger.llm_cost_total_micros
        )


@settings(max_examples=40, deadline=None)
@given(
    initial_cash=st.integers(min_value=1 * MICRO, max_value=500_000 * MICRO),
    per_order=st.integers(min_value=0, max_value=2 * MICRO),
    per_unit=st.integers(min_value=0, max_value=10_000),
    comm_bps=st.integers(min_value=0, max_value=500),
    half_spread=st.integers(min_value=0, max_value=500),
    slip_bps=st.integers(min_value=0, max_value=500),
    reg_bps=st.integers(min_value=0, max_value=200),
    steps=st.lists(
        st.tuples(
            st.sampled_from(("A", "B")),
            st.integers(min_value=1 * MICRO, max_value=500 * MICRO),
            st.integers(min_value=1 * MICRO, max_value=500 * MICRO),
            st.sampled_from(("BUY", "SELL", "NONE")),
            st.integers(min_value=1, max_value=25 * MICRO),
            st.integers(min_value=0, max_value=50_000),
        ),
        min_size=1,
        max_size=15,
    ),
)
def test_t6_hypothesis_conservation_and_basis_invariants(
    initial_cash: int,
    per_order: int,
    per_unit: int,
    comm_bps: int,
    half_spread: int,
    slip_bps: int,
    reg_bps: int,
    steps: list[tuple[str, int, int, str, int, int]],
) -> None:
    cost_model = CostModel(
        cost_model_version="hyp",
        commission_per_order_micros=per_order,
        commission_per_unit_micros=per_unit,
        commission_bps_ppm=comm_bps,
        half_spread_bps_ppm=half_spread,
        slippage_bps_ppm=slip_bps,
        reg_fee_bps_ppm=reg_bps,
    )
    ledger = PortfolioLedger(initial_cash_micros=initial_cash, cost_model=cost_model)
    for idx, (sym, op, cl, action, qty, llm_cost) in enumerate(steps):
        bar = _make_bar(sym, day=idx, open_px=op, close_px=cl)
        ledger.on_bar(bar, asof_ts=bar.bar_ts_close)
        _assert_exact_conservation(ledger)
        if llm_cost > 0:
            ledger.record_llm_cost(llm_cost, bar.bar_ts_close)
            _assert_exact_conservation(ledger)
        if action in ("BUY", "SELL"):
            ledger.submit_order(
                _make_order(
                    f"h-{idx}",
                    sym,
                    action,
                    qty,
                    created_asof_ts=bar.bar_ts_close,
                )
            )
    assert isinstance(OrderReject("o", "s", "A", "BUY", 1, BASE_TS, "r"), OrderReject)


# ---------------------------------------------------------------------------
# P2-2b: Signal exits
# ---------------------------------------------------------------------------


def test_signal_exit_golden_next_open_exact_accounting() -> None:
    cost_model = CostModel(
        cost_model_version="sig-exit",
        commission_per_order_micros=1 * MICRO,
        half_spread_bps_ppm=200,  # 2 bps
        slippage_bps_ppm=100,  # 1 bps -> total 3 bps = 300 ppm
        reg_fee_bps_ppm=50,  # 0.5 bps = 50 ppm on sells
    )
    ledger = PortfolioLedger(initial_cash_micros=50_000 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=108 * MICRO)
    bar2 = _make_bar("AAPL", day=2, open_px=110 * MICRO, close_px=112 * MICRO)

    ledger.on_bar(bar0)
    # No-op flat signal exit before any position exists
    assert (
        ledger.submit_signal_exit(
            "AAPL",
            asof_ts=bar0.bar_ts_close,
            client_order_id="flat-noop",
            signal_id="sig-flat",
        )
        is None
    )

    ledger.submit_order(
        _make_order(
            "entry-1", "AAPL", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 1
    entry_fill = res1.fills[0]
    assert entry_fill.exit_reason is None
    # ref=100, adverse=ceil(100e6 * 300 / 1e6)=30_000 -> px=100.03
    assert entry_fill.px_micros == 100_030_000
    assert entry_fill.notional_micros == 1_000_300_000
    assert entry_fill.commission_micros == 1_000_000
    assert ledger.closed_trade_count == 0

    # Submit signal exit on bar 1 close -> MUST fill on bar 2 open, never bar 1
    ev = ledger.submit_signal_exit(
        "AAPL",
        asof_ts=bar1.bar_ts_close,
        client_order_id="sig-exit-1",
        signal_id="sig-sell",
    )
    assert ev is not None
    assert ev.event_type == "ORDER_ACCEPTED"
    assert ev.payload["exit_reason"] == "signal"
    assert ledger.get_position("AAPL").qty_units == 10 * MICRO

    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    exit_fill = res2.fills[0]
    assert exit_fill.bar_ts == bar2.bar_ts_open
    assert exit_fill.exit_reason == "signal"
    # ref=110, adverse=ceil(110e6 * 300 / 1e6)=33_000 -> px=109.967
    assert exit_fill.px_micros == 109_967_000
    assert exit_fill.notional_micros == 1_099_670_000
    # reg_fee = ceil(50 * 1_099_670_000 / 1_000_000) = ceil(54983.5) = 54_984
    assert exit_fill.reg_fee_micros == 54_984
    assert exit_fill.commission_micros == 1_000_000
    assert "AAPL" not in ledger.positions
    assert ledger.get_position("AAPL") == Position("AAPL", 0, 0, 0)

    expected_realized = (
        1_099_670_000 - (1_000_300_000 + 1_000_000) - (1_000_000 + 54_984)
    )
    assert ledger.realized_pnl_micros == expected_realized
    assert ledger.gross_realized_pnl_micros == 1_099_670_000 - 1_000_300_000
    assert ledger.cash_micros == 50_000 * MICRO + expected_realized
    assert ledger.closed_trade_count == 1
    trade = ledger.closed_trades[0]
    assert isinstance(trade, ClosedTrade)
    assert trade.exit_reason == "signal"
    assert trade.bars_held == 1
    assert trade.realized_pnl_micros == expected_realized
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2b: Stop exits (normal intraday, gap-down at open, timing, same-bar order)
# ---------------------------------------------------------------------------


def test_stop_exit_normal_intraday_golden() -> None:
    cost_model = CostModel(
        cost_model_version="stop-v1",
        commission_per_order_micros=500_000,
        half_spread_bps_ppm=200,  # 2 bps
        slippage_bps_ppm=300,  # 3 bps -> 500 ppm
        reg_fee_bps_ppm=20,
    )
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    # Day 1: entry @ $100, low stays above $95 stop -> no trigger
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        high_px=103 * MICRO,
        low_px=96 * MICRO,
        close_px=101 * MICRO,
    )
    # Day 2: open $99 > stop $95 >= low $92 -> normal intraday stop at ref_px=$95
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=99 * MICRO,
        high_px=100 * MICRO,
        low_px=92 * MICRO,
        close_px=94 * MICRO,
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        Order(
            client_order_id="entry-stop",
            signal_id="sig-e",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            stop_micros=95 * MICRO,
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 1
    assert res1.fills[0].side == "BUY"
    assert ledger.get_position("AAPL").stop_micros == 95 * MICRO

    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    stop_fill = res2.fills[0]
    assert stop_fill.side == "SELL"
    assert stop_fill.exit_reason == "stop"
    assert stop_fill.ref_px_micros == 95 * MICRO
    # adverse = ceil(95_000_000 * 500 / 1_000_000) = 47_500 -> px = 94_952_500
    assert stop_fill.px_micros == 94_952_500
    assert stop_fill.notional_micros == 949_525_000
    assert stop_fill.commission_micros == 500_000
    # reg_fee = ceil(20 * 949_525_000 / 1_000_000) = ceil(18990.5) = 18_991
    assert stop_fill.reg_fee_micros == 18_991
    assert "AAPL" not in ledger.positions
    assert ledger.closed_trade_count == 1
    assert ledger.closed_trades[0].exit_reason == "stop"
    assert ledger.closed_trades[0].bars_held == 1
    _assert_exact_conservation(ledger)


def test_stop_exit_gap_down_at_open_fills_at_open_not_stop() -> None:
    cost_model = CostModel(
        cost_model_version="gap-down",
        commission_per_order_micros=1 * MICRO,
        half_spread_bps_ppm=500,  # 5 bps
        slippage_bps_ppm=500,  # 5 bps -> 10 bps = 1_000 ppm
        reg_fee_bps_ppm=0,
    )
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO, cost_model=cost_model)
    bar0 = _make_bar("GAP", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar(
        "GAP",
        day=1,
        open_px=100 * MICRO,
        high_px=102 * MICRO,
        low_px=98 * MICRO,
        close_px=101 * MICRO,
    )
    # Day 2 gaps down below $95 stop: open=$85, low=$82
    bar2 = _make_bar(
        "GAP",
        day=2,
        open_px=85 * MICRO,
        high_px=96 * MICRO,
        low_px=82 * MICRO,
        close_px=90 * MICRO,
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        Order(
            client_order_id="gap-buy",
            signal_id="sig-gap",
            instrument_id="GAP",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            stop_micros=95 * MICRO,
        )
    )
    ledger.on_bar(bar1)

    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    stop_fill = res2.fills[0]
    assert stop_fill.exit_reason == "stop"
    # MUST fill at ref_px = min(open=85, stop=95) = $85, NEVER optimistically at $95!
    assert stop_fill.ref_px_micros == 85 * MICRO
    # adverse = ceil(85e6 * 1000 / 1e6) = 85_000 -> px = 84_915_000
    assert stop_fill.px_micros == 84_915_000
    assert stop_fill.notional_micros == 849_150_000
    assert stop_fill.commission_micros == 1 * MICRO
    assert "GAP" not in ledger.positions
    assert ledger.closed_trade_count == 1
    assert ledger.closed_trades[0].exit_reason == "stop"
    _assert_exact_conservation(ledger)


def test_stop_set_on_bar_t_never_triggers_on_bar_t_first_live_on_t_plus_1() -> None:
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    # Day 1 dips to $90 and recovers to $100
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        high_px=101 * MICRO,
        low_px=90 * MICRO,
        close_px=100 * MICRO,
    )
    # Day 2 dips to $94 (below $95 stop)
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=100 * MICRO,
        high_px=100 * MICRO,
        low_px=94 * MICRO,
        close_px=96 * MICRO,
    )

    ledger.on_bar(bar0)
    # Enter without a stop on day 1 open
    ledger.submit_order(
        _make_order("b1", "AAPL", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)
    assert ledger.get_position("AAPL").qty_units == 10 * MICRO

    # Set stop at $95 on bar 1 close (even though bar 1 low was $90, must NOT trigger)
    ev = ledger.set_stop("AAPL", 95 * MICRO, asof_ts=bar1.bar_ts_close)
    assert ev.event_type == "STOP_UPDATED"
    assert ev.payload["stop_micros"] == 95 * MICRO
    assert ledger.get_position("AAPL").qty_units == 10 * MICRO
    assert ledger.closed_trade_count == 0

    # Also verify a stop set at bar2.bar_ts_open BEFORE on_bar(bar2) does NOT
    # trigger on bar2 (strictly first live on bar t+1)
    ledger_same_open = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    ledger_same_open.on_bar(bar0)
    ledger_same_open.submit_order(
        _make_order("b1", "AAPL", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger_same_open.on_bar(bar1)
    ledger_same_open.set_stop("AAPL", 95 * MICRO, asof_ts=bar2.bar_ts_open)
    res2_not_yet = ledger_same_open.on_bar(bar2)
    assert res2_not_yet.fills == ()
    assert ledger_same_open.get_position("AAPL").qty_units == 10 * MICRO
    bar3 = _make_bar(
        "AAPL",
        day=3,
        open_px=98 * MICRO,
        high_px=99 * MICRO,
        low_px=94 * MICRO,
        close_px=95 * MICRO,
    )
    res3_live = ledger_same_open.on_bar(bar3)
    assert len(res3_live.fills) == 1
    assert res3_live.fills[0].exit_reason == "stop"
    _assert_exact_conservation(ledger_same_open)

    # Back to primary ledger: stop set on bar 1 close IS first live on bar 2
    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert res2.fills[0].exit_reason == "stop"
    assert res2.fills[0].ref_px_micros == 95 * MICRO
    assert "AAPL" not in ledger.positions
    _assert_exact_conservation(ledger)


def test_same_bar_open_exit_runs_before_stop_no_double_sell() -> None:
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        high_px=102 * MICRO,
        low_px=98 * MICRO,
        close_px=101 * MICRO,
    )
    # Day 2 opens at $101 AND later crashes to $80 (well below $95 stop)
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=101 * MICRO,
        high_px=101 * MICRO,
        low_px=80 * MICRO,
        close_px=85 * MICRO,
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        Order(
            client_order_id="entry-1",
            signal_id="sig-e",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            stop_micros=95 * MICRO,
        )
    )
    ledger.on_bar(bar1)

    # Signal exit submitted on bar 1 close -> fills at bar 2 open ($101), closing
    # the position BEFORE the intraday stop check runs on bar 2!
    ledger.submit_signal_exit(
        "AAPL",
        asof_ts=bar1.bar_ts_close,
        client_order_id="exit-open",
        signal_id="sig-x",
    )
    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert res2.rejects == ()
    assert res2.fills[0].exit_reason == "signal"
    assert res2.fills[0].ref_px_micros == 101 * MICRO
    assert "AAPL" not in ledger.positions
    assert ledger.closed_trade_count == 1
    assert ledger.cash_micros == 20_010 * MICRO  # +$10 gain from $100 -> $101
    _assert_exact_conservation(ledger)


def test_same_bar_open_entry_runs_before_intraday_stop() -> None:
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    # Day 1 opens at $100 (entry fills at open) and then crashes to $90 <= $95 stop
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        high_px=100 * MICRO,
        low_px=90 * MICRO,
        close_px=92 * MICRO,
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        Order(
            client_order_id="entry-and-stop",
            signal_id="sig-1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            stop_micros=95 * MICRO,
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 2
    assert res1.fills[0].side == "BUY"
    assert res1.fills[0].px_micros == 100 * MICRO
    assert res1.fills[1].side == "SELL"
    assert res1.fills[1].exit_reason == "stop"
    assert res1.fills[1].px_micros == 95 * MICRO
    assert "AAPL" not in ledger.positions
    assert ledger.realized_pnl_micros == -50 * MICRO
    assert ledger.closed_trade_count == 1
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2b: Horizon exits & signal/horizon deduplication
# ---------------------------------------------------------------------------


def test_horizon_exit_golden_age_counting_and_next_open_fill() -> None:
    ledger = PortfolioLedger(initial_cash_micros=50_000 * MICRO)
    bars = [
        _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO),
        _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=102 * MICRO),
        _make_bar("AAPL", day=2, open_px=103 * MICRO, close_px=105 * MICRO),
        _make_bar("AAPL", day=3, open_px=106 * MICRO, close_px=108 * MICRO),
        _make_bar("AAPL", day=4, open_px=112 * MICRO, close_px=115 * MICRO),
    ]
    ledger.on_bar(bars[0])
    ledger.submit_order(
        Order(
            client_order_id="h-entry",
            signal_id="sig-h",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bars[0].bar_ts_close,
            earliest_fill_bar_ts=bars[1].bar_ts_open,
            horizon_bars=3,
        )
    )

    # Day 1: entry fills @ $100, age after close = 1 (< 3)
    res1 = ledger.on_bar(bars[1])
    assert len(res1.fills) == 1
    assert ledger.position_bars_held("AAPL") == 1
    assert ledger.open_orders == ()

    # Day 2: age after close = 2 (< 3)
    res2 = ledger.on_bar(bars[2])
    assert res2.fills == ()
    assert ledger.position_bars_held("AAPL") == 2
    assert ledger.open_orders == ()

    # Day 3: age after close = 3 (== horizon_bars) -> horizon exit queued for Day 4 open
    res3 = ledger.on_bar(bars[3])
    assert res3.fills == ()
    assert ledger.position_bars_held("AAPL") == 3
    assert len(ledger.open_orders) == 1
    assert ledger.open_orders[0].side == "SELL"
    assert ledger.open_orders[0].exit_reason == "horizon"
    assert ledger.open_orders[0].qty_units == 10 * MICRO

    # Day 4: horizon exit fills at Day 4 open ($112)
    res4 = ledger.on_bar(bars[4])
    assert len(res4.fills) == 1
    fill = res4.fills[0]
    assert fill.bar_ts == bars[4].bar_ts_open
    assert fill.exit_reason == "horizon"
    assert fill.px_micros == 112 * MICRO
    assert "AAPL" not in ledger.positions
    assert ledger.realized_pnl_micros == 120 * MICRO
    assert ledger.closed_trade_count == 1
    assert ledger.closed_trades[0].exit_reason == "horizon"
    assert ledger.closed_trades[0].bars_held == 3
    _assert_exact_conservation(ledger)


def test_horizon_and_signal_exit_deduplication_first_event_seq_wins() -> None:
    # Direction A: horizon fires at Day 2 close (earlier event_seq), then caller
    # also submits a signal exit at Day 2 close (later event_seq) -> horizon wins!
    ledger_a = PortfolioLedger(initial_cash_micros=50_000 * MICRO)
    bars = [
        _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO),
        _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=102 * MICRO),
        _make_bar("AAPL", day=2, open_px=104 * MICRO, close_px=106 * MICRO),
        _make_bar("AAPL", day=3, open_px=110 * MICRO, close_px=111 * MICRO),
    ]
    ledger_a.on_bar(bars[0])
    ledger_a.submit_order(
        Order(
            client_order_id="entry-a",
            signal_id="sig-a",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bars[0].bar_ts_close,
            earliest_fill_bar_ts=bars[1].bar_ts_open,
            horizon_bars=2,
        )
    )
    ledger_a.on_bar(bars[1])
    ledger_a.on_bar(bars[2])  # queues horizon exit at earlier event_seq
    assert len(ledger_a.open_orders) == 1
    assert ledger_a.open_orders[0].exit_reason == "horizon"

    # Strategy also emits signal exit at Day 2 close (later event_seq)
    ledger_a.submit_signal_exit(
        "AAPL",
        asof_ts=bars[2].bar_ts_close,
        client_order_id="sig-exit-late",
        signal_id="sig-late",
    )
    res3_a = ledger_a.on_bar(bars[3])
    assert len(res3_a.fills) == 1
    assert res3_a.fills[0].exit_reason == "horizon"
    assert res3_a.rejects == ()
    assert len(res3_a.cancels) == 1
    assert res3_a.cancels[0].client_order_id == "sig-exit-late"
    assert res3_a.cancels[0].reason == "duplicate_exit"
    assert res3_a.cancels[0].exit_reason == "signal"
    assert "AAPL" not in ledger_a.positions
    assert ledger_a.closed_trade_count == 1
    assert ledger_a.closed_trades[0].exit_reason == "horizon"
    _assert_exact_conservation(ledger_a)

    # Direction B: signal exit accepted FIRST (earlier event_seq) for Day 3 open,
    # then horizon reaches horizon_bars=2 at Day 2 close -> signal wins!
    ledger_b = PortfolioLedger(initial_cash_micros=50_000 * MICRO)
    ledger_b.on_bar(bars[0])
    ledger_b.submit_order(
        Order(
            client_order_id="entry-b",
            signal_id="sig-b",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bars[0].bar_ts_close,
            earliest_fill_bar_ts=bars[1].bar_ts_open,
            horizon_bars=2,
        )
    )
    ledger_b.on_bar(bars[1])
    # Signal exit scheduled at Day 1 close for Day 3 open (earlier event_seq)
    ledger_b.submit_signal_exit(
        "AAPL",
        asof_ts=bars[1].bar_ts_close,
        client_order_id="sig-exit-first",
        signal_id="sig-first",
        earliest_fill_bar_ts=bars[3].bar_ts_open,
    )
    res2_b = ledger_b.on_bar(bars[2])  # horizon fires -> suppressed in favor of signal
    assert len(res2_b.cancels) == 1
    assert res2_b.cancels[0].reason == "duplicate_exit"
    assert res2_b.cancels[0].exit_reason == "horizon"

    res3_b = ledger_b.on_bar(bars[3])
    assert len(res3_b.fills) == 1
    assert res3_b.fills[0].exit_reason == "signal"
    assert res3_b.fills[0].client_order_id == "sig-exit-first"
    assert res3_b.rejects == ()
    assert "AAPL" not in ledger_b.positions
    assert ledger_b.closed_trade_count == 1
    assert ledger_b.closed_trades[0].exit_reason == "signal"
    _assert_exact_conservation(ledger_b)


# ---------------------------------------------------------------------------
# P2-2b: Partial fills + participation cap (DAY cancel, carry_bars, no_volume)
# ---------------------------------------------------------------------------


def test_participation_cap_partial_fill_day_cancels_remainder_and_floor_exact() -> None:
    cost_model = CostModel(
        cost_model_version="cap-day",
        commission_per_order_micros=500_000,
        commission_bps_ppm=100,
        reg_fee_bps_ppm=20,
    )
    # 10% participation cap (100_000 ppm)
    ledger = PortfolioLedger(
        initial_cash_micros=100_000 * MICRO,
        cost_model=cost_model,
        participation_cap_ppm=100_000,
    )
    bar0 = _make_bar(
        "AAPL",
        day=0,
        open_px=100 * MICRO,
        close_px=100 * MICRO,
        volume_units=100 * MICRO,
    )
    # volume = 100_000_009 micro-units -> floor(100_000 * 100_000_009 / 1_000_000)
    # = 10_000_000 micro-units (strict integer floor, NOT rounded up to 10_000_001!)
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        close_px=105 * MICRO,
        volume_units=100_000_009,
    )
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=105 * MICRO,
        close_px=106 * MICRO,
        volume_units=500 * MICRO,
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order(
            "buy-25", "AAPL", "BUY", 25 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 1
    fill1 = res1.fills[0]
    assert fill1.qty_units == 10 * MICRO  # strict floor
    assert fill1.partial is True
    assert len(res1.cancels) == 1
    cancel1 = res1.cancels[0]
    assert isinstance(cancel1, OrderCancel)
    assert cancel1.client_order_id == "buy-25"
    assert cancel1.filled_qty_units == 10 * MICRO
    assert cancel1.cancelled_qty_units == 15 * MICRO
    assert cancel1.reason == "participation_cap_remainder"
    assert ledger.open_orders == ()
    assert any(
        e.event_type == "ORDER_CANCELLED"
        and e.payload["cancelled_qty_units"] == 15 * MICRO
        for e in ledger.events
    )

    # Bar 2 should NOT fill any remainder because DAY cancelled it on bar 1
    res2 = ledger.on_bar(bar2)
    assert res2.fills == ()
    assert ledger.get_position("AAPL").qty_units == 10 * MICRO
    _assert_exact_conservation(ledger)


def test_participation_cap_carry_bars_fills_across_bars_and_expires() -> None:
    cost_model = CostModel(
        cost_model_version="cap-carry",
        commission_per_order_micros=100_000,  # $0.10 per partial fill
        reg_fee_bps_ppm=10,
    )
    # 10% participation cap
    ledger = PortfolioLedger(
        initial_cash_micros=100_000 * MICRO,
        cost_model=cost_model,
        participation_cap_ppm=100_000,
    )
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    # Volume 400 -> max 40 shares/bar
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        close_px=102 * MICRO,
        volume_units=400 * MICRO,
    )
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=104 * MICRO,
        close_px=105 * MICRO,
        volume_units=400 * MICRO,
    )
    bar3 = _make_bar(
        "AAPL",
        day=3,
        open_px=106 * MICRO,
        close_px=108 * MICRO,
        volume_units=400 * MICRO,
    )
    # For exit test: volume 300 -> max 30 shares/bar, with carry_bars=1 (2 bars max)
    bar4 = _make_bar(
        "AAPL",
        day=4,
        open_px=110 * MICRO,
        close_px=111 * MICRO,
        volume_units=300 * MICRO,
    )
    bar5 = _make_bar(
        "AAPL",
        day=5,
        open_px=112 * MICRO,
        close_px=113 * MICRO,
        volume_units=300 * MICRO,
    )
    bar6 = _make_bar(
        "AAPL",
        day=6,
        open_px=115 * MICRO,
        close_px=115 * MICRO,
        volume_units=500 * MICRO,
    )

    ledger.on_bar(bar0)
    # Buy 100 shares with carry_bars=2 -> fills 40 (day 1), 40 (day 2), 20 (day 3)
    ledger.submit_order(
        Order(
            client_order_id="carry-buy",
            signal_id="sig-cb",
            instrument_id="AAPL",
            side="BUY",
            qty_units=100 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            tif="CARRY",
            carry_bars=2,
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 1
    assert res1.fills[0].qty_units == 40 * MICRO
    assert res1.fills[0].partial is True
    assert res1.cancels == ()
    assert len(ledger.open_orders) == 1
    assert ledger.open_orders[0].qty_units == 60 * MICRO
    assert ledger.open_orders[0].carry_bars == 1
    _assert_exact_conservation(ledger)

    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert res2.fills[0].qty_units == 40 * MICRO
    assert res2.fills[0].partial is True
    assert len(ledger.open_orders) == 1
    assert ledger.open_orders[0].qty_units == 20 * MICRO
    assert ledger.open_orders[0].carry_bars == 0
    _assert_exact_conservation(ledger)

    res3 = ledger.on_bar(bar3)
    assert len(res3.fills) == 1
    assert res3.fills[0].qty_units == 20 * MICRO
    assert res3.fills[0].partial is False
    assert ledger.open_orders == ()
    assert ledger.get_position("AAPL").qty_units == 100 * MICRO
    # Fee charged per partial fill: 3 * $0.10 = $0.30
    assert ledger.fees_total_micros == 300_000
    _assert_exact_conservation(ledger)

    # Now sell 100 shares with carry_bars=1: day 4 fills 30, day 5 fills 30 and
    # expires/cancels the remaining 40 shares!
    ledger.submit_signal_exit(
        "AAPL",
        asof_ts=bar3.bar_ts_close,
        client_order_id="carry-sell",
        signal_id="sig-cs",
        carry_bars=1,
    )
    res4 = ledger.on_bar(bar4)
    assert len(res4.fills) == 1
    assert res4.fills[0].qty_units == 30 * MICRO
    assert res4.fills[0].partial is True
    assert res4.cancels == ()
    assert ledger.closed_trade_count == 0
    _assert_exact_conservation(ledger)

    res5 = ledger.on_bar(bar5)
    assert len(res5.fills) == 1
    assert res5.fills[0].qty_units == 30 * MICRO
    assert res5.fills[0].partial is True
    assert len(res5.cancels) == 1
    assert res5.cancels[0].cancelled_qty_units == 40 * MICRO
    assert ledger.open_orders == ()
    assert ledger.get_position("AAPL").qty_units == 40 * MICRO
    assert ledger.closed_trade_count == 0
    _assert_exact_conservation(ledger)

    # Final close of remaining 40 shares removes exact remaining basis (0 residual)
    ledger.submit_signal_exit(
        "AAPL",
        asof_ts=bar5.bar_ts_close,
        client_order_id="final-sell",
        signal_id="sig-fs",
    )
    res6 = ledger.on_bar(bar6)
    assert len(res6.fills) == 1
    assert res6.fills[0].qty_units == 40 * MICRO
    assert res6.fills[0].partial is False
    assert "AAPL" not in ledger.positions
    assert ledger.get_position("AAPL") == Position("AAPL", 0, 0, 0)
    assert ledger.closed_trade_count == 1
    _assert_exact_conservation(ledger)


def test_participation_cap_missing_volume_rejects_no_volume_fail_closed() -> None:
    ledger = PortfolioLedger(
        initial_cash_micros=50_000 * MICRO,
        participation_cap_ppm=100_000,
    )
    bar0 = _make_bar(
        "AAPL",
        day=0,
        open_px=100 * MICRO,
        close_px=100 * MICRO,
        volume_units=1000 * MICRO,
    )
    bar1_no_vol = _make_bar(
        "AAPL", day=1, open_px=100 * MICRO, close_px=102 * MICRO, volume_units=None
    )
    bar2_zero_vol = _make_bar(
        "AAPL", day=2, open_px=102 * MICRO, close_px=103 * MICRO, volume_units=0
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order(
            "o-novol", "AAPL", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1_no_vol)
    assert res1.fills == ()
    assert len(res1.rejects) == 1
    assert res1.rejects[0].reason == "no_volume"
    assert ledger.positions == {}
    assert ledger.cash_micros == 50_000 * MICRO
    assert ledger.open_orders == ()

    # Zero volume with carry_bars=0 produces 0 fills and cancels at end of bar
    ledger.submit_order(
        _make_order(
            "o-zerovol",
            "AAPL",
            "BUY",
            10 * MICRO,
            created_asof_ts=bar1_no_vol.bar_ts_close,
        )
    )
    res2 = ledger.on_bar(bar2_zero_vol)
    assert res2.fills == ()
    assert res2.rejects == ()
    assert len(res2.cancels) == 1
    assert res2.cancels[0].reason == "participation_cap_zero_fill"
    assert res2.cancels[0].cancelled_qty_units == 10 * MICRO
    _assert_exact_conservation(ledger)


def test_participation_cap_shared_across_orders_and_oversell_fails_closed() -> None:
    # 10% cap on volume 100 -> max 10 shares total across the bar
    ledger = PortfolioLedger(
        initial_cash_micros=50_000 * MICRO,
        participation_cap_ppm=100_000,
    )
    bar0 = _make_bar(
        "AAPL",
        day=0,
        open_px=100 * MICRO,
        close_px=100 * MICRO,
        volume_units=100 * MICRO,
    )
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        close_px=101 * MICRO,
        volume_units=100 * MICRO,
    )
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=102 * MICRO,
        close_px=103 * MICRO,
        volume_units=50 * MICRO,
    )

    ledger.on_bar(bar0)
    # Two BUY orders of 8 shares each on same bar -> first gets 8, second capped at 2
    ledger.submit_order(
        _make_order(
            "split-1", "AAPL", "BUY", 8 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    ledger.submit_order(
        _make_order(
            "split-2", "AAPL", "BUY", 8 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 2
    assert res1.fills[0].qty_units == 8 * MICRO
    assert res1.fills[0].partial is False
    assert res1.fills[1].qty_units == 2 * MICRO
    assert res1.fills[1].partial is True
    assert ledger.get_position("AAPL").qty_units == 10 * MICRO

    # Attempt oversell of 12 shares when holding 10 and bar cap is 5:
    # MUST reject fail-closed as insufficient_position, NEVER partially fill 5!
    ledger.submit_order(
        _make_order(
            "oversell-cap",
            "AAPL",
            "SELL",
            12 * MICRO,
            created_asof_ts=bar1.bar_ts_close,
        )
    )
    res2 = ledger.on_bar(bar2)
    assert res2.fills == ()
    assert len(res2.rejects) == 1
    assert res2.rejects[0].reason == "insufficient_position"
    assert ledger.get_position("AAPL").qty_units == 10 * MICRO
    _assert_exact_conservation(ledger)


def test_horizon_exit_at_open_runs_before_intraday_stop_no_double_sell() -> None:
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        high_px=102 * MICRO,
        low_px=98 * MICRO,
        close_px=101 * MICRO,
    )
    # Day 2 opens at $101 and crashes intraday to $80 (below $95 stop)
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=101 * MICRO,
        high_px=101 * MICRO,
        low_px=80 * MICRO,
        close_px=82 * MICRO,
    )
    ledger.on_bar(bar0)
    ledger.submit_order(
        Order(
            client_order_id="entry-hz-stop",
            signal_id="sig-hs",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            stop_micros=95 * MICRO,
            horizon_bars=1,
        )
    )
    ledger.on_bar(
        bar1
    )  # fills entry; age reaches 1 == horizon_bars -> queues horizon exit
    assert len(ledger.open_orders) == 1
    assert ledger.open_orders[0].exit_reason == "horizon"

    res2 = ledger.on_bar(bar2)
    assert len(res2.fills) == 1
    assert res2.rejects == ()
    assert res2.fills[0].exit_reason == "horizon"
    assert res2.fills[0].ref_px_micros == 101 * MICRO
    assert "AAPL" not in ledger.positions
    assert ledger.closed_trade_count == 1
    assert ledger.closed_trades[0].exit_reason == "horizon"
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2b: End-of-run marking & non-mutating forced liquidation sensitivity
# ---------------------------------------------------------------------------


def test_end_of_run_marking_and_forced_liquidation_sensitivity() -> None:
    cost_model = CostModel(
        cost_model_version="eor-v1",
        commission_per_order_micros=1 * MICRO,
        half_spread_bps_ppm=300,  # 3 bps
        slippage_bps_ppm=200,  # 2 bps -> 500 ppm
        reg_fee_bps_ppm=50,
    )
    ledger = PortfolioLedger(initial_cash_micros=100_000 * MICRO, cost_model=cost_model)
    b0 = [
        _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO),
        _make_bar("MSFT", day=0, open_px=200 * MICRO, close_px=200 * MICRO),
    ]
    b1 = [
        _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=105 * MICRO),
        _make_bar("MSFT", day=1, open_px=200 * MICRO, close_px=210 * MICRO),
    ]
    b2 = [
        _make_bar("AAPL", day=2, open_px=106 * MICRO, close_px=108 * MICRO),
        _make_bar("MSFT", day=2, open_px=212 * MICRO, close_px=220 * MICRO),
    ]

    ledger.process_bars(b0, asof_ts=b0[0].bar_ts_close)
    ledger.submit_order(
        _make_order(
            "buy-aapl", "AAPL", "BUY", 10 * MICRO, created_asof_ts=b0[0].bar_ts_close
        )
    )
    ledger.submit_order(
        _make_order(
            "buy-msft", "MSFT", "BUY", 10 * MICRO, created_asof_ts=b0[0].bar_ts_close
        )
    )
    ledger.process_bars(b1, asof_ts=b1[0].bar_ts_close)

    # Close AAPL completely (1 closed round-trip); leave MSFT open at end of run
    ledger.submit_signal_exit(
        "AAPL",
        asof_ts=b1[0].bar_ts_close,
        client_order_id="sell-aapl",
        signal_id="sig-aapl-x",
    )
    ledger.process_bars(b2, asof_ts=b2[0].bar_ts_close)

    summary = ledger.finalize_run()
    assert isinstance(summary, EndOfRunSummary)
    assert summary.closed_trades == 1
    assert summary.trades == 1  # G3 counts closed round-trips ONLY (MSFT not counted)
    assert len(summary.open_positions) == 1
    assert summary.open_positions[0].instrument_id == "MSFT"
    assert summary.last_mark_micros["MSFT"] == 220 * MICRO
    assert summary.positions_value_micros == 2_200 * MICRO
    assert summary.unrealized_pnl_micros > 0
    assert summary.state_hash == ledger.state_hash()

    # Forced liquidation sensitivity MUST NOT mutate ledger state
    hash_before = ledger.state_hash()
    events_hash_before = ledger.events_hash()
    cash_before = ledger.cash_micros
    positions_before = dict(ledger.positions)
    closed_before = ledger.closed_trades

    sens = ledger.forced_liquidation_sensitivity()
    assert isinstance(sens, ForcedLiquidationSensitivity)
    assert sens.unliquidatable_instruments == ()
    assert len(sens.liquidated_positions) == 1
    est = sens.liquidated_positions[0]
    assert est.instrument_id == "MSFT"
    assert est.mark_px_micros == 220 * MICRO
    # adverse = ceil(220e6 * 500 / 1e6) = 110_000 -> est_fill_px = 219_890_000
    assert est.est_fill_px_micros == 219_890_000
    assert est.est_notional_micros == 2_198_900_000
    assert est.est_slippage_micros == 1_100_000
    assert est.est_commission_micros == 1_000_000
    # reg_fee = ceil(50 * 2_198_900_000 / 1_000_000) = 109_945
    assert est.est_reg_fee_micros == 109_945
    assert sens.extra_fees_micros == 1_109_945
    assert sens.extra_slippage_micros == 1_100_000
    assert (
        sens.liquidation_cost_micros
        == sens.extra_fees_micros + sens.extra_slippage_micros
    )
    assert (
        sens.liquidated_equity_micros
        == summary.equity_micros - sens.liquidation_cost_micros
    )
    assert sens.est_closed_trades == 2

    # Ledger state completely untouched
    assert ledger.state_hash() == hash_before
    assert ledger.events_hash() == events_hash_before
    assert ledger.cash_micros == cash_before
    assert dict(ledger.positions) == positions_before
    assert ledger.closed_trades == closed_before
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# CR + QA Follow-ups from P2-2a
# ---------------------------------------------------------------------------


def test_impact_coeff_ppm_adverse_integer_impact_and_no_volume_reject() -> None:
    # 1% (10_000 ppm) linear impact at 100% bar participation
    cost_model = CostModel(
        cost_model_version="impact-v1",
        impact_coeff_ppm=10_000,
    )
    ledger = PortfolioLedger(initial_cash_micros=100_000 * MICRO, cost_model=cost_model)
    bar0 = _make_bar(
        "AAPL",
        day=0,
        open_px=100 * MICRO,
        close_px=100 * MICRO,
        volume_units=1000 * MICRO,
    )
    # 10% participation (100 / 1000) -> 10 bps = 1_000 ppm impact = $0.10 per share
    bar1 = _make_bar(
        "AAPL",
        day=1,
        open_px=100 * MICRO,
        close_px=100 * MICRO,
        volume_units=1000 * MICRO,
    )
    # Missing volume -> MUST fail-closed with "no_volume" when impact_coeff_ppm > 0
    bar2_novol = _make_bar(
        "AAPL", day=2, open_px=100 * MICRO, close_px=100 * MICRO, volume_units=None
    )
    # Zero volume -> MUST fail-closed with "no_volume" when impact_coeff_ppm > 0
    bar3_zerovol = _make_bar(
        "AAPL", day=3, open_px=100 * MICRO, close_px=100 * MICRO, volume_units=0
    )
    # 20% participation sell (100 / 500) -> 20 bps = 2_000 ppm = $0.20 per share adverse
    bar4 = _make_bar(
        "AAPL",
        day=4,
        open_px=100 * MICRO,
        close_px=100 * MICRO,
        volume_units=500 * MICRO,
    )

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order(
            "imp-buy", "AAPL", "BUY", 100 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    res1 = ledger.on_bar(bar1)
    assert len(res1.fills) == 1
    assert res1.fills[0].px_micros == 100_100_000  # $100.10
    assert res1.fills[0].slippage_micros == 10 * MICRO  # 100 * $0.10

    # Sell on bar2 (volume=None) -> rejected no_volume
    ledger.submit_order(
        _make_order(
            "imp-sell-novol",
            "AAPL",
            "SELL",
            100 * MICRO,
            created_asof_ts=bar1.bar_ts_close,
        )
    )
    res2 = ledger.on_bar(bar2_novol)
    assert res2.fills == ()
    assert len(res2.rejects) == 1
    assert res2.rejects[0].reason == "no_volume"

    # Forced liquidation sensitivity reports AAPL unliquidatable if last bar had
    # volume_units=None while impact_coeff_ppm > 0.
    sens_novol = ledger.forced_liquidation_sensitivity()
    assert sens_novol.unliquidatable_instruments == ("AAPL",)

    # Sell on bar3 (volume=0) -> rejected no_volume
    ledger.submit_order(
        _make_order(
            "imp-sell-zero",
            "AAPL",
            "SELL",
            100 * MICRO,
            created_asof_ts=bar2_novol.bar_ts_close,
        )
    )
    res3 = ledger.on_bar(bar3_zerovol)
    assert res3.fills == ()
    assert len(res3.rejects) == 1
    assert res3.rejects[0].reason == "no_volume"

    # Sell on bar4 (volume=500) -> 20% participation -> $99.80
    ledger.submit_order(
        _make_order(
            "imp-sell-ok",
            "AAPL",
            "SELL",
            100 * MICRO,
            created_asof_ts=bar3_zerovol.bar_ts_close,
        )
    )
    res4 = ledger.on_bar(bar4)
    assert len(res4.fills) == 1
    assert res4.fills[0].px_micros == 99_800_000  # $99.80
    assert res4.fills[0].slippage_micros == 20 * MICRO  # 100 * $0.20
    assert ledger.slippage_total_micros == 30 * MICRO
    assert ledger.realized_pnl_micros == -30 * MICRO
    _assert_exact_conservation(ledger)


def test_two_phase_process_bars_cross_symbol_rebalance_ticker_order_independent() -> (
    None
):
    cost_model = CostModel(
        cost_model_version="rebal",
        commission_per_order_micros=1 * MICRO,
        half_spread_bps_ppm=100,
    )

    def run_rebalance(sell_sym: str, buy_sym: str) -> PortfolioLedger:
        # Exact cash to buy 100 shares of sell_sym @ $100.01 + $1 fee = $10,002
        # Leaving $0 spare cash before rebalancing into buy_sym!
        initial_cash = 10_002 * MICRO
        ledger = PortfolioLedger(
            initial_cash_micros=initial_cash, cost_model=cost_model
        )
        day0 = [
            _make_bar(sell_sym, day=0, open_px=100 * MICRO, close_px=100 * MICRO),
            _make_bar(buy_sym, day=0, open_px=100 * MICRO, close_px=100 * MICRO),
        ]
        # Day 1: enter sell_sym @ $100 -> cash becomes $0
        day1 = [
            _make_bar(sell_sym, day=1, open_px=100 * MICRO, close_px=110 * MICRO),
            _make_bar(buy_sym, day=1, open_px=100 * MICRO, close_px=100 * MICRO),
        ]
        # Day 2: rebalance! Sell 100 sell_sym @ $110 -> releases ~$10,998 cash ->
        # buy 100 buy_sym @ $100 (~$10,002) MUST succeed regardless of ticker order!
        day2 = [
            _make_bar(sell_sym, day=2, open_px=110 * MICRO, close_px=110 * MICRO),
            _make_bar(buy_sym, day=2, open_px=100 * MICRO, close_px=105 * MICRO),
        ]

        ledger.process_bars(day0, asof_ts=day0[0].bar_ts_close)
        ledger.submit_order(
            _make_order(
                "init-buy",
                sell_sym,
                "BUY",
                100 * MICRO,
                created_asof_ts=day0[0].bar_ts_close,
            )
        )
        ledger.process_bars(day1, asof_ts=day1[0].bar_ts_close)
        assert ledger.cash_micros == 0

        ledger.submit_order(
            _make_order(
                "rebal-sell",
                sell_sym,
                "SELL",
                100 * MICRO,
                created_asof_ts=day1[0].bar_ts_close,
            )
        )
        ledger.submit_order(
            _make_order(
                "rebal-buy",
                buy_sym,
                "BUY",
                100 * MICRO,
                created_asof_ts=day1[0].bar_ts_close,
            )
        )
        ledger.process_bars(day2, asof_ts=day2[0].bar_ts_close)
        _assert_exact_conservation(ledger)
        return ledger

    # Case 1: sell ZZZ, buy AAA (alphabetically BUY ticker precedes SELL ticker!)
    rebal_zzz_to_aaa = run_rebalance("ZZZ", "AAA")
    # Case 2: sell AAA, buy ZZZ (alphabetically SELL ticker precedes BUY ticker!)
    rebal_aaa_to_zzz = run_rebalance("AAA", "ZZZ")

    assert len(rebal_zzz_to_aaa.fills) == 3
    assert len(rebal_aaa_to_zzz.fills) == 3
    assert rebal_zzz_to_aaa.rejects == ()
    assert rebal_aaa_to_zzz.rejects == ()
    assert rebal_zzz_to_aaa.cash_micros == rebal_aaa_to_zzz.cash_micros
    assert rebal_zzz_to_aaa.realized_pnl_micros == rebal_aaa_to_zzz.realized_pnl_micros
    assert (
        rebal_zzz_to_aaa.unrealized_pnl_micros == rebal_aaa_to_zzz.unrealized_pnl_micros
    )
    assert rebal_zzz_to_aaa.equity_micros == rebal_aaa_to_zzz.equity_micros
    assert (
        rebal_zzz_to_aaa.positions_value_micros
        == rebal_aaa_to_zzz.positions_value_micros
    )
    assert rebal_zzz_to_aaa.get_position("AAA").qty_units == 100 * MICRO
    assert rebal_aaa_to_zzz.get_position("ZZZ").qty_units == 100 * MICRO
    assert "ZZZ" not in rebal_zzz_to_aaa.positions
    assert "AAA" not in rebal_aaa_to_zzz.positions


def test_ledger_event_payload_deep_immutability() -> None:
    nested_list: list[Any] = [1, {"inner": [10, 20]}]
    nested_dict: dict[str, Any] = {"deep": nested_list}
    nested_set: set[Any] = {3, 1, 2}
    caller_payload: dict[str, Any] = {
        "dict": nested_dict,
        "list": nested_list,
        "set": nested_set,
    }

    event = LedgerEvent(
        event_seq=1,
        event_type="LLM_COST",
        asof_ts=BASE_TS,
        instrument_id=None,
        payload=caller_payload,
    )
    hash_before = event.canonical_hash()

    # Mutate all caller-held containers after event construction
    caller_payload["injected"] = 999
    nested_dict["deep"] = "tampered"
    nested_list.append(42)
    nested_list[1]["inner"].append(30)
    nested_set.add(99)

    # Emitted LedgerEvent must be completely unaffected and deeply frozen
    assert "injected" not in event.payload
    assert isinstance(event.payload, MappingProxyType)
    assert isinstance(event.payload["dict"], MappingProxyType)
    assert isinstance(event.payload["list"], tuple)
    assert isinstance(event.payload["set"], tuple)
    assert event.payload["set"] == (1, 2, 3)

    inner_dict = event.payload["dict"]["deep"][1]  # type: ignore[index]
    assert isinstance(inner_dict, MappingProxyType)
    assert inner_dict["inner"] == (10, 20)
    assert event.canonical_hash() == hash_before

    # Direct mutation attempts on nested structures fail
    with pytest.raises(TypeError):
        event.payload["dict"]["deep"] = 0  # type: ignore[index]
    with pytest.raises(TypeError):
        inner_dict["inner"] = ()  # type: ignore[index]
    with pytest.raises(AttributeError):
        event.payload["list"].append(1)  # type: ignore[union-attr]

    # Floats hidden inside deeply nested containers are still rejected fail-closed
    with pytest.raises(TypeError):
        LedgerEvent(
            event_seq=2,
            event_type="LLM_COST",
            asof_ts=BASE_TS,
            instrument_id=None,
            payload={"outer": [{"bad": 0.5}]},  # type: ignore[dict-item]
        )


# ---------------------------------------------------------------------------
# Strict int-only & domain validation for new P2-2b fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    (1.0, 0.5, Decimal("1"), True, False, _IntSubclass(1), "1"),
)
def test_p2_2b_strict_int_rejects_non_builtin_int(bad_value: Any) -> None:
    with pytest.raises(TypeError):
        ExecutionConfig(participation_cap_ppm=bad_value)
    with pytest.raises(TypeError):
        ExecutionConfig(default_carry_bars=bad_value)
    with pytest.raises(TypeError):
        Order(
            client_order_id="o1",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            stop_micros=bad_value,
        )
    with pytest.raises(TypeError):
        Order(
            client_order_id="o2",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            horizon_bars=bad_value,
        )
    with pytest.raises(TypeError):
        Order(
            client_order_id="o3",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            carry_bars=bad_value,
        )
    with pytest.raises(TypeError):
        Position("AAPL", MICRO, MICRO, MICRO, stop_micros=bad_value)
    with pytest.raises(TypeError):
        Position("AAPL", MICRO, MICRO, MICRO, horizon_bars=bad_value)


def test_p2_2b_domain_invariants_rejected() -> None:
    with pytest.raises(ValueError):
        ExecutionConfig(participation_cap_ppm=0)
    with pytest.raises(ValueError):
        ExecutionConfig(participation_cap_ppm=MICRO + 1)
    with pytest.raises(ValueError):
        ExecutionConfig(default_carry_bars=-1)
    with pytest.raises(ValueError):
        PortfolioLedger(
            initial_cash_micros=1000,
            participation_cap_ppm=100_000,
            execution_config=ExecutionConfig(participation_cap_ppm=100_000),
        )
    # BUY cannot have exit_reason; SELL cannot have stop_micros or horizon_bars
    with pytest.raises(ValueError):
        Order(
            client_order_id="o1",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            exit_reason="signal",
        )
    with pytest.raises(ValueError):
        Order(
            client_order_id="o2",
            signal_id="s1",
            instrument_id="AAPL",
            side="SELL",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            stop_micros=100,
        )
    with pytest.raises(ValueError):
        Order(
            client_order_id="o3",
            signal_id="s1",
            instrument_id="AAPL",
            side="SELL",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            horizon_bars=2,
        )
    with pytest.raises(ValueError):
        Order(
            client_order_id="o4",
            signal_id="s1",
            instrument_id="AAPL",
            side="BUY",
            qty_units=MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=BASE_TS,
            earliest_fill_bar_ts=BASE_TS + 1,
            tif="CARRY",
            carry_bars=0,
        )
    # set_stop without an open position fails closed
    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    with pytest.raises(ValueError, match="open position"):
        ledger.set_stop("AAPL", 95 * MICRO, asof_ts=BASE_TS)


# ---------------------------------------------------------------------------
# P2-2b T6 Conservation & Determinism Property Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", (11, 42, 99, 2026))
def test_p2_2b_seeded_exits_partial_fills_conservation_and_determinism(
    seed: int,
) -> None:
    def run_scenario(*, reverse_batch: bool) -> PortfolioLedger:
        rng = random.Random(seed)
        instruments = ("AAA", "MMM", "ZZZ")
        cost_model = CostModel(
            cost_model_version=f"p2-2b-{seed}",
            commission_per_order_micros=rng.choice((0, 250_000, 1 * MICRO)),
            commission_per_unit_micros=rng.choice((0, 1_000)),
            commission_bps_ppm=rng.choice((0, 100)),
            half_spread_bps_ppm=rng.choice((0, 200)),
            slippage_bps_ppm=rng.choice((0, 150)),
            impact_coeff_ppm=rng.choice((0, 5_000)),
            reg_fee_bps_ppm=rng.choice((0, 28)),
        )
        cap_ppm = rng.choice((None, 100_000, 250_000))
        ledger = PortfolioLedger(
            initial_cash_micros=150_000 * MICRO,
            cost_model=cost_model,
            participation_cap_ppm=cap_ppm,
            default_carry_bars=rng.choice((0, 1, 2)),
        )
        prices = {sym: rng.randint(50, 200) * MICRO for sym in instruments}
        order_counter = 0

        for day in range(30):
            batch: list[MarketBar] = []
            for sym in instruments:
                # Include occasional large gaps down to exercise gap-down stops
                gap = rng.randint(-20, 10) * MICRO
                op = max(5 * MICRO, prices[sym] + gap)
                cl = max(5 * MICRO, op + rng.randint(-12, 12) * MICRO)
                hi = max(op, cl) + rng.randint(0, 5 * MICRO)
                lo = max(
                    1 * MICRO,
                    min(op, cl)
                    - rng.randint(0, min(10 * MICRO, min(op, cl) - 1 * MICRO)),
                )
                prices[sym] = cl
                vol = None if rng.random() < 0.08 else rng.randint(50, 600) * MICRO
                batch.append(
                    _make_bar(
                        sym,
                        day=day,
                        open_px=op,
                        high_px=hi,
                        low_px=lo,
                        close_px=cl,
                        volume_units=vol,
                    )
                )
            if reverse_batch:
                batch.reverse()
            asof = batch[0].bar_ts_close
            ledger.process_bars(batch, asof_ts=asof)
            _assert_exact_conservation(ledger)

            for sym in instruments:
                held = ledger.get_position(sym).qty_units
                roll = rng.random()
                if held == 0 and roll < 0.45:
                    order_counter += 1
                    stop_px = (
                        max(1 * MICRO, prices[sym] - rng.randint(3, 12) * MICRO)
                        if rng.random() < 0.7
                        else None
                    )
                    horizon = rng.choice((None, 1, 2, 4))
                    carry = rng.choice((None, 0, 1, 2))
                    ledger.submit_order(
                        Order(
                            client_order_id=f"p2b-b-{seed}-{order_counter}",
                            signal_id=f"sig-{order_counter}",
                            instrument_id=sym,
                            side="BUY",
                            qty_units=rng.randint(5, 80) * MICRO,
                            order_type="MKT_NEXT_OPEN",
                            created_asof_ts=asof,
                            earliest_fill_bar_ts=asof + 1,
                            stop_micros=stop_px,
                            horizon_bars=horizon,
                            carry_bars=carry,
                        )
                    )
                elif held > 0 and roll < 0.35:
                    order_counter += 1
                    ledger.submit_signal_exit(
                        sym,
                        asof_ts=asof,
                        client_order_id=f"p2b-s-{seed}-{order_counter}",
                        signal_id=f"sig-{order_counter}",
                        qty_units=held if rng.random() < 0.7 else max(1, held // 2),
                        carry_bars=rng.choice((None, 0, 1)),
                    )
                elif held > 0 and roll < 0.5:
                    ledger.set_stop(
                        sym,
                        max(1 * MICRO, prices[sym] - rng.randint(2, 10) * MICRO),
                        asof_ts=asof,
                    )

        summary = ledger.finalize_run()
        assert summary.trades == len(ledger.closed_trades)
        hash_before = ledger.state_hash()
        sens = ledger.forced_liquidation_sensitivity()
        assert sens.liquidation_cost_micros == (
            sens.extra_fees_micros + sens.extra_slippage_micros
        )
        assert ledger.state_hash() == hash_before
        _assert_exact_conservation(ledger)
        return ledger

    run_fwd = run_scenario(reverse_batch=False)
    run_rev = run_scenario(reverse_batch=True)
    assert run_fwd.events_hash() == run_rev.events_hash()
    assert run_fwd.state_hash() == run_rev.state_hash()
    assert run_fwd.closed_trades == run_rev.closed_trades


@settings(max_examples=30, deadline=None)
@given(
    initial_cash=st.integers(min_value=10_000 * MICRO, max_value=200_000 * MICRO),
    cap_ppm=st.one_of(st.none(), st.integers(min_value=50_000, max_value=500_000)),
    default_carry=st.integers(min_value=0, max_value=2),
    impact_ppm=st.sampled_from((0, 2_000, 10_000)),
    steps=st.lists(
        st.tuples(
            st.sampled_from(("A", "B")),
            st.integers(min_value=20 * MICRO, max_value=200 * MICRO),
            st.integers(min_value=20 * MICRO, max_value=200 * MICRO),
            st.integers(min_value=0, max_value=15 * MICRO),
            st.one_of(st.none(), st.integers(min_value=0, max_value=500 * MICRO)),
            st.sampled_from(("BUY", "SELL", "NONE")),
            st.integers(min_value=1 * MICRO, max_value=60 * MICRO),
            st.one_of(st.none(), st.integers(min_value=1, max_value=3)),
        ),
        min_size=2,
        max_size=12,
    ),
)
def test_p2_2b_hypothesis_exits_and_partial_fills_conservation(
    initial_cash: int,
    cap_ppm: int | None,
    default_carry: int,
    impact_ppm: int,
    steps: list[tuple[str, int, int, int, int | None, str, int, int | None]],
) -> None:
    cost_model = CostModel(
        cost_model_version="hyp-p2-2b",
        commission_per_order_micros=250_000,
        half_spread_bps_ppm=150,
        slippage_bps_ppm=100,
        impact_coeff_ppm=impact_ppm,
        reg_fee_bps_ppm=20,
    )
    ledger = PortfolioLedger(
        initial_cash_micros=initial_cash,
        cost_model=cost_model,
        participation_cap_ppm=cap_ppm,
        default_carry_bars=default_carry,
    )
    for idx, (sym, op, cl, drop, vol, action, qty, horizon) in enumerate(steps):
        lo = max(1 * MICRO, min(op, cl) - drop)
        hi = max(op, cl)
        bar = _make_bar(
            sym,
            day=idx,
            open_px=op,
            high_px=hi,
            low_px=lo,
            close_px=cl,
            volume_units=vol,
        )
        ledger.on_bar(bar, asof_ts=bar.bar_ts_close)
        _assert_exact_conservation(ledger)
        if action == "BUY":
            stop_px = max(1 * MICRO, cl - 5 * MICRO) if idx % 2 == 0 else None
            ledger.submit_order(
                Order(
                    client_order_id=f"hb-{idx}",
                    signal_id=f"hs-{idx}",
                    instrument_id=sym,
                    side="BUY",
                    qty_units=qty,
                    order_type="MKT_NEXT_OPEN",
                    created_asof_ts=bar.bar_ts_close,
                    earliest_fill_bar_ts=bar.bar_ts_close + 1,
                    stop_micros=stop_px,
                    horizon_bars=horizon,
                )
            )
        elif action == "SELL":
            ledger.submit_signal_exit(
                sym,
                asof_ts=bar.bar_ts_close,
                client_order_id=f"hsell-{idx}",
                signal_id=f"hs-{idx}",
            )
    summary = ledger.finalize_run()
    assert summary.trades == ledger.closed_trade_count
    hash_before = ledger.state_hash()
    sens = ledger.forced_liquidation_sensitivity()
    assert sens.liquidation_cost_micros == (
        sens.extra_fees_micros + sens.extra_slippage_micros
    )
    assert ledger.state_hash() == hash_before
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2c: T9 Raw-Only Bar Guard (Adjusted Input Rejected Fail-Closed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_adjustment",
    (
        "split_adjusted",
        "dividend_adjusted",
        "adjusted",
        "total_return",
        "RAW",
        "",
    ),
)
def test_t9_adjusted_price_adjustment_rejected_fail_closed(
    bad_adjustment: str,
) -> None:
    with pytest.raises(ValueError, match="adjusted bar rejected"):
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + SESSION_US,
            available_ts=BASE_TS + SESSION_US,
            open_micros=100 * MICRO,
            high_micros=101 * MICRO,
            low_micros=99 * MICRO,
            close_micros=100 * MICRO,
            price_adjustment=bad_adjustment,  # type: ignore[arg-type]
        )


def test_t9_adjusted_flag_true_and_validate_raw_bars_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="adjusted bar rejected"):
        MarketBar(
            instrument_id="AAPL",
            bar_ts_open=BASE_TS,
            bar_ts_close=BASE_TS + SESSION_US,
            available_ts=BASE_TS + SESSION_US,
            open_micros=100 * MICRO,
            high_micros=101 * MICRO,
            low_micros=99 * MICRO,
            close_micros=100 * MICRO,
            adjusted=True,
        )

    raw_bar = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    assert raw_bar.price_adjustment == "raw"
    assert raw_bar.adjusted is False
    assert validate_raw_bars([raw_bar]) == (raw_bar,)

    # Even if a bar is tampered with via object.__setattr__, validate_raw_bars
    # and process_bars both reject it fail-closed without mutating ledger state.
    tampered_adj = _make_bar("MSFT", day=0, open_px=200 * MICRO, close_px=200 * MICRO)
    object.__setattr__(tampered_adj, "adjusted", True)
    with pytest.raises(ValueError, match="adjusted bar rejected"):
        validate_raw_bars([raw_bar, tampered_adj])

    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    with pytest.raises(ValueError, match="adjusted bar rejected"):
        ledger.process_bars([raw_bar, tampered_adj], asof_ts=raw_bar.bar_ts_close)
    assert ledger.asof_ts is None
    assert ledger.event_seq == 0
    assert ledger.events == ()

    tampered_mode = _make_bar("GOOG", day=0, open_px=150 * MICRO, close_px=150 * MICRO)
    object.__setattr__(tampered_mode, "price_adjustment", "split_adjusted")
    with pytest.raises(ValueError, match="adjusted bar rejected"):
        ledger.on_bar(tampered_mode)
    assert ledger.event_seq == 0


# ---------------------------------------------------------------------------
# P2-2c: T9 Splits (2:1 Exact, 3:2, Reverse 1:3 Cash-in-Lieu, Order Rescaling)
# ---------------------------------------------------------------------------


def test_t9_two_for_one_split_mid_hold_on_raw_bars() -> None:
    cost_model = CostModel(
        cost_model_version="split-2to1",
        commission_per_order_micros=2 * MICRO,
    )
    ledger = PortfolioLedger(initial_cash_micros=50_000 * MICRO, cost_model=cost_model)

    bar0 = _make_bar("AAPL", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar("AAPL", day=1, open_px=100 * MICRO, close_px=120 * MICRO)
    # Day 2: 2:1 split at open; raw bar trades at $60 open, dips to $46 (above
    # rescaled $45 stop, well below unscaled $90 stop!), closes at $62.
    bar2 = _make_bar(
        "AAPL",
        day=2,
        open_px=60 * MICRO,
        high_px=63 * MICRO,
        low_px=46 * MICRO,
        close_px=62 * MICRO,
    )

    ledger.on_bar(bar0)
    # Buy 10 shares on Day 1 with stop @ $90
    ledger.submit_order(
        Order(
            client_order_id="buy-10",
            signal_id="sig-entry",
            instrument_id="AAPL",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            stop_micros=90 * MICRO,
        )
    )
    ledger.on_bar(bar1)
    pos_pre = ledger.get_position("AAPL")
    assert pos_pre.qty_units == 10 * MICRO
    assert pos_pre.cost_basis_micros == 1_002 * MICRO  # $1,000 + $2 fee
    assert pos_pre.gross_cost_basis_micros == 1_000 * MICRO
    assert pos_pre.stop_micros == 90 * MICRO
    equity_pre_split = ledger.equity_micros  # cash ($48,998) + 10*$120 ($1,200)
    assert equity_pre_split == 50_198 * MICRO

    # Also submit a pending add-on BUY order for 5 pre-split shares (with stop $88)
    # to verify pending order qty & stop rescaling before open fills!
    ledger.submit_order(
        Order(
            client_order_id="addon-5",
            signal_id="sig-addon",
            instrument_id="AAPL",
            side="BUY",
            qty_units=5 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar1.bar_ts_close,
            earliest_fill_bar_ts=bar2.bar_ts_open + DAY_US,  # waits for Day 3
            stop_micros=88 * MICRO,
        )
    )

    split = SplitAction(
        instrument_id="AAPL",
        ex_date_ts=bar2.bar_ts_open,
        numerator=2,
        denominator=1,
    )
    # Verify explicit apply_corporate_actions continuity right at ex-date open
    # (before bar2 close mark!) on a shadow ledger first, and via Phase 0 on main.
    res2 = ledger.on_bar(bar2, corporate_actions=[split])
    assert res2.fills == ()  # stop rescaled to $45 -> $46 low did NOT trigger!
    assert res2.rejects == ()

    pos_post = ledger.get_position("AAPL")
    assert pos_post.qty_units == 20 * MICRO  # doubled
    assert pos_post.cost_basis_micros == 1_002 * MICRO  # total basis unchanged
    assert pos_post.gross_cost_basis_micros == 1_000 * MICRO  # gross basis unchanged
    assert pos_post.stop_micros == 45 * MICRO  # rescaled by 1/2
    # Basis per share halved: $100.20 -> $50.10 (gross $100 -> $50)
    assert pos_post.cost_basis_micros * MICRO // pos_post.qty_units == 50_100_000
    assert pos_post.gross_cost_basis_micros * MICRO // pos_post.qty_units == 50 * MICRO

    # Pending order rescaled: 5 -> 10 shares, stop $88 -> $44
    assert len(ledger.open_orders) == 1
    rescaled_ord = ledger.open_orders[0]
    assert rescaled_ord.client_order_id == "addon-5"
    assert rescaled_ord.qty_units == 10 * MICRO
    assert rescaled_ord.stop_micros == 44 * MICRO

    # Equity at Day 2 open ($60 * 20 = $1,200) was continuous with Day 1 close
    # ($120 * 10 = $1,200); at Day 2 close ($62 * 20 = $1,240), equity = $50,238
    assert ledger.positions_value_micros == 1_240 * MICRO
    assert ledger.equity_micros == 50_238 * MICRO

    split_events = [
        e for e in ledger.events if e.event_type == "CORPORATE_ACTION_SPLIT"
    ]
    assert len(split_events) == 1
    ev = split_events[0]
    assert ev.instrument_id == "AAPL"
    assert ev.payload["old_qty_units"] == 10 * MICRO
    assert ev.payload["new_qty_units"] == 20 * MICRO
    assert ev.payload["cash_in_lieu_micros"] == 0
    assert ev.payload["old_stop_micros"] == 90 * MICRO
    assert ev.payload["new_stop_micros"] == 45 * MICRO
    assert ev.payload["rescaled_order_ids"] == ("addon-5",)
    _assert_exact_conservation(ledger)

    # Direct apply_corporate_actions() continuity check at ex-date open
    ledger_direct = PortfolioLedger(
        initial_cash_micros=50_000 * MICRO, cost_model=cost_model
    )
    ledger_direct.on_bar(bar0)
    ledger_direct.submit_order(
        _make_order("b1", "AAPL", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger_direct.on_bar(bar1)
    eq_before = ledger_direct.equity_micros
    ledger_direct.apply_corporate_actions([split])
    assert ledger_direct.last_mark_micros["AAPL"] == 60 * MICRO  # $120 / 2
    assert ledger_direct.get_position("AAPL").qty_units == 20 * MICRO
    assert ledger_direct.equity_micros == eq_before  # exact equity continuity!
    _assert_exact_conservation(ledger_direct)


def test_t9_reverse_split_1_for_3_cash_in_lieu_and_basis_conservation() -> None:
    ledger = PortfolioLedger(initial_cash_micros=10_000 * MICRO)
    bar0 = _make_bar("REV", day=0, open_px=9 * MICRO, close_px=9 * MICRO)
    bar1 = _make_bar("REV", day=1, open_px=9 * MICRO, close_px=10 * MICRO)
    # Day 2: 1:3 reverse split (whole-share step); raw open = $30/post-split share
    bar2 = _make_bar("REV", day=2, open_px=30 * MICRO, close_px=33 * MICRO)

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order("b10", "REV", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)
    # Held: 10 shares, basis = $90 ($9/share), cash = $9,910
    assert ledger.get_position("REV").qty_units == 10 * MICRO
    assert ledger.get_position("REV").cost_basis_micros == 90 * MICRO
    assert ledger.cash_micros == 9_910 * MICRO

    # Pending 1-share order rounds to 0 under 1:3 whole-share split -> cancelled!
    ledger.submit_order(
        _make_order(
            "tiny-ord", "REV", "BUY", 1 * MICRO, created_asof_ts=bar1.bar_ts_close
        )
    )

    rev_split = SplitAction(
        instrument_id="REV",
        ex_date_ts=bar2.bar_ts_open,
        numerator=1,
        denominator=3,
        min_qty_step_units=MICRO,  # whole shares
    )
    res2 = ledger.on_bar(bar2, corporate_actions=[rev_split])

    # 10 shares -> 3 post-split shares + cash-in-lieu for 1/3 share @ $30 = $10
    # Removed basis = 1/10 * $90 = $9; remaining basis = $81 ($27/post-split share)
    # Realized PnL from cash-in-lieu = $10 - $9 = +$1
    pos = ledger.get_position("REV")
    assert pos.qty_units == 3 * MICRO
    assert pos.cost_basis_micros == 81 * MICRO
    assert pos.gross_cost_basis_micros == 81 * MICRO
    assert ledger.cash_micros == 9_920 * MICRO  # $9,910 + $10
    assert ledger.realized_pnl_micros == 1 * MICRO
    assert ledger.gross_realized_pnl_micros == 1 * MICRO
    # Unrealized at Day 2 close ($33): 3 * $33 - $81 = $99 - $81 = +$18
    assert ledger.unrealized_pnl_micros == 18 * MICRO
    assert ledger.equity_micros == 10_019 * MICRO

    # Tiny pending order was cancelled in Phase 0
    assert ledger.open_orders == ()
    assert len(res2.cancels) == 1
    assert res2.cancels[0].client_order_id == "tiny-ord"
    assert res2.cancels[0].reason == "split_qty_rounded_to_zero"
    _assert_exact_conservation(ledger)

    # Full liquidation on Day 3 removes exact remaining basis with 0 residual
    bar3 = _make_bar("REV", day=3, open_px=35 * MICRO, close_px=35 * MICRO)
    ledger.submit_signal_exit(
        "REV",
        asof_ts=bar2.bar_ts_close,
        client_order_id="exit-rev",
        signal_id="sig-exit",
    )
    ledger.on_bar(bar3)
    assert "REV" not in ledger.positions
    # Total proceeds = $10 (cash-in-lieu) + $105 (3 * $35) = $115; basis = $90 -> +$25
    assert ledger.realized_pnl_micros == 25 * MICRO
    assert ledger.cash_micros == 10_025 * MICRO
    assert len(ledger.closed_trades) == 1
    assert ledger.closed_trades[0].realized_pnl_micros == 25 * MICRO
    _assert_exact_conservation(ledger)


def test_t9_reverse_split_full_cash_out_and_missing_price_fail_closed() -> None:
    ledger = PortfolioLedger(initial_cash_micros=1_000 * MICRO)
    bar0 = _make_bar("TINY", day=0, open_px=10 * MICRO, close_px=10 * MICRO)
    bar1 = _make_bar("TINY", day=1, open_px=10 * MICRO, close_px=10 * MICRO)
    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order("b1", "TINY", "BUY", 1 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)

    # Calling apply_corporate_actions with fractional remainder & NO price fails closed
    no_px_split = SplitAction(
        instrument_id="TINY",
        ex_date_ts=bar1.bar_ts_close + 1,
        numerator=1,
        denominator=3,
        min_qty_step_units=MICRO,
    )
    seq_before = ledger.event_seq
    with pytest.raises(ValueError, match="cash_in_lieu_px_micros"):
        ledger.apply_corporate_actions([no_px_split])
    assert ledger.event_seq == seq_before
    assert ledger.get_position("TINY").qty_units == 1 * MICRO

    # With explicit cash_in_lieu_px_micros=$36 (post-split share price):
    # 1 pre-split share = 1/3 post-split share -> cash_in_lieu = $12; new_qty = 0
    full_cil_split = SplitAction(
        instrument_id="TINY",
        ex_date_ts=bar1.bar_ts_close + 1,
        numerator=1,
        denominator=3,
        cash_in_lieu_px_micros=36 * MICRO,
        min_qty_step_units=MICRO,
    )
    ledger.apply_corporate_actions([full_cil_split])
    assert "TINY" not in ledger.positions
    assert ledger.cash_micros == 1_002 * MICRO  # $990 + $12
    assert ledger.realized_pnl_micros == 2 * MICRO  # $12 - $10 full basis
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2c: T9 Cash Dividends (Ex-Date Default & Optional Pay-Date Timing)
# ---------------------------------------------------------------------------


def test_t9_cash_dividend_ex_date_eligibility_before_open_fills() -> None:
    ledger = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    bar0 = _make_bar("DIV", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar("DIV", day=1, open_px=100 * MICRO, close_px=100 * MICRO)
    # Day 2 is ex-date ($2.50/share dividend); stock drops $2.50 to $97.50 open
    bar2 = _make_bar("DIV", day=2, open_px=97_500_000, close_px=97_500_000)

    ledger.on_bar(bar0)
    # Enter 10.5 shares on Day 1
    ledger.submit_order(
        _make_order(
            "buy-div", "DIV", "BUY", 10_500_000, created_asof_ts=bar0.bar_ts_close
        )
    )
    ledger.on_bar(bar1)
    assert ledger.cash_micros == 18_950 * MICRO

    # Submit SELL on Day 1 close to exit at Day 2 (ex-date) open!
    # Phase 0 runs BEFORE Phase 1a open SELL fills, so seller MUST receive dividend.
    ledger.submit_signal_exit(
        "DIV",
        asof_ts=bar1.bar_ts_close,
        client_order_id="sell-on-ex",
        signal_id="sig-sell",
    )
    div = DividendAction(
        instrument_id="DIV",
        ex_date_ts=bar2.bar_ts_open,
        cash_per_unit_micros=2_500_000,  # $2.50/share
    )
    ledger.on_bar(bar2, corporate_actions=[div])

    # Exact dividend: (10_500_000 * 2_500_000) // 1_000_000 = 26_250_000 ($26.25)
    assert ledger.dividends_total_micros == 26_250_000
    # Capital loss from ex-date drop: 10.5 * ($97.50 - $100.00) = -$26.25
    assert ledger.realized_pnl_micros == -26_250_000
    # Total equity unchanged ($20,000): -$26.25 capital + $26.25 dividend = $0!
    assert ledger.cash_micros == 20_000 * MICRO
    assert ledger.equity_micros == 20_000 * MICRO
    assert ledger.snapshot().dividends_total_micros == 26_250_000
    assert ledger.finalize_run().dividends_total_micros == 26_250_000
    _assert_exact_conservation(ledger)

    # Buyer entering on ex-date open while flat receives NO dividend!
    ledger_flat = PortfolioLedger(initial_cash_micros=20_000 * MICRO)
    ledger_flat.on_bar(bar1)
    ledger_flat.submit_order(
        _make_order(
            "buy-on-ex", "DIV", "BUY", 10 * MICRO, created_asof_ts=bar1.bar_ts_close
        )
    )
    ledger_flat.on_bar(bar2, corporate_actions=[div])
    assert ledger_flat.dividends_total_micros == 0
    assert ledger_flat.get_position("DIV").qty_units == 10 * MICRO
    div_evs = [
        e for e in ledger_flat.events if e.event_type == "CORPORATE_ACTION_DIVIDEND"
    ]
    assert len(div_evs) == 1
    assert div_evs[0].payload["status"] == "not_eligible"
    assert div_evs[0].payload["amount_micros"] == 0
    _assert_exact_conservation(ledger_flat)


def test_t9_cash_dividend_pay_date_timing_credits_on_pay_date_even_after_exit() -> None:
    ledger = PortfolioLedger(
        initial_cash_micros=10_000 * MICRO,
        dividend_credit_timing="pay_date",
    )
    bar0 = _make_bar("PAY", day=0, open_px=50 * MICRO, close_px=50 * MICRO)
    bar1 = _make_bar("PAY", day=1, open_px=50 * MICRO, close_px=50 * MICRO)
    bar2 = _make_bar("PAY", day=2, open_px=49 * MICRO, close_px=49 * MICRO)
    bar3 = _make_bar("PAY", day=3, open_px=49 * MICRO, close_px=49 * MICRO)
    bar4 = _make_bar("PAY", day=4, open_px=49 * MICRO, close_px=49 * MICRO)

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order("b1", "PAY", "BUY", 100 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)
    assert ledger.cash_micros == 5_000 * MICRO

    # Ex-date is Day 2 open, pay_date is Day 4 open ($1.00/share = $100)
    div = DividendAction(
        instrument_id="PAY",
        ex_date_ts=bar2.bar_ts_open,
        cash_per_unit_micros=1 * MICRO,
        pay_date_ts=bar4.bar_ts_open,
    )
    # Exit position on Day 2 open (after ex-date eligibility!)
    ledger.submit_signal_exit(
        "PAY",
        asof_ts=bar1.bar_ts_close,
        client_order_id="s1",
        signal_id="sig-s1",
    )
    ledger.on_bar(bar2, corporate_actions=[div])

    # Not credited yet on Day 2 -> queued as PendingDividend
    assert ledger.dividends_total_micros == 0
    assert ledger.cash_micros == 9_900 * MICRO  # $5,000 + 100*$49
    assert len(ledger.pending_dividends) == 1
    pending = ledger.pending_dividends[0]
    assert isinstance(pending, PendingDividend)
    assert pending.amount_micros == 100 * MICRO
    assert pending.pay_date_ts == bar4.bar_ts_open
    _assert_exact_conservation(ledger)

    # Day 3: still before pay_date
    ledger.on_bar(bar3)
    assert ledger.dividends_total_micros == 0
    assert len(ledger.pending_dividends) == 1
    _assert_exact_conservation(ledger)

    # Day 4: pay_date reached -> $100 credited automatically in Phase 0!
    ledger.on_bar(bar4)
    assert ledger.pending_dividends == ()
    assert ledger.dividends_total_micros == 100 * MICRO
    assert ledger.cash_micros == 10_000 * MICRO
    assert ledger.equity_micros == 10_000 * MICRO
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2c: T8 Delisting Forced Exit, Haircut, Sensitivity & Unmodelled Actions
# ---------------------------------------------------------------------------


def test_t8_delisting_forced_exit_cancels_orders_rejects_future_and_haircut() -> None:
    cost_model = CostModel(
        cost_model_version="delist-v1",
        commission_per_order_micros=1 * MICRO,
        reg_fee_bps_ppm=100,  # 1 bps on sells
    )

    def run_delist(haircut_ppm: int) -> PortfolioLedger:
        ledger = PortfolioLedger(
            initial_cash_micros=20_000 * MICRO,
            cost_model=cost_model,
            delist_haircut_ppm=haircut_ppm,
        )
        bar0 = _make_bar("DEAD", day=0, open_px=20 * MICRO, close_px=20 * MICRO)
        bar1 = _make_bar("DEAD", day=1, open_px=20 * MICRO, close_px=10 * MICRO)
        bar2_other = _make_bar("LIVE", day=2, open_px=100 * MICRO, close_px=101 * MICRO)

        ledger.on_bar(bar0)
        ledger.submit_order(
            Order(
                client_order_id="buy-dead",
                signal_id="sig-1",
                instrument_id="DEAD",
                side="BUY",
                qty_units=100 * MICRO,
                order_type="MKT_NEXT_OPEN",
                created_asof_ts=bar0.bar_ts_close,
                earliest_fill_bar_ts=bar1.bar_ts_open,
                stop_micros=5 * MICRO,
            )
        )
        ledger.on_bar(bar1)
        assert ledger.get_position("DEAD").stop_micros == 5 * MICRO

        # Queue a pending order for DEAD that should be cancelled upon delisting
        ledger.submit_order(
            _make_order(
                "pending-dead",
                "DEAD",
                "BUY",
                50 * MICRO,
                created_asof_ts=bar1.bar_ts_close,
            )
        )

        # Day 2: DEAD delists (no bar for DEAD; LIVE continues trading)
        delist = DelistingAction(
            instrument_id="DEAD",
            delist_ts=bar2_other.bar_ts_open,
        )
        ledger.process_bars([bar2_other], corporate_actions=[delist])
        _assert_exact_conservation(ledger)
        return ledger

    base = run_delist(haircut_ppm=0)
    haircut_30 = run_delist(haircut_ppm=300_000)  # 30% haircut -> $7.00/share
    haircut_100 = run_delist(haircut_ppm=MICRO)  # 100% haircut -> $0.00 bankruptcy

    # Base (0% haircut): forced exit @ last close ($10)
    assert "DEAD" not in base.positions
    assert "DEAD" in base.delisted_instruments
    assert base.get_position("DEAD") == Position("DEAD", 0, 0, 0)  # stop cleared!
    assert len(base.closed_trades) == 1
    trade = base.closed_trades[0]
    assert trade.exit_reason == "delisted"
    assert trade.instrument_id == "DEAD"
    assert trade.qty_units == 100 * MICRO
    assert trade.exit_proceeds_micros == 1_000 * MICRO  # 100 * $10
    # Pending order cancelled with reason="delisted"
    assert base.open_orders == ()
    assert len(base.cancels) == 1
    assert base.cancels[0].client_order_id == "pending-dead"
    assert base.cancels[0].reason == "delisted"

    # 30% haircut: effective price = ($10 * 700_000) // 1_000_000 = $7.00
    assert haircut_30.closed_trades[0].exit_reason == "delisted"
    assert haircut_30.closed_trades[0].exit_proceeds_micros == 700 * MICRO
    assert haircut_30.fills[-1].px_micros == 7 * MICRO
    assert haircut_30.fills[-1].ref_px_micros == 10 * MICRO
    assert haircut_30.fills[-1].slippage_micros == 300 * MICRO

    # 100% haircut (bankruptcy): effective price = $0.00, exact conservation
    assert haircut_100.fills[-1].px_micros == 0
    assert haircut_100.fills[-1].notional_micros == 0
    assert haircut_100.closed_trades[0].exit_reason == "delisted"
    _assert_exact_conservation(haircut_100)

    # Non-mutating delisting_haircut_sensitivity on base matches 30% & 100% runs!
    hash_before = base.state_hash()
    events_before = base.events_hash()
    sens_30 = base.delisting_haircut_sensitivity(300_000)
    assert isinstance(sens_30, DelistingHaircutSensitivity)
    assert sens_30.adjusted_cash_micros == haircut_30.cash_micros
    assert sens_30.adjusted_equity_micros == haircut_30.equity_micros
    assert sens_30.adjusted_realized_pnl_micros == haircut_30.realized_pnl_micros
    assert base.state_hash() == hash_before
    assert base.events_hash() == events_before

    sens_100 = base.delisting_haircut_sensitivity(MICRO)
    assert sens_100.adjusted_cash_micros == haircut_100.cash_micros
    assert sens_100.adjusted_equity_micros == haircut_100.equity_micros
    assert base.state_hash() == hash_before

    # Subsequent orders for delisted instrument are rejected fail-closed
    asof = base.asof_ts
    assert asof is not None
    reject_ev = base.submit_order(
        _make_order("after-delist", "DEAD", "BUY", 10 * MICRO, created_asof_ts=asof)
    )
    assert reject_ev.event_type == "ORDER_REJECTED"
    assert reject_ev.payload["reason"] == "delisted"
    assert base.open_orders == ()
    assert len(base.rejects) == 1
    assert base.rejects[0].reason == "delisted"
    _assert_exact_conservation(base)


def test_t8_delisting_at_close_of_final_bar_and_no_exit_fees_option() -> None:
    cost_model = CostModel(
        cost_model_version="no-delist-fee",
        commission_per_order_micros=5 * MICRO,
    )
    ledger = PortfolioLedger(
        initial_cash_micros=10_000 * MICRO,
        cost_model=cost_model,
        delist_apply_exit_fees=False,
    )
    bar0 = _make_bar("FIN", day=0, open_px=40 * MICRO, close_px=40 * MICRO)
    bar1 = _make_bar("FIN", day=1, open_px=40 * MICRO, close_px=30 * MICRO)
    ledger.on_bar(bar0)
    ledger.submit_order(
        Order(
            client_order_id="b-fin",
            signal_id="sig-fin",
            instrument_id="FIN",
            side="BUY",
            qty_units=10 * MICRO,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=bar0.bar_ts_close,
            earliest_fill_bar_ts=bar1.bar_ts_open,
            horizon_bars=1,  # would emit horizon exit if not delisted at close!
        )
    )
    # Delist at bar1 close -> trades Day 1 open, closes at Day 1 close ($30), no fees
    delist = DelistingAction(instrument_id="FIN", delist_ts=bar1.bar_ts_close)
    res1 = ledger.on_bar(bar1, corporate_actions=[delist])
    assert len(res1.fills) == 2  # entry BUY + delisting SELL
    assert res1.fills[1].exit_reason == "delisted"
    assert res1.fills[1].px_micros == 30 * MICRO
    assert res1.fills[1].total_fee_micros == 0
    assert ledger.open_orders == ()  # no horizon order created for delisted symbol!
    assert ledger.fees_total_micros == 5 * MICRO  # entry fee only
    assert ledger.closed_trades[0].exit_reason == "delisted"
    _assert_exact_conservation(ledger)


def test_t8_unmodelled_corporate_action_forced_exit_and_summary_reporting() -> None:
    ledger = PortfolioLedger(initial_cash_micros=25_000 * MICRO)
    bar0 = _make_bar("MRGR", day=0, open_px=80 * MICRO, close_px=80 * MICRO)
    bar1 = _make_bar("MRGR", day=1, open_px=80 * MICRO, close_px=95 * MICRO)

    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order(
            "buy-m", "MRGR", "BUY", 20 * MICRO, created_asof_ts=bar0.bar_ts_close
        )
    )
    ledger.on_bar(bar1)
    ledger.submit_order(
        _make_order(
            "pending-m", "MRGR", "BUY", 5 * MICRO, created_asof_ts=bar1.bar_ts_close
        )
    )

    merger = UnmodelledCorporateAction(
        instrument_id="MRGR",
        effective_ts=bar1.bar_ts_close + DAY_US,
        action_type="merger",
        detail="stock-for-stock acquisition into ACQ",
    )
    events = ledger.apply_corporate_actions([merger])
    assert any(e.event_type == "UNMODELLED_CORPORATE_ACTION" for e in events)
    unmod_ev = next(e for e in events if e.event_type == "UNMODELLED_CORPORATE_ACTION")
    assert unmod_ev.payload["unmodelled_corporate_action"] is True
    assert unmod_ev.payload["action_type"] == "merger"
    assert unmod_ev.payload["effective_exit_px_micros"] == 95 * MICRO
    assert unmod_ev.payload["closed_qty_units"] == 20 * MICRO
    assert unmod_ev.payload["cancelled_order_ids"] == ("pending-m",)

    assert "MRGR" not in ledger.positions
    assert "MRGR" in ledger.delisted_instruments
    assert len(ledger.closed_trades) == 1
    assert ledger.closed_trades[0].exit_reason == "delisted"
    assert ledger.closed_trades[0].realized_pnl_micros == 300 * MICRO  # 20 * ($95-$80)

    summary = ledger.finalize_run()
    assert summary.unmodelled_corporate_actions == (merger,)
    assert ledger.unmodelled_corporate_actions == (merger,)

    # Subsequent orders for MRGR rejected fail-closed
    rej_ev = ledger.submit_order(
        _make_order(
            "post-merger",
            "MRGR",
            "BUY",
            1 * MICRO,
            created_asof_ts=merger.effective_ts + 1,
        )
    )
    assert rej_ev.event_type == "ORDER_REJECTED"
    assert rej_ev.payload["reason"] == "delisted"
    _assert_exact_conservation(ledger)


# ---------------------------------------------------------------------------
# P2-2c: T8 Universe Survivorship Check
# ---------------------------------------------------------------------------


def test_t8_validate_universe_survivorship_window_enforcement() -> None:
    start = BASE_TS
    under_two_years = start + TWO_YEARS_US
    over_two_years = start + TWO_YEARS_US + DAY_US

    # <= 2 years with zero delisted symbols passes
    short_check = validate_universe_survivorship(
        ["AAPL", "MSFT"],
        delisted_symbols=[],
        window_start_ts=start,
        window_end_ts=under_two_years,
    )
    assert isinstance(short_check, UniverseSurvivorshipCheck)
    assert short_check.requires_delisted is False
    assert short_check.delisted_symbols == ()

    # > 2 years with zero delisted symbols FAILS CLOSED
    with pytest.raises(ValueError, match="zero delisted symbols"):
        validate_universe_survivorship(
            ["AAPL", "MSFT"],
            delisted_symbols=[],
            window_start_ts=start,
            window_end_ts=over_two_years,
        )

    # > 2 years WITH delisted symbols in universe passes
    long_check = validate_universe_survivorship(
        ["AAPL", "MSFT", "SIVB", "FRC"],
        delisted_symbols=["SIVB", "FRC"],
        window_start_ts=start,
        window_end_ts=over_two_years,
    )
    assert long_check.requires_delisted is True
    assert long_check.total_symbols == 4
    assert long_check.delisted_symbols == ("FRC", "SIVB")

    # Delisted symbol not in universe fails closed
    with pytest.raises(ValueError, match="subset of symbols"):
        validate_universe_survivorship(
            ["AAPL", "MSFT"],
            delisted_symbols=["GHOST"],
            window_start_ts=start,
            window_end_ts=over_two_years,
        )

    # Backwards window fails closed
    with pytest.raises(ValueError, match="window_end_ts"):
        validate_universe_survivorship(
            ["AAPL"],
            delisted_symbols=[],
            window_start_ts=over_two_years,
            window_end_ts=start,
        )


# ---------------------------------------------------------------------------
# P2-2c: Scheduled Corporate Actions, Strict Int-Only & Deep Immutability
# ---------------------------------------------------------------------------


def test_p2_2c_scheduled_corporate_actions_and_deep_payload_immutability() -> None:
    bar0 = _make_bar("SCHED", day=0, open_px=100 * MICRO, close_px=100 * MICRO)
    bar1 = _make_bar("SCHED", day=1, open_px=100 * MICRO, close_px=100 * MICRO)
    bar2 = _make_bar("SCHED", day=2, open_px=50 * MICRO, close_px=50 * MICRO)
    bar3 = _make_bar("SCHED", day=3, open_px=50 * MICRO, close_px=50 * MICRO)

    split = SplitAction(
        "SCHED", ex_date_ts=bar2.bar_ts_open, numerator=2, denominator=1
    )
    div = DividendAction(
        "SCHED", ex_date_ts=bar2.bar_ts_open, cash_per_unit_micros=500_000
    )
    delist = DelistingAction("SCHED", delist_ts=bar3.bar_ts_open)

    ledger = PortfolioLedger(
        initial_cash_micros=10_000 * MICRO,
        corporate_actions=[delist, div, split],  # deliberately unsorted
    )
    ledger.on_bar(bar0)
    ledger.submit_order(
        _make_order("b1", "SCHED", "BUY", 10 * MICRO, created_asof_ts=bar0.bar_ts_close)
    )
    ledger.on_bar(bar1)
    ledger.on_bar(bar2)
    # Split (2:1) ran first -> 20 shares, then dividend ($0.50 * 20 = $10)!
    assert ledger.get_position("SCHED").qty_units == 20 * MICRO
    assert ledger.dividends_total_micros == 10 * MICRO

    ledger.on_bar(bar3)
    assert "SCHED" not in ledger.positions
    assert "SCHED" in ledger.delisted_instruments
    _assert_exact_conservation(ledger)

    # Verify deep payload immutability on all corporate-action events
    ca_types = {
        "CORPORATE_ACTION_SPLIT",
        "CORPORATE_ACTION_DIVIDEND",
        "CORPORATE_ACTION_DELISTING",
    }
    ca_events = [e for e in ledger.events if e.event_type in ca_types]
    assert {e.event_type for e in ca_events} == ca_types
    for ev in ca_events:
        assert isinstance(ev.payload, MappingProxyType)
        with pytest.raises(TypeError):
            ev.payload["tamper"] = 1  # type: ignore[index]
        for val in ev.payload.values():
            assert not isinstance(val, (list, dict, set))


@pytest.mark.parametrize(
    "bad_value",
    (1.0, 0.5, Decimal("1"), True, False, _IntSubclass(1), "1"),
)
def test_p2_2c_strict_int_rejects_non_builtin_int_on_actions_and_helpers(
    bad_value: Any,
) -> None:
    with pytest.raises(TypeError):
        SplitAction("A", ex_date_ts=BASE_TS, numerator=bad_value, denominator=1)
    with pytest.raises(TypeError):
        SplitAction("A", ex_date_ts=BASE_TS, numerator=2, denominator=bad_value)
    with pytest.raises(TypeError):
        SplitAction(
            "A",
            ex_date_ts=BASE_TS,
            numerator=2,
            denominator=1,
            cash_in_lieu_px_micros=bad_value,
        )
    with pytest.raises(TypeError):
        SplitAction(
            "A",
            ex_date_ts=BASE_TS,
            numerator=2,
            denominator=1,
            min_qty_step_units=bad_value,
        )
    with pytest.raises(TypeError):
        DividendAction("A", ex_date_ts=BASE_TS, cash_per_unit_micros=bad_value)
    with pytest.raises(TypeError):
        DividendAction(
            "A", ex_date_ts=BASE_TS, cash_per_unit_micros=100, pay_date_ts=bad_value
        )
    with pytest.raises(TypeError):
        DelistingAction("A", delist_ts=BASE_TS, delisting_price_micros=bad_value)
    with pytest.raises(TypeError):
        DelistingAction("A", delist_ts=BASE_TS, delist_haircut_ppm=bad_value)
    with pytest.raises(TypeError):
        UnmodelledCorporateAction(
            "A", effective_ts=BASE_TS, exit_price_micros=bad_value
        )
    with pytest.raises(TypeError):
        ExecutionConfig(delist_haircut_ppm=bad_value)
    with pytest.raises(TypeError):
        validate_universe_survivorship(
            ["A"],
            delisted_symbols=[],
            window_start_ts=bad_value,
            window_end_ts=BASE_TS + DAY_US,
        )
    ledger = PortfolioLedger(initial_cash_micros=1_000)
    with pytest.raises(TypeError):
        ledger.delisting_haircut_sensitivity(bad_value)


def test_p2_2c_domain_invariants_rejected() -> None:
    with pytest.raises(ValueError):
        SplitAction("A", ex_date_ts=BASE_TS, numerator=0, denominator=1)
    with pytest.raises(ValueError):
        SplitAction("A", ex_date_ts=BASE_TS, numerator=2, denominator=0)
    with pytest.raises(ValueError):
        SplitAction(
            "A", ex_date_ts=BASE_TS, numerator=2, denominator=1, min_qty_step_units=0
        )
    with pytest.raises(ValueError):
        SplitAction(
            "A",
            ex_date_ts=BASE_TS,
            numerator=2,
            denominator=1,
            cash_in_lieu_px_micros=0,
        )
    with pytest.raises(ValueError):
        DividendAction("A", ex_date_ts=BASE_TS, cash_per_unit_micros=0)
    with pytest.raises(ValueError):
        DividendAction(
            "A",
            ex_date_ts=BASE_TS + 10,
            cash_per_unit_micros=100,
            pay_date_ts=BASE_TS + 9,
        )
    with pytest.raises(ValueError):
        DelistingAction("A", delist_ts=BASE_TS, delisting_price_micros=-1)
    with pytest.raises(ValueError):
        DelistingAction("A", delist_ts=BASE_TS, delist_haircut_ppm=-1)
    with pytest.raises(ValueError):
        DelistingAction("A", delist_ts=BASE_TS, delist_haircut_ppm=MICRO + 1)
    with pytest.raises(ValueError):
        ExecutionConfig(dividend_credit_timing="record_date")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ExecutionConfig(delist_haircut_ppm=MICRO + 1)
    with pytest.raises(ValueError):
        UnmodelledCorporateAction("A", effective_ts=BASE_TS, exit_price_micros=-1)

    # Duplicate delisting on already-delisted symbol fails closed
    ledger = PortfolioLedger(initial_cash_micros=1_000 * MICRO)
    ledger.apply_corporate_actions([DelistingAction("X", delist_ts=BASE_TS)])
    with pytest.raises(ValueError, match="already delisted"):
        ledger.apply_corporate_actions([DelistingAction("X", delist_ts=BASE_TS + 1)])
    with pytest.raises(ValueError, match="already delisted"):
        ledger.apply_corporate_actions(
            [DividendAction("X", ex_date_ts=BASE_TS + 1, cash_per_unit_micros=100)]
        )


# ---------------------------------------------------------------------------
# P2-2c: T6 Conservation & T7 Determinism with Mixed Corporate Actions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", (3, 19, 77, 20261221))
def test_p2_2c_seeded_corporate_actions_conservation_and_determinism(
    seed: int,
) -> None:
    def run_once(*, reverse_inputs: bool) -> PortfolioLedger:
        rng = random.Random(seed)
        instruments = ["AAA", "BBB", "CCC", "DDD"]
        alive = set(instruments)
        cost_model = CostModel(
            cost_model_version=f"p2-2c-{seed}",
            commission_per_order_micros=rng.choice((0, 500_000)),
            commission_bps_ppm=rng.choice((0, 100)),
            half_spread_bps_ppm=rng.choice((0, 150)),
            slippage_bps_ppm=rng.choice((0, 100)),
            reg_fee_bps_ppm=rng.choice((0, 28)),
        )
        ledger = PortfolioLedger(
            initial_cash_micros=200_000 * MICRO,
            cost_model=cost_model,
            participation_cap_ppm=rng.choice((None, 250_000)),
            default_carry_bars=rng.choice((0, 1)),
            dividend_credit_timing=rng.choice(("ex_date", "pay_date")),
            delist_haircut_ppm=rng.choice((0, 200_000, 500_000)),
        )
        prices = {sym: rng.randint(40, 200) * MICRO for sym in instruments}
        order_counter = 0

        for day in range(25):
            day_open_ts = BASE_TS + day * DAY_US
            actions: list[CorporateAction] = []

            # Occasionally apply splits, dividends, delistings, or unmodelled actions
            if day >= 2:
                for sym in sorted(alive):
                    roll = rng.random()
                    if roll < 0.08:
                        num, den = rng.choice(((2, 1), (3, 2), (1, 3), (1, 2)))
                        prices[sym] = max(
                            2 * MICRO, round_half_to_even(prices[sym] * den, num)
                        )
                        actions.append(
                            SplitAction(
                                instrument_id=sym,
                                ex_date_ts=day_open_ts,
                                numerator=num,
                                denominator=den,
                                min_qty_step_units=rng.choice((1, MICRO)),
                            )
                        )
                    elif roll < 0.20:
                        pay_ts = day_open_ts + rng.randint(0, 3) * DAY_US
                        actions.append(
                            DividendAction(
                                instrument_id=sym,
                                ex_date_ts=day_open_ts,
                                cash_per_unit_micros=rng.randint(100_000, 3 * MICRO),
                                pay_date_ts=pay_ts,
                            )
                        )
                    elif roll < 0.23 and len(alive) > 1 and day >= 5:
                        if rng.random() < 0.65:
                            actions.append(
                                DelistingAction(
                                    instrument_id=sym,
                                    delist_ts=day_open_ts,
                                )
                            )
                        else:
                            actions.append(
                                UnmodelledCorporateAction(
                                    instrument_id=sym,
                                    effective_ts=day_open_ts,
                                    action_type=rng.choice(("merger", "spin-off")),
                                )
                            )
                        alive.remove(sym)

            batch: list[MarketBar] = []
            for sym in sorted(alive):
                op = max(2 * MICRO, prices[sym] + rng.randint(-8, 8) * MICRO)
                cl = max(2 * MICRO, op + rng.randint(-8, 8) * MICRO)
                hi = max(op, cl) + rng.randint(0, 3 * MICRO)
                lo = max(
                    1 * MICRO,
                    min(op, cl)
                    - rng.randint(0, min(6 * MICRO, min(op, cl) - 1 * MICRO)),
                )
                prices[sym] = cl
                batch.append(
                    _make_bar(
                        sym,
                        day=day,
                        open_px=op,
                        high_px=hi,
                        low_px=lo,
                        close_px=cl,
                        volume_units=rng.randint(100, 800) * MICRO,
                    )
                )

            if reverse_inputs:
                batch.reverse()
                actions.reverse()
            asof = batch[0].bar_ts_close
            ledger.process_bars(batch, asof_ts=asof, corporate_actions=actions)
            _assert_exact_conservation(ledger)

            for sym in sorted(alive):
                held = ledger.get_position(sym).qty_units
                if held == 0 and rng.random() < 0.5:
                    order_counter += 1
                    ledger.submit_order(
                        Order(
                            client_order_id=f"c2c-b-{seed}-{order_counter}",
                            signal_id=f"sig-{order_counter}",
                            instrument_id=sym,
                            side="BUY",
                            qty_units=rng.randint(2, 30) * MICRO,
                            order_type="MKT_NEXT_OPEN",
                            created_asof_ts=asof,
                            earliest_fill_bar_ts=asof + 1,
                            stop_micros=max(1 * MICRO, prices[sym] - 10 * MICRO),
                            horizon_bars=rng.choice((None, 2, 4)),
                        )
                    )
                elif held > 0 and rng.random() < 0.3:
                    order_counter += 1
                    ledger.submit_signal_exit(
                        sym,
                        asof_ts=asof,
                        client_order_id=f"c2c-s-{seed}-{order_counter}",
                        signal_id=f"sig-{order_counter}",
                        qty_units=held if rng.random() < 0.7 else max(1, held // 2),
                    )

        summary = ledger.finalize_run()
        assert summary.dividends_total_micros == ledger.dividends_total_micros
        assert summary.trades == ledger.closed_trade_count
        hash_before = ledger.state_hash()
        _ = ledger.delisting_haircut_sensitivity(400_000)
        assert ledger.state_hash() == hash_before
        _assert_exact_conservation(ledger)
        return ledger

    run_fwd = run_once(reverse_inputs=False)
    run_rev = run_once(reverse_inputs=True)
    assert run_fwd.events_hash() == run_rev.events_hash()
    assert run_fwd.state_hash() == run_rev.state_hash()
    assert run_fwd.closed_trades == run_rev.closed_trades
    assert run_fwd.dividends_total_micros == run_rev.dividends_total_micros


@settings(max_examples=30, deadline=None)
@given(
    initial_cash=st.integers(min_value=20_000 * MICRO, max_value=200_000 * MICRO),
    timing=st.sampled_from(("ex_date", "pay_date")),
    haircut_ppm=st.sampled_from((0, 250_000, 500_000, MICRO)),
    steps=st.lists(
        st.tuples(
            st.sampled_from(("A", "B")),
            st.integers(min_value=10 * MICRO, max_value=150 * MICRO),
            st.integers(min_value=10 * MICRO, max_value=150 * MICRO),
            st.sampled_from(
                ("BUY", "SELL", "SPLIT_2_1", "SPLIT_1_3", "DIV", "DELIST", "NONE")
            ),
            st.integers(min_value=1 * MICRO, max_value=20 * MICRO),
        ),
        min_size=2,
        max_size=12,
    ),
)
def test_p2_2c_hypothesis_corporate_actions_conservation_and_replay(
    initial_cash: int,
    timing: str,
    haircut_ppm: int,
    steps: list[tuple[str, int, int, str, int]],
) -> None:
    def run_replay() -> PortfolioLedger:
        cost_model = CostModel(
            cost_model_version="hyp-p2-2c",
            commission_per_order_micros=100_000,
            half_spread_bps_ppm=100,
            reg_fee_bps_ppm=20,
        )
        ledger = PortfolioLedger(
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
            dividend_credit_timing=timing,  # type: ignore[arg-type]
            delist_haircut_ppm=haircut_ppm,
        )
        delisted: set[str] = set()
        for idx, (sym, op, cl, kind, qty) in enumerate(steps):
            day_open = BASE_TS + idx * DAY_US
            actions: list[CorporateAction] = []
            if sym not in delisted:
                if kind == "SPLIT_2_1":
                    actions.append(SplitAction(sym, day_open, 2, 1))
                elif kind == "SPLIT_1_3":
                    actions.append(
                        SplitAction(sym, day_open, 1, 3, min_qty_step_units=MICRO)
                    )
                elif kind == "DIV":
                    actions.append(
                        DividendAction(
                            sym,
                            day_open,
                            cash_per_unit_micros=500_000,
                            pay_date_ts=day_open + DAY_US,
                        )
                    )
                elif kind == "DELIST" and idx >= 1:
                    actions.append(DelistingAction(sym, day_open))
                    delisted.add(sym)

            bar = _make_bar(sym, day=idx, open_px=op, close_px=cl)
            ledger.on_bar(bar, asof_ts=bar.bar_ts_close, corporate_actions=actions)
            _assert_exact_conservation(ledger)

            if sym not in delisted:
                if kind == "BUY":
                    ledger.submit_order(
                        _make_order(
                            f"hb-{idx}",
                            sym,
                            "BUY",
                            qty,
                            created_asof_ts=bar.bar_ts_close,
                        )
                    )
                elif kind == "SELL":
                    ledger.submit_signal_exit(
                        sym,
                        asof_ts=bar.bar_ts_close,
                        client_order_id=f"hs-{idx}",
                        signal_id=f"hsig-{idx}",
                    )
        ledger.finalize_run()
        _assert_exact_conservation(ledger)
        return ledger

    r1 = run_replay()
    r2 = run_replay()
    assert r1.events_hash() == r2.events_hash()
    assert r1.state_hash() == r2.state_hash()
