"""Unit and property tests for PortfolioLedger core (P2-2a: T2, T5, T6)."""

from __future__ import annotations

import random
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jev_trading_lab.ledger import (
    MICRO,
    Bar,
    ConservationError,
    CostModel,
    Fill,
    LedgerEvent,
    MarketBar,
    Order,
    OrderReject,
    PortfolioLedger,
    Position,
    ceil_div,
    round_half_to_even,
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
        - snap.llm_cost_total_micros
    )
    rhs_gross = (
        snap.gross_realized_pnl_micros
        + snap.gross_unrealized_pnl_micros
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
