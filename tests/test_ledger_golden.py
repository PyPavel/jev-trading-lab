"""Golden PnL exact-match (T4) and determinism (T7) tests (P2-2d)."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from jev_trading_lab.ledger import (
    MICRO,
    BarResult,
    CorporateAction,
    CostModel,
    DelistingAction,
    DividendAction,
    EndOfRunSummary,
    ExecutionConfig,
    MarketBar,
    Order,
    PortfolioLedger,
    SplitAction,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "golden_pnl_fixture.json"


def _load_fixture() -> dict[str, Any]:
    with FIXTURE_PATH.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    assert isinstance(data, dict)
    return data


def _assert_exact_int(actual: object, expected: object, label: str) -> None:
    assert type(actual) is int, (
        f"{label}: actual must be built-in int, got {type(actual)}"
    )
    assert type(expected) is int, (
        f"{label}: expected must be built-in int, got {type(expected)}"
    )
    assert actual == expected, f"{label}: actual={actual} != expected={expected}"


def _assert_exact_optional_int(actual: object, expected: object, label: str) -> None:
    if expected is None:
        assert actual is None, f"{label}: expected None, got {actual!r}"
    else:
        _assert_exact_int(actual, expected, label)


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), f"float forbidden in golden fixture at {path}"
    if isinstance(value, Mapping):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _rhte_pure(numerator: int, denominator: int) -> int:
    """Independent half-to-even integer division for fixture self-consistency checks."""
    sign = -1 if numerator < 0 else 1
    abs_num = -numerator if numerator < 0 else numerator
    quotient, remainder = divmod(abs_num, denominator)
    twice_rem = remainder * 2
    if twice_rem > denominator or (twice_rem == denominator and (quotient & 1) == 1):
        quotient += 1
    return sign * quotient


def _ceil_div_pure(numerator: int, denominator: int) -> int:
    """Independent ceiling integer division for fixture self-consistency checks."""
    return (numerator + denominator - 1) // denominator


def _build_corporate_actions(
    raw_actions: Sequence[Mapping[str, Any]],
) -> list[CorporateAction]:
    actions: list[CorporateAction] = []
    for spec in raw_actions:
        kind = spec["kind"]
        if kind == "split":
            actions.append(
                SplitAction(
                    instrument_id=spec["instrument_id"],
                    ex_date_ts=spec["ex_date_ts"],
                    numerator=spec["numerator"],
                    denominator=spec["denominator"],
                    cash_in_lieu_px_micros=spec.get("cash_in_lieu_px_micros"),
                    min_qty_step_units=spec.get("min_qty_step_units", 1),
                )
            )
        elif kind == "dividend":
            actions.append(
                DividendAction(
                    instrument_id=spec["instrument_id"],
                    ex_date_ts=spec["ex_date_ts"],
                    cash_per_unit_micros=spec["cash_per_unit_micros"],
                    pay_date_ts=spec.get("pay_date_ts"),
                )
            )
        elif kind == "delisting":
            actions.append(
                DelistingAction(
                    instrument_id=spec["instrument_id"],
                    delist_ts=spec["delist_ts"],
                    delisting_price_micros=spec.get("delisting_price_micros"),
                    delist_haircut_ppm=spec.get("delist_haircut_ppm"),
                    reason=spec.get("reason", "delisted"),
                )
            )
        else:
            raise AssertionError(f"unsupported corporate action kind: {kind!r}")
    return actions


def _build_bars(raw_bars: Sequence[Mapping[str, Any]]) -> list[MarketBar]:
    return [
        MarketBar(
            instrument_id=bar["instrument_id"],
            bar_ts_open=bar["bar_ts_open"],
            bar_ts_close=bar["bar_ts_close"],
            available_ts=bar["available_ts"],
            open_micros=bar["open_micros"],
            high_micros=bar["high_micros"],
            low_micros=bar["low_micros"],
            close_micros=bar["close_micros"],
            volume_units=bar["volume_units"],
            price_adjustment=bar["price_adjustment"],
            adjusted=bar["adjusted"],
        )
        for bar in raw_bars
    ]


def _build_order(spec: Mapping[str, Any]) -> Order:
    return Order(
        client_order_id=spec["client_order_id"],
        signal_id=spec["signal_id"],
        instrument_id=spec["instrument_id"],
        side=spec["side"],
        qty_units=spec["qty_units"],
        order_type=spec["order_type"],
        created_asof_ts=spec["created_asof_ts"],
        earliest_fill_bar_ts=spec["earliest_fill_bar_ts"],
        exit_reason=spec.get("exit_reason"),
        stop_micros=spec.get("stop_micros"),
        horizon_bars=spec.get("horizon_bars"),
        tif=spec.get("tif", "DAY"),
        carry_bars=spec.get("carry_bars"),
    )


def replay_golden_fixture(
    fixture: Mapping[str, Any],
    *,
    bar_permutation: str = "original",
    shuffle_seed: int | None = None,
) -> tuple[PortfolioLedger, EndOfRunSummary, list[tuple[BarResult, ...]]]:
    """Replay the golden fixture through PortfolioLedger with optional bar ordering."""
    cm_spec = fixture["cost_model"]
    cost_model = CostModel(
        cost_model_version=cm_spec["cost_model_version"],
        commission_per_order_micros=cm_spec["commission_per_order_micros"],
        commission_per_unit_micros=cm_spec["commission_per_unit_micros"],
        commission_bps_ppm=cm_spec["commission_bps_ppm"],
        half_spread_bps_ppm=cm_spec["half_spread_bps_ppm"],
        slippage_bps_ppm=cm_spec["slippage_bps_ppm"],
        impact_coeff_ppm=cm_spec["impact_coeff_ppm"],
        reg_fee_bps_ppm=cm_spec["reg_fee_bps_ppm"],
        rounding=cm_spec["rounding"],
    )
    ec_spec = fixture["execution_config"]
    exec_config = ExecutionConfig(
        participation_cap_ppm=ec_spec["participation_cap_ppm"],
        default_carry_bars=ec_spec["default_carry_bars"],
        dividend_credit_timing=ec_spec["dividend_credit_timing"],
        delist_haircut_ppm=ec_spec["delist_haircut_ppm"],
        delist_apply_exit_fees=ec_spec["delist_apply_exit_fees"],
    )
    ledger = PortfolioLedger(
        initial_cash_micros=fixture["initial_cash_micros"],
        cost_model=cost_model,
        execution_config=exec_config,
    )

    rng = random.Random(shuffle_seed) if shuffle_seed is not None else None
    step_results: list[tuple[BarResult, ...]] = []

    for step in fixture["steps"]:
        bars = _build_bars(step["bars"])
        actions = _build_corporate_actions(step["corporate_actions"])
        if bar_permutation == "reversed":
            bars.reverse()
            actions.reverse()
        elif bar_permutation == "shuffle":
            assert rng is not None
            rng.shuffle(bars)
            rng.shuffle(actions)
        elif bar_permutation != "original":
            raise ValueError(f"unknown bar_permutation: {bar_permutation!r}")

        results = ledger.process_bars(
            bars,
            asof_ts=step["asof_ts"],
            corporate_actions=actions,
        )
        step_results.append(results)

        for order_spec in step["orders_submitted_at_close"]:
            ledger.submit_order(_build_order(order_spec))

    summary = ledger.finalize_run()
    return ledger, summary, step_results


def _assert_t6_conservation(ledger: PortfolioLedger, step_label: str) -> None:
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
    _assert_exact_int(lhs, rhs_net, f"{step_label} T6 net conservation")
    _assert_exact_int(lhs, rhs_gross, f"{step_label} T6 gross conservation")


# ---------------------------------------------------------------------------
# Fixture Self-Consistency (pure arithmetic check without calling PortfolioLedger)
# ---------------------------------------------------------------------------


def test_golden_fixture_self_consistency_without_ledger() -> None:
    """Verify every hand-computed number in golden_pnl_fixture.json independently."""
    fixture = _load_fixture()
    _assert_no_floats(fixture)

    cm = fixture["cost_model"]
    ec = fixture["execution_config"]
    micro = fixture["units"]["micro_scale"]
    _assert_exact_int(micro, 1_000_000, "units.micro_scale")

    initial_cash = fixture["initial_cash_micros"]
    _assert_exact_int(initial_cash, initial_cash, "initial_cash_micros")

    running_cash = initial_cash
    running_realized = 0
    running_gross_realized = 0
    running_fees = 0
    running_slippage = 0
    running_dividends = 0
    running_positions: dict[str, dict[str, int | None]] = {}
    seen_exit_reasons: set[str] = set()
    has_gap_down_stop = False
    has_regular_stop = False

    for step in fixture["steps"]:
        day = step["day"]
        bars_by_sym = {bar["instrument_id"]: bar for bar in step["bars"]}
        for bar in step["bars"]:
            assert bar["price_adjustment"] == "raw"
            assert bar["adjusted"] is False

        # Apply Phase 0 corporate actions to independent position tracker
        for action in step["corporate_actions"]:
            kind = action["kind"]
            sym = action["instrument_id"]
            if kind == "split" and sym in running_positions:
                p = running_positions[sym]
                assert p["qty"] is not None
                p["qty"] = (p["qty"] * action["numerator"]) // action["denominator"]
                if p["stop"] is not None:
                    p["stop"] = _rhte_pure(
                        p["stop"] * action["denominator"], action["numerator"]
                    )
            elif kind == "dividend":
                p = running_positions[sym]
                assert p["qty"] is not None
                expected_div = (p["qty"] * action["cash_per_unit_micros"]) // micro
                _assert_exact_int(
                    step["expected_dividends_credited_micros"],
                    expected_div,
                    f"day {day} dividend formula",
                )

        div_credited = step["expected_dividends_credited_micros"]
        running_cash += div_credited
        running_dividends += div_credited

        # Verify split equity continuity directly from fixture values
        for split_ev in step.get("expected_split_events", []):
            pre_val = split_ev["old_qty_units"] * split_ev["old_mark_micros"]
            post_val = split_ev["new_qty_units"] * split_ev["new_mark_micros"]
            _assert_exact_int(post_val, pre_val, f"day {day} split equity continuity")
            _assert_exact_int(
                split_ev["new_qty_units"],
                split_ev["old_qty_units"]
                * split_ev["numerator"]
                // split_ev["denominator"],
                f"day {day} split qty",
            )
            _assert_exact_int(
                split_ev["new_stop_micros"],
                _rhte_pure(
                    split_ev["old_stop_micros"] * split_ev["denominator"],
                    split_ev["numerator"],
                ),
                f"day {day} split stop",
            )

        for idx, fill in enumerate(step["expected_fills"]):
            sym = fill["instrument_id"]
            lbl = f"day {day} fill[{idx}] {sym} {fill['side']}"
            assert isinstance(fill["formula"], str) and fill["formula"].strip()
            qty = fill["qty_units"]
            ref_px = fill["ref_px_micros"]
            px = fill["px_micros"]
            notional = fill["notional_micros"]
            comm = fill["commission_micros"]
            reg = fill["reg_fee_micros"]
            total_fee = fill["total_fee_micros"]
            slip = fill["slippage_micros"]

            _assert_exact_int(notional, _rhte_pure(qty * px, micro), f"{lbl} notional")
            ref_notional = _rhte_pure(qty * ref_px, micro)
            expected_comm = _ceil_div_pure(
                cm["commission_per_order_micros"] * micro
                + cm["commission_per_unit_micros"] * qty
                + cm["commission_bps_ppm"] * notional,
                micro,
            )
            _assert_exact_int(comm, expected_comm, f"{lbl} commission")

            if fill["side"] == "BUY":
                _assert_exact_int(reg, 0, f"{lbl} buy reg_fee")
                _assert_exact_int(slip, notional - ref_notional, f"{lbl} buy slip")
                bar = bars_by_sym[sym]
                vol = bar["volume_units"]
                adv = _ceil_div_pure(
                    ref_px
                    * (
                        (cm["half_spread_bps_ppm"] + cm["slippage_bps_ppm"]) * vol
                        + cm["impact_coeff_ppm"] * qty
                    ),
                    micro * vol,
                )
                _assert_exact_int(px, ref_px + adv, f"{lbl} buy fill px")
                debit = notional + total_fee
                running_cash -= debit
                if sym not in running_positions:
                    running_positions[sym] = {
                        "qty": qty,
                        "basis": debit,
                        "gross_basis": notional,
                        "stop": None,
                    }
                else:
                    p = running_positions[sym]
                    assert p["qty"] is not None
                    assert p["basis"] is not None
                    assert p["gross_basis"] is not None
                    p["qty"] += qty
                    p["basis"] += debit
                    p["gross_basis"] += notional
            else:
                expected_reg = _ceil_div_pure(cm["reg_fee_bps_ppm"] * notional, micro)
                _assert_exact_int(reg, expected_reg, f"{lbl} sell reg_fee")
                _assert_exact_int(slip, ref_notional - notional, f"{lbl} sell slip")
                p = running_positions[sym]
                assert p["qty"] is not None
                assert p["basis"] is not None
                assert p["gross_basis"] is not None
                if fill["exit_reason"] == "delisted":
                    eff_px = (ref_px * (micro - ec["delist_haircut_ppm"])) // micro
                    _assert_exact_int(px, eff_px, f"{lbl} delist px")
                else:
                    bar = bars_by_sym[sym]
                    vol = bar["volume_units"]
                    adv = _ceil_div_pure(
                        ref_px
                        * (
                            (cm["half_spread_bps_ppm"] + cm["slippage_bps_ppm"]) * vol
                            + cm["impact_coeff_ppm"] * qty
                        ),
                        micro * vol,
                    )
                    _assert_exact_int(px, ref_px - adv, f"{lbl} sell fill px")
                    if fill["exit_reason"] == "stop":
                        stop_px = p["stop"]
                        assert stop_px is not None
                        expected_ref = min(bar["open_micros"], stop_px)
                        _assert_exact_int(ref_px, expected_ref, f"{lbl} stop ref_px")
                        if bar["open_micros"] < stop_px:
                            has_gap_down_stop = True
                        else:
                            assert bar["low_micros"] <= stop_px
                            has_regular_stop = True

                if qty == p["qty"]:
                    exp_rem_basis = p["basis"]
                    exp_rem_gross = p["gross_basis"]
                    del running_positions[sym]
                else:
                    exp_rem_basis = _rhte_pure(p["basis"] * qty, p["qty"])
                    exp_rem_gross = _rhte_pure(p["gross_basis"] * qty, p["qty"])
                    p["qty"] -= qty
                    p["basis"] -= exp_rem_basis
                    p["gross_basis"] -= exp_rem_gross

                _assert_exact_int(
                    fill["removed_cost_basis_micros"],
                    exp_rem_basis,
                    f"{lbl} removed_cost_basis",
                )
                _assert_exact_int(
                    fill["removed_gross_cost_basis_micros"],
                    exp_rem_gross,
                    f"{lbl} removed_gross_cost_basis",
                )
                _assert_exact_int(
                    fill["realized_pnl_delta_micros"],
                    notional - exp_rem_basis - total_fee,
                    f"{lbl} realized_pnl_delta",
                )
                _assert_exact_int(
                    fill["gross_realized_pnl_delta_micros"],
                    notional - exp_rem_gross,
                    f"{lbl} gross_realized_pnl_delta",
                )
                running_cash += notional - total_fee
                running_realized += fill["realized_pnl_delta_micros"]
                running_gross_realized += fill["gross_realized_pnl_delta_micros"]
                seen_exit_reasons.add(fill["exit_reason"])

            _assert_exact_int(total_fee, comm + reg, f"{lbl} total_fee")
            running_fees += total_fee
            running_slippage += slip

        # Sync stop metadata from submitted snapshot positions after checking qty/basis
        snap = step["expected_snapshot"]
        assert sorted(running_positions) == [
            pos["instrument_id"] for pos in snap["positions"]
        ]
        for pos in snap["positions"]:
            p = running_positions[pos["instrument_id"]]
            _assert_exact_int(pos["qty_units"], p["qty"], f"day {day} tracker qty")
            _assert_exact_int(
                pos["cost_basis_micros"], p["basis"], f"day {day} tracker basis"
            )
            _assert_exact_int(
                pos["gross_cost_basis_micros"],
                p["gross_basis"],
                f"day {day} tracker gross_basis",
            )
            p["stop"] = pos["stop_micros"]
        _assert_exact_int(snap["cash_micros"], running_cash, f"day {day} cash")
        _assert_exact_int(
            snap["realized_pnl_micros"], running_realized, f"day {day} realized"
        )
        _assert_exact_int(
            snap["gross_realized_pnl_micros"],
            running_gross_realized,
            f"day {day} gross_realized",
        )
        _assert_exact_int(
            snap["fees_total_micros"], running_fees, f"day {day} fees_total"
        )
        _assert_exact_int(
            snap["slippage_total_micros"], running_slippage, f"day {day} slippage_total"
        )
        _assert_exact_int(
            snap["dividends_total_micros"], running_dividends, f"day {day} dividends"
        )

        # Position mark-to-close sums
        pv_sum = 0
        unr_sum = 0
        gunr_sum = 0
        for pos in snap["positions"]:
            mv = _rhte_pure(pos["qty_units"] * pos["mark_px_micros"], micro)
            _assert_exact_int(pos["market_value_micros"], mv, f"day {day} pos mv")
            _assert_exact_int(
                pos["unrealized_pnl_micros"],
                mv - pos["cost_basis_micros"],
                f"day {day} pos unrealized",
            )
            pv_sum += mv
            unr_sum += mv - pos["cost_basis_micros"]
            gunr_sum += mv - pos["gross_cost_basis_micros"]

        _assert_exact_int(snap["positions_value_micros"], pv_sum, f"day {day} pv")
        _assert_exact_int(snap["unrealized_pnl_micros"], unr_sum, f"day {day} unr")
        _assert_exact_int(
            snap["gross_unrealized_pnl_micros"], gunr_sum, f"day {day} gunr"
        )
        _assert_exact_int(
            snap["equity_micros"], snap["cash_micros"] + pv_sum, f"day {day} equity"
        )

        # T6 zero-tolerance conservation directly from fixture numbers
        lhs = snap["cash_micros"] + snap["positions_value_micros"] - initial_cash
        rhs_net = (
            snap["realized_pnl_micros"]
            + snap["unrealized_pnl_micros"]
            + snap["dividends_total_micros"]
            - snap["llm_cost_total_micros"]
        )
        rhs_gross = (
            snap["gross_realized_pnl_micros"]
            + snap["gross_unrealized_pnl_micros"]
            + snap["dividends_total_micros"]
            - snap["fees_total_micros"]
            - snap["llm_cost_total_micros"]
        )
        _assert_exact_int(lhs, rhs_net, f"day {day} fixture net conservation")
        _assert_exact_int(lhs, rhs_gross, f"day {day} fixture gross conservation")

    # Closed trades sum matches final realized PnL and gross realized PnL
    closed = fixture["expected_closed_trades"]
    open_at_eor = fixture["expected_end_of_run_summary"]["open_positions"]
    assert 5 <= len(closed) + len(open_at_eor) <= 10
    assert seen_exit_reasons == {"signal", "stop", "horizon", "delisted"}
    assert has_gap_down_stop and has_regular_stop

    sum_closed_realized = 0
    sum_closed_gross = 0
    sum_closed_fees = 0
    for idx, trade in enumerate(closed):
        assert isinstance(trade["formula"], str) and trade["formula"].strip()
        _assert_exact_int(
            trade["gross_realized_pnl_micros"],
            trade["exit_proceeds_micros"] - trade["entry_gross_cost_micros"],
            f"closed_trade[{idx}] gross",
        )
        _assert_exact_int(
            trade["realized_pnl_micros"],
            trade["gross_realized_pnl_micros"] - trade["fees_micros"],
            f"closed_trade[{idx}] net",
        )
        sum_closed_realized += trade["realized_pnl_micros"]
        sum_closed_gross += trade["gross_realized_pnl_micros"]
        sum_closed_fees += trade["fees_micros"]

    eor = fixture["expected_end_of_run_summary"]
    _assert_exact_int(eor["realized_pnl_micros"], sum_closed_realized, "eor realized")
    _assert_exact_int(
        eor["gross_realized_pnl_micros"], sum_closed_gross, "eor gross realized"
    )
    open_entry_fees = sum(
        p["cost_basis_micros"] - p["gross_cost_basis_micros"]
        for p in eor["open_positions"]
    )
    _assert_exact_int(
        eor["fees_total_micros"],
        sum_closed_fees + open_entry_fees,
        "eor total fees == closed fees + open entry fees",
    )
    assert eor["unrealized_pnl_micros"] != 0
    assert len(eor["open_positions"]) >= 1


# ---------------------------------------------------------------------------
# T4: Golden PnL Exact Match (zero-tolerance int micros across all steps)
# ---------------------------------------------------------------------------


def test_t4_golden_pnl_exact_match() -> None:
    """Replay golden_pnl_fixture.json and assert exact 0-tolerance int match."""
    fixture = _load_fixture()
    cm_spec = fixture["cost_model"]
    ec_spec = fixture["execution_config"]

    ledger = PortfolioLedger(
        initial_cash_micros=fixture["initial_cash_micros"],
        cost_model=CostModel(
            cost_model_version=cm_spec["cost_model_version"],
            commission_per_order_micros=cm_spec["commission_per_order_micros"],
            commission_per_unit_micros=cm_spec["commission_per_unit_micros"],
            commission_bps_ppm=cm_spec["commission_bps_ppm"],
            half_spread_bps_ppm=cm_spec["half_spread_bps_ppm"],
            slippage_bps_ppm=cm_spec["slippage_bps_ppm"],
            impact_coeff_ppm=cm_spec["impact_coeff_ppm"],
            reg_fee_bps_ppm=cm_spec["reg_fee_bps_ppm"],
            rounding=cm_spec["rounding"],
        ),
        execution_config=ExecutionConfig(
            participation_cap_ppm=ec_spec["participation_cap_ppm"],
            default_carry_bars=ec_spec["default_carry_bars"],
            dividend_credit_timing=ec_spec["dividend_credit_timing"],
            delist_haircut_ppm=ec_spec["delist_haircut_ppm"],
            delist_apply_exit_fees=ec_spec["delist_apply_exit_fees"],
        ),
    )

    for step in fixture["steps"]:
        day = step["day"]
        day_lbl = f"day {day}"
        fills_before = len(ledger.fills)
        cancels_before = len(ledger.cancels)
        events_before = len(ledger.events)
        realized_before = ledger.realized_pnl_micros
        gross_realized_before = ledger.gross_realized_pnl_micros
        dividends_before = ledger.dividends_total_micros

        bars = _build_bars(step["bars"])
        actions = _build_corporate_actions(step["corporate_actions"])
        ledger.process_bars(bars, asof_ts=step["asof_ts"], corporate_actions=actions)

        # T6 zero-tolerance conservation at every bar
        _assert_t6_conservation(ledger, day_lbl)

        # Verify split corporate action events if present on this day
        new_events = ledger.events[events_before:]
        split_events = [
            ev for ev in new_events if ev.event_type == "CORPORATE_ACTION_SPLIT"
        ]
        expected_splits = step.get("expected_split_events", [])
        assert len(split_events) == len(expected_splits)
        for ev, exp_split in zip(split_events, expected_splits, strict=True):
            assert ev.instrument_id == exp_split["instrument_id"]
            payload = ev.payload
            _assert_exact_int(
                payload["numerator"], exp_split["numerator"], f"{day_lbl} split num"
            )
            _assert_exact_int(
                payload["denominator"],
                exp_split["denominator"],
                f"{day_lbl} split den",
            )
            _assert_exact_int(
                payload["old_qty_units"],
                exp_split["old_qty_units"],
                f"{day_lbl} split old_qty",
            )
            _assert_exact_int(
                payload["new_qty_units"],
                exp_split["new_qty_units"],
                f"{day_lbl} split new_qty",
            )
            _assert_exact_optional_int(
                payload["old_stop_micros"],
                exp_split["old_stop_micros"],
                f"{day_lbl} split old_stop",
            )
            _assert_exact_optional_int(
                payload["new_stop_micros"],
                exp_split["new_stop_micros"],
                f"{day_lbl} split new_stop",
            )
            _assert_exact_optional_int(
                payload["old_mark_micros"],
                exp_split["old_mark_micros"],
                f"{day_lbl} split old_mark",
            )
            _assert_exact_optional_int(
                payload["new_mark_micros"],
                exp_split["new_mark_micros"],
                f"{day_lbl} split new_mark",
            )
            _assert_exact_int(
                payload["cash_in_lieu_micros"],
                exp_split["cash_in_lieu_micros"],
                f"{day_lbl} split cil",
            )
            assert (
                list(payload["rescaled_order_ids"]) == exp_split["rescaled_order_ids"]
            )
            assert (
                list(payload["cancelled_order_ids"]) == exp_split["cancelled_order_ids"]
            )

        # Verify dividends credited on this day
        _assert_exact_int(
            ledger.dividends_total_micros - dividends_before,
            step["expected_dividends_credited_micros"],
            f"{day_lbl} dividends delta",
        )

        # Verify every fill produced on this day
        new_fills = ledger.fills[fills_before:]
        exp_fills = step["expected_fills"]
        assert len(new_fills) == len(exp_fills), (
            f"{day_lbl}: fill count {len(new_fills)} != {len(exp_fills)}"
        )
        expected_step_realized_delta = 0
        expected_step_gross_realized_delta = 0
        for idx, (fill, exp) in enumerate(zip(new_fills, exp_fills, strict=True)):
            flbl = f"{day_lbl} fill[{idx}] {exp['instrument_id']}"
            assert fill.instrument_id == exp["instrument_id"]
            if "client_order_id" in exp:
                assert fill.client_order_id == exp["client_order_id"]
            else:
                assert fill.client_order_id.startswith(exp["client_order_id_prefix"])
            assert fill.side == exp["side"]
            _assert_exact_int(fill.bar_ts, exp["bar_ts"], f"{flbl} bar_ts")
            _assert_exact_int(fill.qty_units, exp["qty_units"], f"{flbl} qty_units")
            _assert_exact_int(
                fill.ref_px_micros, exp["ref_px_micros"], f"{flbl} ref_px_micros"
            )
            _assert_exact_int(fill.px_micros, exp["px_micros"], f"{flbl} px_micros")
            _assert_exact_int(
                fill.notional_micros, exp["notional_micros"], f"{flbl} notional_micros"
            )
            _assert_exact_int(
                fill.commission_micros,
                exp["commission_micros"],
                f"{flbl} commission_micros",
            )
            _assert_exact_int(
                fill.reg_fee_micros, exp["reg_fee_micros"], f"{flbl} reg_fee_micros"
            )
            _assert_exact_int(
                fill.total_fee_micros,
                exp["total_fee_micros"],
                f"{flbl} total_fee_micros",
            )
            _assert_exact_int(
                fill.slippage_micros, exp["slippage_micros"], f"{flbl} slippage_micros"
            )
            assert fill.partial is exp["partial"]
            assert fill.liquidity == exp["liquidity"]
            assert fill.exit_reason == exp["exit_reason"]
            if fill.side == "BUY":
                _assert_exact_int(fill.reg_fee_micros, 0, f"{flbl} buy reg_fee == 0")
            else:
                assert exp["realized_pnl_delta_micros"] is not None
                assert exp["gross_realized_pnl_delta_micros"] is not None
                expected_step_realized_delta += exp["realized_pnl_delta_micros"]
                expected_step_gross_realized_delta += exp[
                    "gross_realized_pnl_delta_micros"
                ]

        _assert_exact_int(
            ledger.realized_pnl_micros - realized_before,
            expected_step_realized_delta,
            f"{day_lbl} realized_pnl_delta sum",
        )
        _assert_exact_int(
            ledger.gross_realized_pnl_micros - gross_realized_before,
            expected_step_gross_realized_delta,
            f"{day_lbl} gross_realized_pnl_delta sum",
        )

        # Verify every cancel produced on this day
        new_cancels = ledger.cancels[cancels_before:]
        exp_cancels = step["expected_cancels"]
        assert len(new_cancels) == len(exp_cancels)
        for cancel, exp_c in zip(new_cancels, exp_cancels, strict=True):
            assert cancel.client_order_id == exp_c["client_order_id"]
            assert cancel.signal_id == exp_c["signal_id"]
            assert cancel.instrument_id == exp_c["instrument_id"]
            assert cancel.side == exp_c["side"]
            _assert_exact_int(
                cancel.cancelled_qty_units,
                exp_c["cancelled_qty_units"],
                f"{day_lbl} cancel qty",
            )
            _assert_exact_int(
                cancel.filled_qty_units,
                exp_c["filled_qty_units"],
                f"{day_lbl} cancel filled_qty",
            )
            _assert_exact_int(cancel.asof_ts, exp_c["asof_ts"], f"{day_lbl} cancel ts")
            assert cancel.reason == exp_c["reason"]
            assert cancel.exit_reason == exp_c["exit_reason"]

        # Verify per-day snapshot balances & open positions
        snap = ledger.snapshot()
        exp_snap = step["expected_snapshot"]
        _assert_exact_int(snap.asof_ts, exp_snap["asof_ts"], f"{day_lbl} asof_ts")
        _assert_exact_int(
            snap.cash_micros, exp_snap["cash_micros"], f"{day_lbl} cash_micros"
        )
        _assert_exact_int(
            snap.positions_value_micros,
            exp_snap["positions_value_micros"],
            f"{day_lbl} positions_value_micros",
        )
        _assert_exact_int(
            snap.equity_micros, exp_snap["equity_micros"], f"{day_lbl} equity_micros"
        )
        _assert_exact_int(
            snap.realized_pnl_micros,
            exp_snap["realized_pnl_micros"],
            f"{day_lbl} realized_pnl_micros",
        )
        _assert_exact_int(
            snap.unrealized_pnl_micros,
            exp_snap["unrealized_pnl_micros"],
            f"{day_lbl} unrealized_pnl_micros",
        )
        _assert_exact_int(
            snap.gross_realized_pnl_micros,
            exp_snap["gross_realized_pnl_micros"],
            f"{day_lbl} gross_realized_pnl_micros",
        )
        _assert_exact_int(
            snap.gross_unrealized_pnl_micros,
            exp_snap["gross_unrealized_pnl_micros"],
            f"{day_lbl} gross_unrealized_pnl_micros",
        )
        _assert_exact_int(
            snap.fees_total_micros,
            exp_snap["fees_total_micros"],
            f"{day_lbl} fees_total_micros",
        )
        _assert_exact_int(
            snap.slippage_total_micros,
            exp_snap["slippage_total_micros"],
            f"{day_lbl} slippage_total_micros",
        )
        _assert_exact_int(
            snap.llm_cost_total_micros,
            exp_snap["llm_cost_total_micros"],
            f"{day_lbl} llm_cost_total_micros",
        )
        _assert_exact_int(
            snap.dividends_total_micros,
            exp_snap["dividends_total_micros"],
            f"{day_lbl} dividends_total_micros",
        )
        _assert_exact_int(
            snap.closed_trades_count,
            exp_snap["closed_trades_count"],
            f"{day_lbl} closed_trades_count",
        )

        # Verify open positions
        assert len(snap.positions) == len(exp_snap["positions"])
        for pos, exp_p in zip(snap.positions, exp_snap["positions"], strict=True):
            plbl = f"{day_lbl} pos {exp_p['instrument_id']}"
            assert pos.instrument_id == exp_p["instrument_id"]
            _assert_exact_int(pos.qty_units, exp_p["qty_units"], f"{plbl} qty_units")
            _assert_exact_int(
                pos.cost_basis_micros,
                exp_p["cost_basis_micros"],
                f"{plbl} cost_basis_micros",
            )
            _assert_exact_int(
                pos.gross_cost_basis_micros,
                exp_p["gross_cost_basis_micros"],
                f"{plbl} gross_cost_basis_micros",
            )
            _assert_exact_optional_int(
                pos.stop_micros, exp_p["stop_micros"], f"{plbl} stop_micros"
            )
            _assert_exact_optional_int(
                pos.horizon_bars, exp_p["horizon_bars"], f"{plbl} horizon_bars"
            )
            mark_px = snap.last_mark_micros[pos.instrument_id]
            _assert_exact_int(mark_px, exp_p["mark_px_micros"], f"{plbl} mark_px")
            mv = _rhte_pure(pos.qty_units * mark_px, MICRO)
            _assert_exact_int(mv, exp_p["market_value_micros"], f"{plbl} market_value")
            _assert_exact_int(
                mv - pos.cost_basis_micros,
                exp_p["unrealized_pnl_micros"],
                f"{plbl} unrealized_pnl",
            )

        # Verify open orders remaining right after process_bars (carried/rescaled)
        exp_open_orders = exp_snap["open_orders_after_bars"]
        assert len(snap.open_orders) == len(exp_open_orders)
        for order, exp_o in zip(snap.open_orders, exp_open_orders, strict=True):
            if "client_order_id" in exp_o:
                assert order.client_order_id == exp_o["client_order_id"]
            else:
                assert order.client_order_id.startswith(exp_o["client_order_id_prefix"])
            assert order.instrument_id == exp_o["instrument_id"]
            assert order.side == exp_o["side"]
            _assert_exact_int(
                order.qty_units, exp_o["qty_units"], f"{day_lbl} open order qty"
            )
            assert order.tif == exp_o["tif"]
            _assert_exact_optional_int(
                order.carry_bars, exp_o["carry_bars"], f"{day_lbl} open order carry"
            )
            assert order.exit_reason == exp_o["exit_reason"]

        # Submit post-close orders for next trading day
        for order_spec in step["orders_submitted_at_close"]:
            ledger.submit_order(_build_order(order_spec))

    # Verify every closed trade in exact chronological close order
    exp_closed = fixture["expected_closed_trades"]
    assert len(ledger.closed_trades) == len(exp_closed)
    for idx, (trade, exp_t) in enumerate(
        zip(ledger.closed_trades, exp_closed, strict=True)
    ):
        tlbl = f"closed_trade[{idx}] {exp_t['instrument_id']} ({exp_t['exit_reason']})"
        assert trade.instrument_id == exp_t["instrument_id"]
        _assert_exact_int(trade.entry_ts, exp_t["entry_ts"], f"{tlbl} entry_ts")
        _assert_exact_int(trade.exit_ts, exp_t["exit_ts"], f"{tlbl} exit_ts")
        _assert_exact_int(trade.qty_units, exp_t["qty_units"], f"{tlbl} qty_units")
        _assert_exact_int(
            trade.entry_cost_micros,
            exp_t["entry_cost_micros"],
            f"{tlbl} entry_cost_micros",
        )
        _assert_exact_int(
            trade.entry_gross_cost_micros,
            exp_t["entry_gross_cost_micros"],
            f"{tlbl} entry_gross_cost_micros",
        )
        _assert_exact_int(
            trade.exit_proceeds_micros,
            exp_t["exit_proceeds_micros"],
            f"{tlbl} exit_proceeds_micros",
        )
        _assert_exact_int(trade.fees_micros, exp_t["fees_micros"], f"{tlbl} fees")
        _assert_exact_int(
            trade.realized_pnl_micros,
            exp_t["realized_pnl_micros"],
            f"{tlbl} realized_pnl_micros",
        )
        _assert_exact_int(
            trade.gross_realized_pnl_micros,
            exp_t["gross_realized_pnl_micros"],
            f"{tlbl} gross_realized_pnl_micros",
        )
        _assert_exact_int(trade.bars_held, exp_t["bars_held"], f"{tlbl} bars_held")
        assert trade.exit_reason == exp_t["exit_reason"]

    # Verify final EndOfRunSummary
    summary = ledger.finalize_run()
    exp_eor = fixture["expected_end_of_run_summary"]
    _assert_exact_int(summary.asof_ts, exp_eor["asof_ts"], "eor asof_ts")
    _assert_exact_int(summary.event_seq, exp_eor["event_seq"], "eor event_seq")
    _assert_exact_int(
        summary.initial_cash_micros,
        exp_eor["initial_cash_micros"],
        "eor initial_cash_micros",
    )
    _assert_exact_int(summary.cash_micros, exp_eor["cash_micros"], "eor cash_micros")
    _assert_exact_int(
        summary.positions_value_micros,
        exp_eor["positions_value_micros"],
        "eor positions_value_micros",
    )
    _assert_exact_int(
        summary.equity_micros, exp_eor["equity_micros"], "eor equity_micros"
    )
    _assert_exact_int(
        summary.realized_pnl_micros,
        exp_eor["realized_pnl_micros"],
        "eor realized_pnl_micros",
    )
    _assert_exact_int(
        summary.unrealized_pnl_micros,
        exp_eor["unrealized_pnl_micros"],
        "eor unrealized_pnl_micros",
    )
    _assert_exact_int(
        summary.gross_realized_pnl_micros,
        exp_eor["gross_realized_pnl_micros"],
        "eor gross_realized_pnl_micros",
    )
    _assert_exact_int(
        summary.gross_unrealized_pnl_micros,
        exp_eor["gross_unrealized_pnl_micros"],
        "eor gross_unrealized_pnl_micros",
    )
    _assert_exact_int(
        summary.fees_total_micros,
        exp_eor["fees_total_micros"],
        "eor fees_total_micros",
    )
    _assert_exact_int(
        summary.slippage_total_micros,
        exp_eor["slippage_total_micros"],
        "eor slippage_total_micros",
    )
    _assert_exact_int(
        summary.llm_cost_total_micros,
        exp_eor["llm_cost_total_micros"],
        "eor llm_cost_total_micros",
    )
    _assert_exact_int(
        summary.dividends_total_micros,
        exp_eor["dividends_total_micros"],
        "eor dividends_total_micros",
    )
    _assert_exact_int(summary.closed_trades, exp_eor["closed_trades"], "eor trades")
    _assert_exact_int(summary.trades, exp_eor["closed_trades"], "eor G3 trades prop")

    assert len(summary.open_positions) == len(exp_eor["open_positions"])
    for pos, exp_p in zip(
        summary.open_positions, exp_eor["open_positions"], strict=True
    ):
        assert pos.instrument_id == exp_p["instrument_id"]
        _assert_exact_int(pos.qty_units, exp_p["qty_units"], "eor open pos qty")
        _assert_exact_int(
            pos.cost_basis_micros, exp_p["cost_basis_micros"], "eor open pos basis"
        )
        _assert_exact_int(
            pos.gross_cost_basis_micros,
            exp_p["gross_cost_basis_micros"],
            "eor open pos gross_basis",
        )
        _assert_exact_optional_int(
            pos.stop_micros, exp_p["stop_micros"], "eor open pos stop"
        )
        _assert_exact_optional_int(
            pos.horizon_bars, exp_p["horizon_bars"], "eor open pos horizon"
        )

    assert dict(summary.last_mark_micros) == exp_eor["last_mark_micros"]
    for sym, mark in summary.last_mark_micros.items():
        _assert_exact_int(mark, exp_eor["last_mark_micros"][sym], f"eor mark {sym}")

    assert sorted(ledger.delisted_instruments) == exp_eor["delisted_instruments"]
    assert summary.unmodelled_corporate_actions == ()

    # Pinned canonical hashes
    assert ledger.events_hash() == fixture["expected_hashes"]["events_hash"]
    assert ledger.state_hash() == fixture["expected_hashes"]["state_hash"]
    assert summary.state_hash == fixture["expected_hashes"]["state_hash"]


# ---------------------------------------------------------------------------
# T7: Determinism (in-process repeats, batch bar permutations, subprocesses)
# ---------------------------------------------------------------------------


def test_t7_in_process_repeated_replay_determinism() -> None:
    """Repeated in-process replays match pinned hashes and EndOfRunSummary."""
    fixture = _load_fixture()
    pinned_events_hash = fixture["expected_hashes"]["events_hash"]
    pinned_state_hash = fixture["expected_hashes"]["state_hash"]

    first_ledger, first_summary, _ = replay_golden_fixture(fixture)
    assert first_ledger.events_hash() == pinned_events_hash
    assert first_ledger.state_hash() == pinned_state_hash
    assert first_summary.state_hash == pinned_state_hash

    for _ in range(5):
        ledger, summary, _ = replay_golden_fixture(fixture)
        assert ledger.events_hash() == pinned_events_hash
        assert ledger.state_hash() == pinned_state_hash
        assert summary == first_summary
        assert ledger.closed_trades == first_ledger.closed_trades
        assert ledger.fills == first_ledger.fills
        assert ledger.cancels == first_ledger.cancels
        assert ledger.events == first_ledger.events


@pytest.mark.parametrize(
    ("bar_permutation", "shuffle_seed"),
    [
        ("reversed", None),
        ("shuffle", 1),
        ("shuffle", 7),
        ("shuffle", 42),
        ("shuffle", 1337),
        ("shuffle", 20261221),
    ],
)
def test_t7_batch_bar_order_permutation_invariance(
    bar_permutation: str,
    shuffle_seed: int | None,
) -> None:
    """Permuting bar & corporate-action order within each batch is invariant."""
    fixture = _load_fixture()
    baseline_ledger, baseline_summary, _ = replay_golden_fixture(fixture)

    perm_ledger, perm_summary, _ = replay_golden_fixture(
        fixture,
        bar_permutation=bar_permutation,
        shuffle_seed=shuffle_seed,
    )

    assert perm_ledger.events_hash() == fixture["expected_hashes"]["events_hash"]
    assert perm_ledger.state_hash() == fixture["expected_hashes"]["state_hash"]
    assert perm_ledger.events_hash() == baseline_ledger.events_hash()
    assert perm_ledger.state_hash() == baseline_ledger.state_hash()
    assert perm_summary == baseline_summary
    assert perm_ledger.closed_trades == baseline_ledger.closed_trades
    assert perm_ledger.fills == baseline_ledger.fills
    assert perm_ledger.events == baseline_ledger.events


@pytest.mark.parametrize("hash_seed", ("0", "1", "42", "987654321", "random"))
def test_t7_cross_process_subprocess_determinism(hash_seed: str) -> None:
    """Fresh Python subprocesses with distinct PYTHONHASHSEED yield identical hashes."""
    fixture = _load_fixture()
    script = (
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT / 'tests')!r}); "
        "import test_ledger_golden as mod; "
        "fx = mod._load_fixture(); "
        "ledger, summary, _ = mod.replay_golden_fixture("
        "fx, bar_permutation='shuffle', shuffle_seed=99); "
        "print(json.dumps({"
        "'events_hash': ledger.events_hash(), "
        "'state_hash': ledger.state_hash(), "
        "'summary_state_hash': summary.state_hash, "
        "'cash_micros': summary.cash_micros, "
        "'equity_micros': summary.equity_micros, "
        "'realized_pnl_micros': summary.realized_pnl_micros, "
        "'unrealized_pnl_micros': summary.unrealized_pnl_micros, "
        "'dividends_total_micros': summary.dividends_total_micros, "
        "'closed_trades': summary.closed_trades"
        "}))"
    )
    env = {
        **os.environ,
        "PYTHONHASHSEED": hash_seed,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(proc.stdout.strip())
    eor = fixture["expected_end_of_run_summary"]
    assert result["events_hash"] == fixture["expected_hashes"]["events_hash"]
    assert result["state_hash"] == fixture["expected_hashes"]["state_hash"]
    assert result["summary_state_hash"] == fixture["expected_hashes"]["state_hash"]
    _assert_exact_int(result["cash_micros"], eor["cash_micros"], "subproc cash")
    _assert_exact_int(result["equity_micros"], eor["equity_micros"], "subproc equity")
    _assert_exact_int(
        result["realized_pnl_micros"], eor["realized_pnl_micros"], "subproc realized"
    )
    _assert_exact_int(
        result["unrealized_pnl_micros"],
        eor["unrealized_pnl_micros"],
        "subproc unrealized",
    )
    _assert_exact_int(
        result["dividends_total_micros"],
        eor["dividends_total_micros"],
        "subproc dividends",
    )
    _assert_exact_int(
        result["closed_trades"], eor["closed_trades"], "subproc closed_trades"
    )
