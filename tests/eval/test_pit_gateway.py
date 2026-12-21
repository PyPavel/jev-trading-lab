"""Tests for PIT gateway and look-ahead canary (P3-1: T1, R1, R2, R5, R9)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from jev_trading_lab.eval import pit_gateway as pit_module
from jev_trading_lab.eval.baselines import (
    BuyAndHoldBaseline,
    BuyAndHoldConfig,
    SimpleMomentumBaseline,
    SimpleMomentumConfig,
    max_affordable_qty_units,
)
from jev_trading_lab.eval.pit_gateway import (
    LookAheadViolationError,
    MarketSnapshot,
    PITGateway,
    PITRecord,
    UniverseMember,
    compute_available_ts,
    fixed_clock,
    make_raw_bar,
    to_utc_us,
)
from jev_trading_lab.eval.walk_forward import (
    OrderIntent,
    StrategyContext,
    run_backtest,
)
from jev_trading_lab.ledger import MICRO, CostModel, MarketBar


def _day_open_close(day_index: int) -> tuple[datetime, datetime]:
    base = datetime(2025, 1, 2, 14, 30, tzinfo=UTC) + timedelta(days=day_index)
    return base, base + timedelta(hours=6, minutes=30)


def _make_series(
    symbol: str,
    closes_usd: Sequence[int],
    *,
    published_delay: timedelta | None = None,
) -> list[MarketBar]:
    bars: list[MarketBar] = []
    prev_close = closes_usd[0] * MICRO
    for idx, close_usd in enumerate(closes_usd):
        open_dt, close_dt = _day_open_close(idx)
        close_px = close_usd * MICRO
        open_px = prev_close
        high_px = max(open_px, close_px) + MICRO
        low_px = max(1, min(open_px, close_px) - MICRO)
        pub_dt = None if published_delay is None else close_dt + published_delay
        bars.append(
            make_raw_bar(
                instrument_id=symbol,
                bar_ts_open=open_dt,
                bar_ts_close=close_dt,
                published_ts=pub_dt,
                open_micros=open_px,
                high_micros=high_px,
                low_micros=low_px,
                close_micros=close_px,
                volume_units=10_000 * MICRO,
            )
        )
        prev_close = close_px
    return bars


class TestLookAheadCanaryT1:
    """T1(a) and T1(b): fail-closed look-ahead detection and oracle canary."""

    def test_t1a_gateway_queries_past_asof_raise_lookahead_error(self) -> None:
        assert issubclass(LookAheadViolationError, ValueError)
        bars = _make_series("SPY", [100, 102, 105, 103, 108])
        asof_bar = bars[2]
        future_bar = bars[3]
        gw = PITGateway(bars, clock=fixed_clock(asof_bar.available_ts))

        # Valid queries at <= asof_ts succeed.
        assert gw.get_bar("SPY", asof_bar.bar_ts_close) == asof_bar
        assert len(gw.get_bars("SPY", end_ts=asof_bar.bar_ts_close)) == 3

        # T1(a): any ts > asof_ts MUST raise LookAheadViolationError (never clamp).
        with pytest.raises(LookAheadViolationError):
            gw.get_bar("SPY", future_bar.bar_ts_close)

        with pytest.raises(LookAheadViolationError):
            gw.get_bars("SPY", end_ts=future_bar.bar_ts_close)

        with pytest.raises(LookAheadViolationError):
            gw.get_bars("SPY", start_ts=future_bar.bar_ts_close)

        with pytest.raises(LookAheadViolationError):
            gw.snapshot(asof_ts=future_bar.available_ts)

        with pytest.raises(LookAheadViolationError):
            gw.get_universe(asof_ts=future_bar.available_ts)

        with pytest.raises(LookAheadViolationError):
            gw.get_records("SPY", end_ts=future_bar.available_ts)

    def test_t1a_max_asof_ts_ceiling_cannot_be_exceeded_or_widened(self) -> None:
        bars = _make_series("SPY", [100, 101, 102, 103, 104])
        clock_ts = bars[1].available_ts

        def _clock() -> datetime:
            return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=clock_ts)

        gw = PITGateway(bars, clock=_clock, max_asof_ts=bars[2].available_ts)
        assert gw.current_asof_ts() == bars[1].available_ts

        # Advancing clock past max_asof_ts fails closed on any access.
        clock_ts = bars[3].available_ts
        with pytest.raises(LookAheadViolationError):
            gw.current_asof_ts()
        with pytest.raises(LookAheadViolationError):
            gw.get_bars("SPY")
        with pytest.raises(LookAheadViolationError):
            gw.snapshot()

        # Widening an existing max_asof_ts ceiling fails closed.
        clock_ts = bars[1].available_ts
        with pytest.raises(LookAheadViolationError):
            gw.capped_at(bars[3].available_ts)

    def test_t1b_public_snapshot_cannot_construct_oracle_and_immutability_holds(
        self,
    ) -> None:
        bars = _make_series("SPY", [100, 110, 95, 115, 90])
        gw = PITGateway(bars, clock=fixed_clock(bars[1].available_ts))
        snap = gw.snapshot()

        # Only bars <= asof_ts exist anywhere in MarketSnapshot.
        assert snap.asof_ts == bars[1].available_ts
        assert snap.get_bars("SPY") == (bars[0], bars[1])
        assert snap.get_latest_bar("SPY") == bars[1]
        assert all(
            bar.available_ts <= snap.asof_ts
            for sym_bars in snap.bars_by_symbol.values()
            for bar in sym_bars
        )

        # Asking MarketSnapshot for t+1 fails closed.
        with pytest.raises(LookAheadViolationError):
            snap.get_bar("SPY", bars[2].bar_ts_close)

        # Direct construction with a future bar fails closed.
        with pytest.raises(LookAheadViolationError):
            MarketSnapshot(
                asof_ts=bars[1].available_ts,
                universe=("SPY",),
                bars_by_symbol={"SPY": (bars[0], bars[1], bars[2])},
                latest_bars={"SPY": bars[2]},
                records_by_symbol={},
            )

        # MarketSnapshot and its internal mappings are deeply immutable.
        with pytest.raises(FrozenInstanceError):
            snap.asof_ts = bars[2].available_ts  # type: ignore[misc]
        with pytest.raises(TypeError):
            snap.bars_by_symbol["SPY"] = ()  # type: ignore[index]
        with pytest.raises(TypeError):
            snap.latest_bars["SPY"] = bars[0]  # type: ignore[index]

    def test_t1b_canary_monkey_disabled_pit_guard_lets_oracle_earn_absurd_return(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Volatile zero-drift oscillating series: $100 -> $106 -> $100 -> $94 -> $100.
        # Over 60 bars, Buy & Hold ends near 0%, while an oracle peeking at t+1 close
        # buys every up-swing and exits before every down-swing.
        cycle = [100, 106, 100, 94]
        closes = [cycle[i % len(cycle)] for i in range(61)]
        bars = _make_series("SPY", closes)
        cost_model = CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=500,
            slippage_bps_ppm=500,
            commission_bps_ppm=200,
            reg_fee_bps_ppm=100,
        )
        initial_cash = 100_000 * MICRO

        # Non-leaking baselines under normal PIT enforcement.
        bh_res = run_backtest(
            bars,
            BuyAndHoldBaseline(BuyAndHoldConfig(benchmark_symbol="SPY")),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )
        mom_res = run_backtest(
            bars,
            SimpleMomentumBaseline(
                SimpleMomentumConfig(
                    lookback_bars=2,
                    skip_bars=0,
                    rebalance_every_bars=1,
                    top_k=1,
                    horizon_bars=None,
                    stop_loss_ppm=None,
                )
            ),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )

        # Test-only oracle strategy that tries to read the bar strictly after asof_ts.
        class _OracleTPlus1Strategy:
            @property
            def strategy_id(self) -> str:
                return "test_oracle_t_plus_1"

            def fit(self, train_gateway: PITGateway) -> None:
                return None

            def on_bar(
                self,
                snapshot: MarketSnapshot,
                context: StrategyContext,
            ) -> tuple[OrderIntent, ...]:
                all_visible = snapshot.get_bars("SPY")
                future_bars = [
                    b for b in all_visible if b.available_ts > snapshot.asof_ts
                ]
                if not future_bars:
                    return ()
                next_bar = future_bars[0]
                held = next(
                    (
                        pos
                        for pos in context.portfolio.positions
                        if pos.instrument_id == "SPY"
                    ),
                    None,
                )
                # Peek at next bar's open -> close return!
                if next_bar.close_micros > next_bar.open_micros and held is None:
                    qty = max_affordable_qty_units(
                        context.portfolio.cash_micros,
                        next_bar.open_micros,
                        context.cost_model,
                        volume_units=next_bar.volume_units,
                        price_buffer_ppm=0,
                    )
                    if qty > 0:
                        return (
                            OrderIntent(
                                instrument_id="SPY",
                                side="BUY",
                                qty_units=qty,
                            ),
                        )
                if next_bar.close_micros < next_bar.open_micros and held is not None:
                    return (
                        OrderIntent(
                            instrument_id="SPY",
                            side="SELL",
                            qty_units=held.qty_units,
                            exit_reason="signal",
                        ),
                    )
                return ()

        # With PIT guard active, the oracle sees ZERO future bars and never trades.
        guarded_oracle = run_backtest(
            bars,
            _OracleTPlus1Strategy(),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )
        assert guarded_oracle.summary.closed_trades == 0
        assert guarded_oracle.metrics.net_return == Decimal(0)

        # Now explicitly monkey-disable the PIT visibility guard INSIDE THIS TEST ONLY.
        monkeypatch.setattr(pit_module, "_is_pit_visible", lambda _avail, _asof: True)
        leaking_oracle = run_backtest(
            bars,
            _OracleTPlus1Strategy(),
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
        )

        # Leaking oracle earns an absurdly high return vs non-leaking baselines.
        assert leaking_oracle.metrics.net_return > Decimal("1.0")
        assert leaking_oracle.metrics.net_return > bh_res.metrics.net_return + Decimal(
            "1.0"
        )
        assert leaking_oracle.metrics.net_return > mom_res.metrics.net_return + Decimal(
            "1.0"
        )


class TestPITAvailabilityTimestampsAndUniverse:
    """R1, R2, R5, R9 and raw-only enforcement."""

    def test_available_ts_equals_max_of_event_and_published(self) -> None:
        event_dt = datetime(2025, 3, 10, 21, 0, tzinfo=UTC)
        late_pub = event_dt + timedelta(hours=3)
        early_pub = event_dt - timedelta(hours=1)

        assert compute_available_ts(event_dt) == to_utc_us(event_dt)
        assert compute_available_ts(event_dt, late_pub) == to_utc_us(late_pub)
        assert compute_available_ts(event_dt, early_pub) == to_utc_us(event_dt)

        # Delayed bar is invisible at bar_ts_close and visible at published_ts.
        delayed_bars = _make_series(
            "AAPL", [150, 152], published_delay=timedelta(hours=2)
        )
        bar0 = delayed_bars[0]
        assert bar0.available_ts == bar0.bar_ts_close + 2 * 3600 * MICRO

        gw_at_close = PITGateway(delayed_bars, clock=fixed_clock(bar0.bar_ts_close))
        assert gw_at_close.get_bar("AAPL", bar0.bar_ts_close) is None
        assert gw_at_close.get_bars("AAPL") == ()

        gw_at_pub = PITGateway(delayed_bars, clock=fixed_clock(bar0.available_ts))
        assert gw_at_pub.get_bar("AAPL", bar0.bar_ts_close) == bar0
        assert gw_at_pub.get_bars("AAPL") == (bar0,)

        # PITRecord enforces available_ts = max(event_ts, published_ts).
        rec_late = PITRecord(
            instrument_id="AAPL",
            record_type="earnings",
            event_ts=to_utc_us(event_dt),
            published_ts=to_utc_us(late_pub),
            payload={"eps_micros": 1_500_000},
        )
        assert rec_late.effective_available_ts == to_utc_us(late_pub)

        rec_early = PITRecord(
            instrument_id="AAPL",
            record_type="guidance",
            event_ts=to_utc_us(event_dt),
            published_ts=to_utc_us(early_pub),
            payload={"note": "preannounced"},
        )
        assert rec_early.effective_available_ts == to_utc_us(event_dt)

        # Mismatched explicit available_ts is rejected.
        with pytest.raises(ValueError, match="available_ts"):
            PITRecord(
                instrument_id="AAPL",
                record_type="earnings",
                event_ts=to_utc_us(event_dt),
                published_ts=to_utc_us(late_pub),
                available_ts=to_utc_us(event_dt),
            )

        gw_rec_before = PITGateway(
            (),
            clock=fixed_clock(event_dt),
            records=(rec_late, rec_early),
        )
        assert gw_rec_before.get_records("AAPL") == (rec_early,)

        gw_rec_after = PITGateway(
            (),
            clock=fixed_clock(late_pub),
            records=(rec_late, rec_early),
        )
        assert gw_rec_after.get_records("AAPL") == (rec_early, rec_late)

    def test_naive_and_non_utc_timestamps_rejected_fail_closed(self) -> None:
        naive = datetime(2025, 1, 2, 21, 0)
        est = datetime(2025, 1, 2, 16, 0, tzinfo=timezone(timedelta(hours=-5)))
        utc_dt = datetime(2025, 1, 2, 21, 0, tzinfo=UTC)

        for bad_ts in (naive, est):
            with pytest.raises(ValueError):
                to_utc_us(bad_ts)
            with pytest.raises(ValueError):
                compute_available_ts(bad_ts)
            with pytest.raises(ValueError):
                compute_available_ts(utc_dt, bad_ts)
            with pytest.raises(ValueError):
                make_raw_bar(
                    instrument_id="SPY",
                    bar_ts_open=bad_ts,
                    bar_ts_close=utc_dt,
                    open_micros=100 * MICRO,
                    high_micros=101 * MICRO,
                    low_micros=99 * MICRO,
                    close_micros=100 * MICRO,
                )

        # Injected clock returning naive datetime fails closed.
        bars = _make_series("SPY", [100, 101])
        gw_naive_clock = PITGateway(bars, clock=lambda: naive)
        with pytest.raises(ValueError, match="UTC-aware"):
            gw_naive_clock.current_asof_ts()

        gw_est_clock = PITGateway(bars, clock=lambda: est)
        with pytest.raises(ValueError, match="UTC offset zero"):
            gw_est_clock.snapshot()

        # Non-datetime/non-int types fail with TypeError.
        for wrong_type in (1.5, True, "2025-01-02T00:00:00Z"):
            with pytest.raises(TypeError):
                to_utc_us(wrong_type)

    def test_raw_only_bars_enforced(self) -> None:
        open_dt, close_dt = _day_open_close(0)
        with pytest.raises(ValueError, match="adjusted=True"):
            make_raw_bar(
                instrument_id="SPY",
                bar_ts_open=open_dt,
                bar_ts_close=close_dt,
                open_micros=100 * MICRO,
                high_micros=101 * MICRO,
                low_micros=99 * MICRO,
                close_micros=100 * MICRO,
                adjusted=True,
            )

        with pytest.raises(ValueError, match="price_adjustment"):
            make_raw_bar(
                instrument_id="SPY",
                bar_ts_open=open_dt,
                bar_ts_close=close_dt,
                open_micros=100 * MICRO,
                high_micros=101 * MICRO,
                low_micros=99 * MICRO,
                close_micros=100 * MICRO,
                price_adjustment="split_adjusted",  # type: ignore[arg-type]
            )

    def test_delisted_universe_asof_visibility_r5(self) -> None:
        spy_bars = _make_series("SPY", [100, 101, 102, 103, 104, 105])
        dead_bars = _make_series("DEAD", [50, 48, 40, 20])
        late_bars = _make_series("LATE", [200, 202, 205])[0:3]
        # Shift LATE to start on day 3.
        shifted_late: list[MarketBar] = []
        for idx, close_usd in enumerate([200, 202, 205], start=3):
            open_dt, close_dt = _day_open_close(idx)
            px = close_usd * MICRO
            shifted_late.append(
                make_raw_bar(
                    instrument_id="LATE",
                    bar_ts_open=open_dt,
                    bar_ts_close=close_dt,
                    open_micros=px,
                    high_micros=px + MICRO,
                    low_micros=px - MICRO,
                    close_micros=px,
                    volume_units=5_000 * MICRO,
                )
            )
        del late_bars

        universe = (
            UniverseMember("SPY", listed_ts=spy_bars[0].available_ts),
            UniverseMember(
                "DEAD",
                listed_ts=dead_bars[0].available_ts,
                delisted_ts=dead_bars[3].available_ts,
            ),
            UniverseMember("LATE", listed_ts=shifted_late[0].available_ts),
        )

        # delisted_ts < listed_ts fails closed.
        with pytest.raises(ValueError, match="delisted_ts"):
            UniverseMember(
                "BAD",
                listed_ts=spy_bars[2].available_ts,
                delisted_ts=spy_bars[1].available_ts,
            )

        current_dt = spy_bars[0].available_ts

        def _clock() -> datetime:
            return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=current_dt)

        gw = PITGateway(
            [*spy_bars, *dead_bars, *shifted_late],
            clock=_clock,
            universe=universe,
        )

        # Day 0: SPY and DEAD active; LATE not yet listed.
        assert gw.get_universe() == ("DEAD", "SPY")
        assert gw.snapshot().is_in_universe("DEAD")
        assert not gw.snapshot().is_in_universe("LATE")

        # Day 3 (delisting day for DEAD, listing day for LATE): all 3 visible!
        current_dt = spy_bars[3].available_ts
        assert gw.get_universe() == ("DEAD", "LATE", "SPY")

        # Day 4 (after DEAD delisted): DEAD disappears from active universe.
        current_dt = spy_bars[4].available_ts
        assert gw.get_universe() == ("LATE", "SPY")
        snap_day4 = gw.snapshot()
        assert not snap_day4.is_in_universe("DEAD")
        assert snap_day4.is_in_universe("LATE")
        assert snap_day4.is_in_universe("SPY")

    def test_capped_at_physically_isolates_future_universe_and_delistings(
        self,
    ) -> None:
        spy_bars = _make_series("SPY", [100, 101, 102, 103, 104, 105])
        early_dead_bars = _make_series("EARLY_DEAD", [40, 35, 30])
        future_dead_bars = _make_series("FUT_DEAD", [60, 58, 55, 50, 40])
        future_listed_bars: list[MarketBar] = []
        for idx, close_usd in enumerate([200, 205], start=4):
            open_dt, close_dt = _day_open_close(idx)
            px = close_usd * MICRO
            future_listed_bars.append(
                make_raw_bar(
                    instrument_id="FUT_IPO",
                    bar_ts_open=open_dt,
                    bar_ts_close=close_dt,
                    open_micros=px,
                    high_micros=px + MICRO,
                    low_micros=px - MICRO,
                    close_micros=px,
                    volume_units=5_000 * MICRO,
                )
            )

        cap_ts = spy_bars[2].available_ts
        universe = (
            UniverseMember("SPY", listed_ts=spy_bars[0].available_ts),
            UniverseMember(
                "EARLY_DEAD",
                listed_ts=early_dead_bars[0].available_ts,
                delisted_ts=early_dead_bars[1].available_ts,
            ),
            UniverseMember(
                "FUT_DEAD",
                listed_ts=future_dead_bars[0].available_ts,
                delisted_ts=future_dead_bars[4].available_ts,
            ),
            UniverseMember(
                "FUT_IPO",
                listed_ts=future_listed_bars[0].available_ts,
            ),
        )
        gw = PITGateway(
            [*spy_bars, *early_dead_bars, *future_dead_bars, *future_listed_bars],
            clock=fixed_clock(spy_bars[-1].available_ts),
            universe=universe,
        )

        capped = gw.capped_at(cap_ts)
        # Future-listed member is physically absent from capped gateway metadata.
        assert "FUT_IPO" not in capped._universe_members
        assert set(capped._universe_members) == {"EARLY_DEAD", "FUT_DEAD", "SPY"}
        # Future delisting timestamp (> cap_ts) is physically masked to None.
        assert capped._universe_members["FUT_DEAD"].delisted_ts is None
        # Historical delisting timestamp (<= cap_ts) is preserved accurately.
        assert (
            capped._universe_members["EARLY_DEAD"].delisted_ts
            == early_dead_bars[1].available_ts
        )
        assert capped.get_universe() == ("FUT_DEAD", "SPY")
