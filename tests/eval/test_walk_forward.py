"""Tests for walk-forward fold generation, R4 fold isolation, and OOS harness (P3-1)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest

from jev_trading_lab.eval.baselines import (
    BuyAndHoldBaseline,
    BuyAndHoldConfig,
    SimpleMomentumBaseline,
    SimpleMomentumConfig,
)
from jev_trading_lab.eval.pit_gateway import (
    LookAheadViolationError,
    MarketSnapshot,
    PITGateway,
    make_raw_bar,
    to_utc_us,
)
from jev_trading_lab.eval.walk_forward import (
    OrderIntent,
    StrategyContext,
    WalkForwardConfig,
    generate_folds,
    run_walk_forward,
)
from jev_trading_lab.ledger import MICRO, CostModel, MarketBar


def _daily_timestamps(count: int) -> tuple[datetime, ...]:
    base = datetime(2024, 1, 2, 21, 0, tzinfo=UTC)
    return tuple(base + timedelta(days=i) for i in range(count))


def _make_multi_symbol_bars(count: int) -> list[MarketBar]:
    bars: list[MarketBar] = []
    specs = {
        "SPY": (100, 1),
        "AAA": (80, 2),
        "BBB": (120, -1),
    }
    for sym, (start_px, step_dir) in specs.items():
        prev_px = start_px * MICRO
        for idx in range(count):
            close_dt = datetime(2024, 1, 2, 21, 0, tzinfo=UTC) + timedelta(days=idx)
            open_dt = close_dt - timedelta(hours=6, minutes=30)
            # Gentle deterministic wave + trend so prices stay positive and vary.
            wave = ((idx % 7) - 3) * (MICRO // 2)
            close_px = max(10 * MICRO, prev_px + step_dir * (MICRO // 4) + wave)
            open_px = prev_px
            high_px = max(open_px, close_px) + MICRO
            low_px = max(1, min(open_px, close_px) - MICRO)
            bars.append(
                make_raw_bar(
                    instrument_id=sym,
                    bar_ts_open=open_dt,
                    bar_ts_close=close_dt,
                    open_micros=open_px,
                    high_micros=high_px,
                    low_micros=low_px,
                    close_micros=close_px,
                    volume_units=20_000 * MICRO,
                )
            )
            prev_px = close_px
    return bars


def _assert_no_floats(value: object, path: str = "$") -> None:
    assert not isinstance(value, float), (
        f"float forbidden in canonical payload at {path}"
    )
    if isinstance(value, Mapping):
        for key, item in value.items():
            _assert_no_floats(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


class TestWalkForwardConfigAndFolds:
    """Validation, embargo enforcement, and rolling vs anchored boundaries."""

    def test_default_config_matches_metrics_v1_defaults(self) -> None:
        cfg = WalkForwardConfig()
        assert cfg.mode == "rolling"
        assert cfg.train_bars == 504
        assert cfg.test_bars == 63
        assert cfg.step_bars == 63
        assert cfg.embargo_bars == 6
        assert cfg.max_horizon_bars == 5
        _assert_no_floats(cfg.to_canonical())

    def test_embargo_less_than_max_horizon_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="embargo_bars"):
            WalkForwardConfig(
                train_bars=40,
                test_bars=10,
                step_bars=10,
                embargo_bars=4,
                max_horizon_bars=5,
            )

    def test_negative_and_invalid_config_parameters_rejected(self) -> None:
        with pytest.raises(ValueError, match="mode"):
            WalkForwardConfig(mode="expanding")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="train_bars"):
            WalkForwardConfig(train_bars=0, test_bars=5, step_bars=5)
        with pytest.raises(ValueError, match="test_bars"):
            WalkForwardConfig(train_bars=20, test_bars=0, step_bars=5)
        with pytest.raises(ValueError, match="step_bars"):
            WalkForwardConfig(train_bars=20, test_bars=10, step_bars=5)
        with pytest.raises(ValueError, match="max_horizon_bars"):
            WalkForwardConfig(
                train_bars=20,
                test_bars=5,
                step_bars=5,
                embargo_bars=5,
                max_horizon_bars=0,
            )

    def test_generate_folds_rejects_bad_timestamps_or_insufficient_length(self) -> None:
        cfg = WalkForwardConfig(
            train_bars=20,
            test_bars=10,
            step_bars=10,
            embargo_bars=5,
            max_horizon_bars=5,
        )
        # Insufficient length (need 20 + 5 + 10 = 35).
        with pytest.raises(ValueError, match="insufficient timestamps"):
            generate_folds(_daily_timestamps(34), cfg)

        # Duplicate / unsorted timestamps rejected.
        ts = list(_daily_timestamps(40))
        ts[10] = ts[9]
        with pytest.raises(ValueError, match="strictly increasing"):
            generate_folds(ts, cfg)

        # Naive timestamp rejected.
        naive_ts = [datetime(2024, 1, 2, 21, 0) + timedelta(days=i) for i in range(40)]
        with pytest.raises(ValueError, match="UTC-aware"):
            generate_folds(naive_ts, cfg)

    def test_rolling_and_anchored_fold_boundaries_and_embargo(self) -> None:
        ts = _daily_timestamps(70)
        rolling_cfg = WalkForwardConfig(
            mode="rolling",
            train_bars=20,
            test_bars=10,
            step_bars=10,
            embargo_bars=5,
            max_horizon_bars=5,
        )
        rolling_folds = generate_folds(ts, rolling_cfg)
        # Fold 0: train 0..19, embargo 20..24, test 25..34
        # Fold 1: train 10..29, embargo 30..34, test 35..44
        # Fold 2: train 20..39, embargo 40..44, test 45..54
        # Fold 3: train 30..49, embargo 50..54, test 55..64
        assert len(rolling_folds) == 4
        for k, fold in enumerate(rolling_folds):
            assert fold.fold_index == k
            assert fold.train_start_idx == k * 10
            assert fold.train_end_idx == k * 10 + 19
            assert fold.train_bar_count == 20
            assert fold.test_start_idx == fold.train_end_idx + 6
            assert fold.test_end_idx == fold.test_start_idx + 9
            assert fold.test_bar_count == 10
            assert fold.test_start_idx - fold.train_end_idx - 1 == 5
            assert fold.train_end_ts < fold.embargo_start_ts <= fold.embargo_end_ts
            assert fold.embargo_end_ts < fold.test_start_ts <= fold.test_end_ts
        for prev_f, next_f in zip(rolling_folds, rolling_folds[1:], strict=False):
            assert prev_f.test_end_idx < next_f.test_start_idx
            assert prev_f.test_end_ts < next_f.test_start_ts

        anchored_cfg = WalkForwardConfig(
            mode="anchored",
            train_bars=20,
            test_bars=10,
            step_bars=10,
            embargo_bars=5,
            max_horizon_bars=5,
        )
        anchored_folds = generate_folds(ts, anchored_cfg)
        assert len(anchored_folds) == 4
        for k, fold in enumerate(anchored_folds):
            assert fold.train_start_idx == 0
            assert fold.train_end_idx == 19 + k * 10
            assert fold.train_bar_count == 20 + k * 10
            assert fold.test_start_idx == fold.train_end_idx + 6
            assert fold.test_end_idx == fold.test_start_idx + 9


class TestFoldIsolationT1c:
    """T1(c): strict train-only fit (R4) catches embargo/OOS/full-sample peeks."""

    def test_t1c_fit_attempting_full_sample_or_oos_read_raises_lookahead(self) -> None:
        bars = _make_multi_symbol_bars(60)
        distinct_ts = sorted({b.available_ts for b in bars})
        cfg = WalkForwardConfig(
            mode="rolling",
            train_bars=20,
            test_bars=10,
            step_bars=10,
            embargo_bars=5,
            max_horizon_bars=5,
        )
        folds = generate_folds(distinct_ts, cfg)
        first_embargo_ts = folds[0].embargo_start_ts
        first_oos_ts = folds[0].test_start_ts
        last_sample_ts = distinct_ts[-1]

        class _LeakyFitStrategy:
            def __init__(self, attack: str) -> None:
                self._attack = attack

            @property
            def strategy_id(self) -> str:
                return f"leaky_fit_{self._attack}"

            def fit(self, train_gateway: PITGateway) -> None:
                if self._attack == "embargo_bar":
                    train_gateway.get_bar("SPY", first_embargo_ts)
                elif self._attack == "full_sample_end_ts":
                    train_gateway.get_bars("SPY", end_ts=last_sample_ts)
                elif self._attack == "oos_snapshot":
                    train_gateway.snapshot(asof_ts=first_oos_ts)
                elif self._attack == "widen_cap":
                    train_gateway.capped_at(first_oos_ts)

            def on_bar(
                self,
                snapshot: MarketSnapshot,
                context: StrategyContext,
            ) -> tuple[OrderIntent, ...]:
                return ()

        for attack in (
            "embargo_bar",
            "full_sample_end_ts",
            "oos_snapshot",
            "widen_cap",
        ):
            with pytest.raises(LookAheadViolationError):
                run_walk_forward(
                    bars,
                    _LeakyFitStrategy(attack),
                    cfg,
                    initial_cash_micros=50_000 * MICRO,
                )

    def test_t1c_fit_only_sees_fold_train_window_rolling_and_anchored(self) -> None:
        bars = _make_multi_symbol_bars(60)
        distinct_ts = sorted({b.available_ts for b in bars})

        for mode in ("rolling", "anchored"):
            cfg = WalkForwardConfig(
                mode=mode,  # type: ignore[arg-type]
                train_bars=20,
                test_bars=10,
                step_bars=10,
                embargo_bars=5,
                max_horizon_bars=5,
            )
            folds = generate_folds(distinct_ts, cfg)
            observed_spans: list[tuple[int, int, int]] = []

            class _InspectFitStrategy:
                @property
                def strategy_id(self) -> str:
                    return "inspect_fit"

                def fit(self, train_gateway: PITGateway) -> None:
                    seen_bars = train_gateway.get_bars("SPY")
                    observed_spans.append(
                        (
                            len(seen_bars),
                            seen_bars[0].available_ts,
                            seen_bars[-1].available_ts,
                        )
                    )

                def on_bar(
                    self,
                    snapshot: MarketSnapshot,
                    context: StrategyContext,
                ) -> tuple[OrderIntent, ...]:
                    return ()

            run_walk_forward(
                bars,
                _InspectFitStrategy(),
                cfg,
                initial_cash_micros=50_000 * MICRO,
            )
            assert len(observed_spans) == len(folds)
            for fold, (count, first_ts, last_ts) in zip(
                folds, observed_spans, strict=True
            ):
                assert count == fold.train_bar_count
                assert first_ts == fold.train_start_ts
                assert last_ts == fold.train_end_ts
                assert last_ts < fold.embargo_start_ts
                assert last_ts < fold.test_start_ts


class TestWalkForwardExecutionAndConservation:
    """End-to-end OOS walk-forward aggregation, T6 conservation, and T7 determinism."""

    def test_walk_forward_aggregation_conservation_and_determinism_t7(self) -> None:
        bars = _make_multi_symbol_bars(70)
        cfg = WalkForwardConfig(
            mode="rolling",
            train_bars=20,
            test_bars=10,
            step_bars=10,
            embargo_bars=5,
            max_horizon_bars=5,
        )
        cost_model = CostModel(
            cost_model_version="v1",
            commission_per_order_micros=1 * MICRO,
            half_spread_bps_ppm=300,
            slippage_bps_ppm=200,
            reg_fee_bps_ppm=50,
        )
        initial_cash = 100_000 * MICRO

        res1 = run_walk_forward(
            bars,
            lambda: SimpleMomentumBaseline(
                SimpleMomentumConfig(
                    lookback_bars=5,
                    skip_bars=0,
                    rebalance_every_bars=3,
                    top_k=2,
                    horizon_bars=5,
                    stop_loss_ppm=40_000,
                )
            ),
            cfg,
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
            role="baseline",
        )
        res2 = run_walk_forward(
            bars,
            lambda: SimpleMomentumBaseline(
                SimpleMomentumConfig(
                    lookback_bars=5,
                    skip_bars=0,
                    rebalance_every_bars=3,
                    top_k=2,
                    horizon_bars=5,
                    stop_loss_ppm=40_000,
                )
            ),
            cfg,
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
            role="baseline",
        )

        # T7: exact determinism across repeated runs.
        assert res1.events_hash == res2.events_hash
        assert res1.state_hash == res2.state_hash
        assert res1.combined_summary == res2.combined_summary
        assert res1.combined_equity_curve == res2.combined_equity_curve
        assert res1.combined_returns == res2.combined_returns
        assert len(res1.folds) == 4
        assert len(res1.combined_bar_timestamps) == 40
        assert len(res1.combined_equity_curve) == 41

        # Exact zero-tolerance T6 conservation on combined EndOfRunSummary.
        summ = res1.combined_summary
        lhs = summ.cash_micros + summ.positions_value_micros - summ.initial_cash_micros
        rhs_net = (
            summ.realized_pnl_micros
            + summ.unrealized_pnl_micros
            + summ.dividends_total_micros
            - summ.llm_cost_total_micros
        )
        rhs_gross = (
            summ.gross_realized_pnl_micros
            + summ.gross_unrealized_pnl_micros
            + summ.dividends_total_micros
            - summ.fees_total_micros
            - summ.llm_cost_total_micros
        )
        assert lhs == rhs_net
        assert lhs == rhs_gross

        # Zero floats in canonical payloads; floats only at reporting boundary.
        _assert_no_floats(res1.to_canonical())
        report = res1.combined_metrics.to_float_report()
        assert isinstance(report["net_return"], float)
        assert isinstance(report["fees_total_usd"], float)

        # Role is included in canonical hashes (candidate vs baseline differs).
        cand_res = run_walk_forward(
            bars,
            lambda: BuyAndHoldBaseline(BuyAndHoldConfig(benchmark_symbol="SPY")),
            cfg,
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
            role="candidate",
        )
        base_res = run_walk_forward(
            bars,
            lambda: BuyAndHoldBaseline(BuyAndHoldConfig(benchmark_symbol="SPY")),
            cfg,
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
            role="baseline",
        )
        assert cand_res.role == "candidate"
        assert base_res.role == "baseline"
        assert cand_res.state_hash != base_res.state_hash
        assert to_utc_us(datetime(2024, 1, 2, 21, 0, tzinfo=UTC)) > 0
