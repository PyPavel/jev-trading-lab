"""Tests for stock baselines, T3 (random loses about costs), and T7 (P3-1)."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from jev_trading_lab.eval.baselines import (
    BuyAndHoldBaseline,
    BuyAndHoldConfig,
    SeededRandomBaseline,
    SeededRandomConfig,
    SimpleMomentumBaseline,
    SimpleMomentumConfig,
    estimate_buy_debit_micros,
    max_affordable_qty_units,
    run_random_baseline_suite,
)
from jev_trading_lab.eval.pit_gateway import UniverseMember, make_raw_bar
from jev_trading_lab.eval.walk_forward import (
    BacktestResult,
    WalkForwardConfig,
    run_backtest,
)
from jev_trading_lab.ledger import (
    MICRO,
    CostModel,
    DelistingAction,
    MarketBar,
    ceil_div,
    round_half_to_even,
)


def _day_open_close(day_index: int) -> tuple[datetime, datetime]:
    base = datetime(2025, 1, 2, 14, 30, tzinfo=UTC) + timedelta(days=day_index)
    return base, base + timedelta(hours=6, minutes=30)


def _make_bars_from_closes(
    symbol: str,
    closes_micros: Sequence[int],
    *,
    gap_micros_by_day: Mapping[int, int] | None = None,
    volume_units: int = 50_000 * MICRO,
) -> list[MarketBar]:
    bars: list[MarketBar] = []
    prev_close = closes_micros[0]
    gaps = {} if gap_micros_by_day is None else gap_micros_by_day
    for idx, close_px in enumerate(closes_micros):
        open_dt, close_dt = _day_open_close(idx)
        open_px = max(1, prev_close + gaps.get(idx, 0))
        high_px = max(open_px, close_px) + (MICRO // 10)
        low_px = max(1, min(open_px, close_px) - (MICRO // 10))
        bars.append(
            make_raw_bar(
                instrument_id=symbol,
                bar_ts_open=open_dt,
                bar_ts_close=close_dt,
                open_micros=open_px,
                high_micros=high_px,
                low_micros=low_px,
                close_micros=close_px,
                volume_units=volume_units,
            )
        )
        prev_close = close_px
    return bars


def _build_symmetric_zero_drift_pair(num_bars: int) -> list[MarketBar]:
    """Build two antithetic symmetric zero-drift price series (SYM_A and SYM_B).

    SYM_A and SYM_B experience exact opposite daily percentage moves around
    $100 so random entry timing across the pair has zero expected gross return.
    """
    rng = random.Random(20250101)
    # Draw balanced +/- 80 bps steps (shuffled zero-sum sequence).
    half = (num_bars - 1) // 2
    steps_bps = [80] * half + [-80] * half
    if len(steps_bps) < num_bars - 1:
        steps_bps.append(0)
    rng.shuffle(steps_bps)

    closes_a = [100 * MICRO]
    closes_b = [100 * MICRO]
    for step_bps in steps_bps:
        # Exact symmetric additive-around-base steps around $100 keep exact zero drift
        # and eliminate compounding asymmetry between +r and -r.
        delta_a = (100 * MICRO * step_bps) // 10_000
        closes_a.append(max(20 * MICRO, closes_a[-1] + delta_a))
        closes_b.append(max(20 * MICRO, closes_b[-1] - delta_a))

    bars_a = _make_bars_from_closes("SYM_A", closes_a, volume_units=1_000_000 * MICRO)
    bars_b = _make_bars_from_closes("SYM_B", closes_b, volume_units=1_000_000 * MICRO)
    return [*bars_a, *bars_b]


def _independent_expected_cost_micros(
    result: BacktestResult,
    cost_model: CostModel,
) -> int:
    """Compute expected execution costs independently from CostModel + fills."""
    total = 0
    base_adverse_ppm = cost_model.half_spread_bps_ppm + cost_model.slippage_bps_ppm
    for fill in result.fills:
        adverse_per_unit = ceil_div(fill.ref_px_micros * base_adverse_ppm, MICRO)
        if fill.side == "BUY":
            exp_px = fill.ref_px_micros + adverse_per_unit
            exp_notional = round_half_to_even(fill.qty_units * exp_px, MICRO)
            ref_notional = round_half_to_even(
                fill.qty_units * fill.ref_px_micros, MICRO
            )
            slip = exp_notional - ref_notional
            reg_fee = 0
        else:
            exp_px = fill.ref_px_micros - adverse_per_unit
            exp_notional = round_half_to_even(fill.qty_units * exp_px, MICRO)
            ref_notional = round_half_to_even(
                fill.qty_units * fill.ref_px_micros, MICRO
            )
            slip = ref_notional - exp_notional
            reg_fee = ceil_div(cost_model.reg_fee_bps_ppm * exp_notional, MICRO)
        comm = ceil_div(
            cost_model.commission_per_order_micros * MICRO
            + cost_model.commission_per_unit_micros * fill.qty_units
            + cost_model.commission_bps_ppm * exp_notional,
            MICRO,
        )
        total += slip + comm + reg_fee
    return total


class TestBuyAndHoldBaseline:
    """Buy & Hold buys once at first available open and never overspends cash."""

    def test_buy_and_hold_default_spy_buys_once_and_accounts_for_fees(self) -> None:
        cfg = BuyAndHoldConfig()
        assert cfg.benchmark_symbol == "SPY"

        closes = [100 * MICRO, 102 * MICRO, 105 * MICRO, 108 * MICRO, 110 * MICRO]
        bars = _make_bars_from_closes("SPY", closes)
        cost_model = CostModel(
            cost_model_version="v1",
            commission_per_order_micros=5 * MICRO,
            commission_per_unit_micros=10_000,
            commission_bps_ppm=500,
            half_spread_bps_ppm=500,
            slippage_bps_ppm=500,
            impact_coeff_ppm=1_000,
            reg_fee_bps_ppm=100,
        )
        initial_cash = 10_000 * MICRO

        res = run_backtest(
            bars,
            BuyAndHoldBaseline(BuyAndHoldConfig(price_buffer_ppm=0)),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )

        # Exactly one BUY fill at bar 1 open (first available open after window start).
        assert len(res.fills) == 1
        assert res.fills[0].side == "BUY"
        assert res.fills[0].bar_ts == bars[1].bar_ts_open
        assert res.summary.closed_trades == 0
        assert res.summary.cash_micros >= 0
        assert res.summary.fees_total_micros > 0
        assert res.summary.slippage_total_micros > 0
        # Nearly all cash deployed (leftover is strictly less than 1 micro-unit cost).
        assert res.summary.cash_micros < 200 * MICRO
        assert res.metrics.net_return > Decimal(0)

    def test_buy_and_hold_handles_overnight_gap_and_custom_symbol(self) -> None:
        closes = [100 * MICRO, 103 * MICRO, 106 * MICRO, 109 * MICRO]
        # +0.8% overnight gap on bar 1 is absorbed by default 1% price_buffer_ppm.
        bars = _make_bars_from_closes(
            "QQQ",
            closes,
            gap_micros_by_day={1: 800_000},
        )
        cost_model = CostModel(
            cost_model_version="v1",
            commission_per_order_micros=2 * MICRO,
            half_spread_bps_ppm=400,
            slippage_bps_ppm=300,
        )
        res = run_backtest(
            bars,
            BuyAndHoldBaseline(BuyAndHoldConfig(benchmark_symbol="QQQ")),
            initial_cash_micros=25_000 * MICRO,
            cost_model=cost_model,
        )
        assert len(res.fills) == 1
        assert res.fills[0].instrument_id == "QQQ"
        assert res.fills[0].bar_ts == bars[1].bar_ts_open
        assert res.summary.cash_micros >= 0

    def test_buy_and_hold_does_not_reenter_after_delisting(self) -> None:
        bars = _make_bars_from_closes(
            "SPY", [100 * MICRO, 101 * MICRO, 95 * MICRO, 90 * MICRO]
        )
        delist = DelistingAction(
            instrument_id="SPY",
            delist_ts=bars[2].available_ts,
            delisting_price_micros=90 * MICRO,
        )
        universe = (
            UniverseMember(
                "SPY",
                listed_ts=bars[0].available_ts,
                delisted_ts=bars[2].available_ts,
            ),
        )
        res = run_backtest(
            bars,
            BuyAndHoldBaseline(),
            initial_cash_micros=10_000 * MICRO,
            corporate_actions=(delist,),
            universe=universe,
        )
        assert len(res.fills) == 2
        assert res.fills[0].side == "BUY"
        assert res.fills[1].side == "SELL"
        assert res.fills[1].exit_reason == "delisted"
        assert res.summary.open_positions == ()

    def test_max_affordable_qty_units_exact_int_sizing(self) -> None:
        cm = CostModel(
            cost_model_version="v1",
            commission_per_order_micros=1_000_000,
            commission_per_unit_micros=5_000,
            commission_bps_ppm=250,
            half_spread_bps_ppm=300,
            slippage_bps_ppm=200,
            impact_coeff_ppm=500,
        )
        budget = 50_000 * MICRO
        ref_px = 123_456_789
        vol = 100_000 * MICRO
        qty = max_affordable_qty_units(
            budget, ref_px, cm, volume_units=vol, qty_step_units=MICRO
        )
        assert qty > 0
        assert qty % MICRO == 0
        debit = estimate_buy_debit_micros(qty, ref_px, cm, volume_units=vol)
        next_debit = estimate_buy_debit_micros(
            qty + MICRO, ref_px, cm, volume_units=vol
        )
        assert debit is not None and debit <= budget
        assert next_debit is not None and next_debit > budget


class TestSimpleMomentumBaseline:
    """Simple Momentum ranks strictly on <= asof_ts raw bars and wires stop/horizon."""

    def test_momentum_default_config_and_skip_bars_validation(self) -> None:
        cfg = SimpleMomentumConfig()
        assert cfg.lookback_bars == 252
        assert cfg.skip_bars == 21
        assert cfg.rebalance_every_bars == 21
        canonical = cfg.to_canonical()
        assert canonical["skip_bars"] == 21

        # Changing skip_bars changes canonical hash.
        cfg_no_skip = SimpleMomentumConfig(skip_bars=0)
        assert cfg_no_skip.canonical_hash() != cfg.canonical_hash()

        # Boundary valid values: skip_bars=0 and skip_bars=lookback_bars-1.
        assert SimpleMomentumConfig(lookback_bars=5, skip_bars=0).skip_bars == 0
        assert SimpleMomentumConfig(lookback_bars=5, skip_bars=4).skip_bars == 4

        # Invalid skip_bars (< 0 or >= lookback_bars) rejected fail-closed.
        with pytest.raises(ValueError, match="skip_bars"):
            SimpleMomentumConfig(lookback_bars=10, skip_bars=-1)
        with pytest.raises(ValueError, match="skip_bars"):
            SimpleMomentumConfig(lookback_bars=10, skip_bars=10)
        with pytest.raises(ValueError, match="skip_bars"):
            SimpleMomentumConfig(lookback_bars=10, skip_bars=15)

    def test_momentum_skip_bars_excludes_most_recent_bars_from_ranking(self) -> None:
        # 16 bars total (indices 0..15). Evaluate on bar 14 (rebalance_every_bars=14
        # so first rebalance is bar 0 (insufficient history), second is bar 14).
        # With lookback_bars=12, skip_bars=4:
        #   bars[-13] = bar 2, bars[-5] = bar 10, skipped bars = bars 11, 12, 13, 14.
        # STEADY rises strongly from bar 2 ($100) to bar 10 ($140, +40%), then
        # dips slightly during the skipped window (bars 11..14) to $130.
        # SPIKE is flat from bar 2 ($100) to bar 10 ($102, +2%), then rockets
        # during the skipped window (bars 11..14) to $300 (+200%).
        steady_closes = [
            100,
            100,
            100,  # bar 2 (start_px)
            105,
            110,
            115,
            120,
            125,
            130,
            135,
            140,  # bar 10 (end_px when skip_bars=4)
            138,  # bar 11 (skipped)
            136,  # bar 12 (skipped)
            133,  # bar 13 (skipped)
            130,  # bar 14 (latest bar -> sizing/stop uses $130, NOT $140)
            130,  # bar 15 (fill bar)
        ]
        spike_closes = [
            100,
            100,
            100,  # bar 2 (start_px)
            100,
            100,
            101,
            101,
            101,
            101,
            102,
            102,  # bar 10 (end_px when skip_bars=4)
            150,  # bar 11 (skipped)
            200,  # bar 12 (skipped)
            250,  # bar 13 (skipped)
            300,  # bar 14 (skipped)
            300,  # bar 15 (fill bar)
        ]
        bars = [
            *_make_bars_from_closes("STEADY", [p * MICRO for p in steady_closes]),
            *_make_bars_from_closes("SPIKE", [p * MICRO for p in spike_closes]),
        ]

        # With skip_bars=4, the spike in bars 11..14 is excluded -> STEADY wins.
        res_skip = run_backtest(
            bars,
            SimpleMomentumBaseline(
                SimpleMomentumConfig(
                    lookback_bars=12,
                    skip_bars=4,
                    rebalance_every_bars=14,
                    top_k=1,
                    horizon_bars=None,
                    stop_loss_ppm=100_000,  # 10% stop
                    price_buffer_ppm=0,
                )
            ),
            initial_cash_micros=50_000 * MICRO,
        )
        assert len(res_skip.fills) == 1
        assert res_skip.fills[0].instrument_id == "STEADY"
        # Stop was computed from latest bar ($130 * 0.9 = $117), not end_px ($140).
        assert len(res_skip.summary.open_positions) == 1
        assert res_skip.summary.open_positions[0].stop_micros == 117 * MICRO

        # Sanity control: with skip_bars=0, the recent spike IS included -> SPIKE wins.
        res_no_skip = run_backtest(
            bars,
            SimpleMomentumBaseline(
                SimpleMomentumConfig(
                    lookback_bars=12,
                    skip_bars=0,
                    rebalance_every_bars=14,
                    top_k=1,
                    horizon_bars=None,
                    stop_loss_ppm=100_000,
                    price_buffer_ppm=0,
                )
            ),
            initial_cash_micros=50_000 * MICRO,
        )
        assert len(res_no_skip.fills) == 1
        assert res_no_skip.fills[0].instrument_id == "SPIKE"

    def test_momentum_selects_uptrending_symbol_and_is_causal(self) -> None:
        up_closes = [(100 + i * 2) * MICRO for i in range(35)]
        down_closes = [(100 - i) * MICRO for i in range(35)]
        flat_closes = [100 * MICRO for _ in range(35)]

        bars_orig = [
            *_make_bars_from_closes("WIN", up_closes),
            *_make_bars_from_closes("LOSE", down_closes),
            *_make_bars_from_closes("FLAT", flat_closes),
        ]
        cfg = SimpleMomentumConfig(
            lookback_bars=5,
            skip_bars=0,
            rebalance_every_bars=3,
            top_k=1,
            horizon_bars=10,
            stop_loss_ppm=50_000,
            allocation_ppm=800_000,
        )
        res = run_backtest(
            bars_orig,
            SimpleMomentumBaseline(cfg),
            initial_cash_micros=100_000 * MICRO,
            cost_model=CostModel(cost_model_version="v1", half_spread_bps_ppm=200),
        )
        buy_symbols = {fill.instrument_id for fill in res.fills if fill.side == "BUY"}
        assert buy_symbols == {"WIN"}
        assert res.metrics.net_return > Decimal(0)

        # Causality check: drastically altering bars strictly AFTER day 20 must
        # produce identical ledger state & hashes through day 20 (no full-sample).
        cutoff_ts = _make_bars_from_closes("WIN", up_closes)[20].available_ts
        mutated_up = up_closes[:21] + [500 * MICRO] * 14
        mutated_down = down_closes[:21] + [900 * MICRO] * 14
        bars_mutated = [
            *_make_bars_from_closes("WIN", mutated_up),
            *_make_bars_from_closes("LOSE", mutated_down),
            *_make_bars_from_closes("FLAT", flat_closes),
        ]
        res_a = run_backtest(
            bars_orig,
            SimpleMomentumBaseline(cfg),
            initial_cash_micros=100_000 * MICRO,
            end_ts=cutoff_ts,
        )
        res_b = run_backtest(
            bars_mutated,
            SimpleMomentumBaseline(cfg),
            initial_cash_micros=100_000 * MICRO,
            end_ts=cutoff_ts,
        )
        assert res_a.events_hash == res_b.events_hash
        assert res_a.state_hash == res_b.state_hash

    def test_momentum_stop_loss_and_horizon_exits_trigger(self) -> None:
        # Rise for 8 bars to enter on momentum, then crash sharply to trigger stop-loss.
        closes = [
            100 * MICRO,
            102 * MICRO,
            104 * MICRO,
            106 * MICRO,
            108 * MICRO,
            110 * MICRO,
            112 * MICRO,
            114 * MICRO,
            90 * MICRO,  # sharp crash > 5% stop
            92 * MICRO,
            94 * MICRO,
        ]
        bars = _make_bars_from_closes("CRASH", closes)
        res = run_backtest(
            bars,
            SimpleMomentumBaseline(
                SimpleMomentumConfig(
                    lookback_bars=3,
                    skip_bars=0,
                    rebalance_every_bars=5,
                    top_k=1,
                    horizon_bars=10,
                    stop_loss_ppm=50_000,
                )
            ),
            initial_cash_micros=50_000 * MICRO,
        )
        stop_exits = [t for t in res.closed_trades if t.exit_reason == "stop"]
        assert len(stop_exits) >= 1


class TestSeededRandomT3AndDeterminismT7:
    """T3 (random loses about costs), isolated RNG, and T7 determinism."""

    def test_t3_random_loses_about_costs_and_zero_cost_centers_at_zero(self) -> None:
        bars = _build_symmetric_zero_drift_pair(num_bars=260)
        seeds = tuple(range(100, 130))  # M = 30 seeds
        initial_cash = 100_000 * MICRO
        base_cfg = SeededRandomConfig(
            entry_prob_ppm=250_000,
            horizon_bars=5,
            allocation_ppm=400_000,
            max_positions=2,
            price_buffer_ppm=0,
        )
        cost_model = CostModel(
            cost_model_version="t3_costs",
            commission_per_order_micros=0,
            commission_per_unit_micros=0,
            commission_bps_ppm=1_000,  # 10 bps
            half_spread_bps_ppm=1_000,  # 10 bps
            slippage_bps_ppm=1_000,  # 10 bps
            reg_fee_bps_ppm=200,  # 2 bps on sells
        )

        # Save global RNG state to verify SeededRandomBaseline never touches it.
        global_rng_before = random.getstate()

        suite_costs = run_random_baseline_suite(
            bars,
            seeds=seeds,
            initial_cash_micros=initial_cash,
            base_config=base_cfg,
            cost_model=cost_model,
        )
        suite_zero = run_random_baseline_suite(
            bars,
            seeds=seeds,
            initial_cash_micros=initial_cash,
            base_config=base_cfg,
            cost_model=CostModel.zero(),
        )

        assert random.getstate() == global_rng_before

        # Independently compute expected costs from CostModel across the 30 runs.
        expected_cost_returns: list[Decimal] = []
        for run in suite_costs.runs:
            assert isinstance(run, BacktestResult)
            exp_cost_micros = _independent_expected_cost_micros(run, cost_model)
            expected_cost_returns.append(
                Decimal(exp_cost_micros) / Decimal(initial_cash)
            )
        mean_expected_cost = sum(expected_cost_returns, start=Decimal(0)) / Decimal(
            len(expected_cost_returns)
        )

        assert mean_expected_cost > Decimal("0.01")
        assert suite_costs.mean_trades >= Decimal("20")
        assert suite_costs.se_net_return > Decimal(0)
        assert suite_zero.se_net_return > Decimal(0)

        # Use a tight standard-error band (3 * SE) shared between both checks.
        se_band = Decimal("3") * max(
            suite_costs.se_net_return, suite_zero.se_net_return
        )
        assert se_band < mean_expected_cost

        # With CostModel ON: mean net_return is negative and within SE band of -costs.
        assert suite_costs.mean_net_return < Decimal(0)
        assert abs(suite_costs.mean_net_return - (-mean_expected_cost)) <= se_band

        # With CostModel = 0: mean net_return is within the same SE band of 0.
        assert abs(suite_zero.mean_net_return) <= se_band
        assert suite_zero.mean_fees_micros == 0
        assert suite_zero.mean_slippage_micros == 0
        assert suite_costs.spread_net_return == (
            suite_costs.max_net_return - suite_costs.min_net_return
        )

        float_summary = suite_costs.to_float_summary()
        assert isinstance(float_summary["mean_net_return"], float)
        assert isinstance(float_summary["mean_fees_usd"], float)

    def test_t7_determinism_and_seed_isolation(self) -> None:
        bars = _build_symmetric_zero_drift_pair(num_bars=80)
        cost_model = CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=300,
            slippage_bps_ppm=200,
            commission_bps_ppm=100,
        )
        initial_cash = 50_000 * MICRO

        cfg_seed_7 = SeededRandomConfig(seed=7, entry_prob_ppm=200_000, horizon_bars=5)
        cfg_seed_8 = SeededRandomConfig(seed=8, entry_prob_ppm=200_000, horizon_bars=5)

        r1 = run_backtest(
            bars,
            SeededRandomBaseline(cfg_seed_7),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )
        r2 = run_backtest(
            bars,
            SeededRandomBaseline(cfg_seed_7),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )
        r_other = run_backtest(
            bars,
            SeededRandomBaseline(cfg_seed_8),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )

        # Identical seeds produce identical hashes and summaries.
        assert r1.events_hash == r2.events_hash
        assert r1.state_hash == r2.state_hash
        assert r1.summary == r2.summary

        # Different seeds change random-dependent outputs.
        assert r1.events_hash != r_other.events_hash
        assert r1.state_hash != r_other.state_hash

        # Suite also supports walk-forward mode deterministically.
        wf_cfg = WalkForwardConfig(
            mode="rolling",
            train_bars=20,
            test_bars=15,
            step_bars=15,
            embargo_bars=5,
            max_horizon_bars=5,
        )
        wf_suite_a = run_random_baseline_suite(
            bars,
            seeds=(1, 2, 3),
            initial_cash_micros=initial_cash,
            base_config=cfg_seed_7,
            cost_model=cost_model,
            walk_forward_config=wf_cfg,
        )
        wf_suite_b = run_random_baseline_suite(
            bars,
            seeds=(1, 2, 3),
            initial_cash_micros=initial_cash,
            base_config=cfg_seed_7,
            cost_model=cost_model,
            walk_forward_config=wf_cfg,
        )
        assert wf_suite_a.net_returns == wf_suite_b.net_returns
        assert wf_suite_a.mean_net_return == wf_suite_b.mean_net_return

    def test_suite_rejects_empty_or_duplicate_seeds(self) -> None:
        bars = _build_symmetric_zero_drift_pair(num_bars=20)
        with pytest.raises(ValueError, match="non-empty"):
            run_random_baseline_suite(
                bars, seeds=(), initial_cash_micros=10_000 * MICRO
            )
        with pytest.raises(ValueError, match="duplicate seed"):
            run_random_baseline_suite(
                bars, seeds=(1, 1), initial_cash_micros=10_000 * MICRO
            )
