"""Stock evaluation baselines sharing the PIT + PortfolioLedger harness (P3-1).

Implements three strictly causal, integer-micros stock baselines:
1. :class:`BuyAndHoldBaseline` (:class:`BuyAndHoldConfig`)
2. :class:`SimpleMomentumBaseline` (:class:`SimpleMomentumConfig`)
3. :class:`SeededRandomBaseline` (:class:`SeededRandomConfig`) and multi-seed
   suite runner :func:`run_random_baseline_suite`.

All sizing, signal ranking, and RNG draws execute in pure built-in ``int``
arithmetic (zero ``float`` in sizing or canonical payloads).
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from typing import Final

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.eval.pit_gateway import (
    MarketSnapshot,
    PITGateway,
    PITRecord,
    TimestampInput,
    UniverseMember,
)
from jev_trading_lab.eval.walk_forward import (
    BacktestResult,
    EvaluationRole,
    OrderIntent,
    StrategyContext,
    WalkForwardConfig,
    WalkForwardResult,
    run_backtest,
    run_walk_forward,
)
from jev_trading_lab.ledger import (
    MICRO,
    CorporateAction,
    CostModel,
    ExecutionConfig,
    MarketBar,
    ceil_div,
    round_half_to_even,
)

_DECIMAL_CONTEXT: Final[Context] = Context(prec=50, rounding=ROUND_HALF_EVEN)
_MAX_INT64: Final[int] = 2**63 - 1


def _require_int(
    value: object,
    *,
    name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value.strip() == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string without NUL bytes")
    return value


def _sqrt_decimal(value: Decimal) -> Decimal:
    with localcontext(_DECIMAL_CONTEXT) as ctx:
        return ctx.sqrt(value)


def estimate_buy_debit_micros(
    qty_units: int,
    ref_px_micros: int,
    cost_model: CostModel,
    *,
    volume_units: int | None = None,
) -> int | None:
    """Return exact integer-micros BUY debit matching :class:`PortfolioLedger`.

    Returns ``None`` when ``cost_model.impact_coeff_ppm > 0`` and
    ``volume_units`` is missing or non-positive (fail-closed ``no_volume``).
    """
    qty = _require_int(qty_units, name="qty_units", minimum=1, maximum=_MAX_INT64)
    ref_px = _require_int(
        ref_px_micros, name="ref_px_micros", minimum=1, maximum=_MAX_INT64
    )
    if not isinstance(cost_model, CostModel):
        raise TypeError("cost_model must be a CostModel")

    base_adverse_ppm = cost_model.half_spread_bps_ppm + cost_model.slippage_bps_ppm
    impact_coeff = cost_model.impact_coeff_ppm
    if impact_coeff == 0:
        adverse_per_unit = ceil_div(ref_px * base_adverse_ppm, MICRO)
    else:
        if volume_units is None or volume_units <= 0:
            return None
        numerator = ref_px * (base_adverse_ppm * volume_units + impact_coeff * qty)
        adverse_per_unit = ceil_div(numerator, MICRO * volume_units)

    fill_px = ref_px + adverse_per_unit
    notional = round_half_to_even(qty * fill_px, MICRO)
    commission_num = (
        cost_model.commission_per_order_micros * MICRO
        + cost_model.commission_per_unit_micros * qty
        + cost_model.commission_bps_ppm * notional
    )
    commission = ceil_div(commission_num, MICRO)
    return notional + commission


def max_affordable_qty_units(
    budget_micros: int,
    ref_px_micros: int,
    cost_model: CostModel,
    *,
    volume_units: int | None = None,
    qty_step_units: int = 1,
    price_buffer_ppm: int = 0,
) -> int:
    """Return the largest ``qty_units`` (multiple of ``qty_step_units``) that fits
    within ``budget_micros`` after exact :class:`CostModel` BUY spread, slippage,
    impact, and round-up commission fees.
    """
    budget = _require_int(budget_micros, name="budget_micros", minimum=0)
    ref_px = _require_int(ref_px_micros, name="ref_px_micros", minimum=1)
    step = _require_int(qty_step_units, name="qty_step_units", minimum=1)
    buffer_ppm = _require_int(
        price_buffer_ppm,
        name="price_buffer_ppm",
        minimum=0,
        maximum=MICRO - 1,
    )
    if not isinstance(cost_model, CostModel):
        raise TypeError("cost_model must be a CostModel")
    if budget == 0:
        return 0
    if cost_model.impact_coeff_ppm > 0 and (volume_units is None or volume_units <= 0):
        return 0

    buffered_ref_px = ceil_div(ref_px * (MICRO + buffer_ppm), MICRO)
    min_debit = estimate_buy_debit_micros(
        step, buffered_ref_px, cost_model, volume_units=volume_units
    )
    if min_debit is None or min_debit > budget:
        return 0

    # Upper bound on steps assuming zero fees at buffered_ref_px.
    max_units = min(_MAX_INT64, (budget * MICRO) // buffered_ref_px + step)
    hi = max(1, max_units // step)
    lo = 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        debit = estimate_buy_debit_micros(
            mid * step,
            buffered_ref_px,
            cost_model,
            volume_units=volume_units,
        )
        if debit is not None and debit <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo * step


@dataclass(frozen=True, slots=True)
class BuyAndHoldConfig:
    """Immutable pre-registered configuration for Buy & Hold baseline."""

    benchmark_symbol: str = "SPY"
    allocation_ppm: int = MICRO
    price_buffer_ppm: int = 10_000
    qty_step_units: int = 1

    def __post_init__(self) -> None:
        _require_nonempty_str(self.benchmark_symbol, name="benchmark_symbol")
        _require_int(
            self.allocation_ppm,
            name="allocation_ppm",
            minimum=1,
            maximum=MICRO,
        )
        _require_int(
            self.price_buffer_ppm,
            name="price_buffer_ppm",
            minimum=0,
            maximum=MICRO - 1,
        )
        _require_int(self.qty_step_units, name="qty_step_units", minimum=1)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "allocation_ppm": self.allocation_ppm,
            "benchmark_symbol": self.benchmark_symbol,
            "price_buffer_ppm": self.price_buffer_ppm,
            "qty_step_units": self.qty_step_units,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("buy_and_hold_config", self.to_canonical())


class BuyAndHoldBaseline:
    """Buys ``benchmark_symbol`` at first available open and holds to end-of-run."""

    def __init__(self, config: BuyAndHoldConfig | None = None) -> None:
        if config is None:
            resolved = BuyAndHoldConfig()
        elif isinstance(config, BuyAndHoldConfig):
            resolved = config
        else:
            raise TypeError("config must be a BuyAndHoldConfig or None")
        self._config: BuyAndHoldConfig = resolved
        self._ever_held: bool = False
        self._retry_count: int = 0

    @property
    def config(self) -> BuyAndHoldConfig:
        return self._config

    @property
    def strategy_id(self) -> str:
        return f"buy_and_hold:{self._config.benchmark_symbol}"

    def fit(self, train_gateway: PITGateway) -> None:
        """Reset fold state without looking beyond ``train_gateway``."""
        if not isinstance(train_gateway, PITGateway):
            raise TypeError("train_gateway must be a PITGateway")
        self._ever_held = False
        self._retry_count = 0

    def on_bar(
        self,
        snapshot: MarketSnapshot,
        context: StrategyContext,
    ) -> tuple[OrderIntent, ...]:
        sym = self._config.benchmark_symbol
        for pos in context.portfolio.positions:
            if pos.instrument_id == sym and pos.qty_units > 0:
                self._ever_held = True
                return ()
        if self._ever_held:
            return ()
        if any(
            order.instrument_id == sym and order.side == "BUY"
            for order in context.portfolio.open_orders
        ):
            return ()
        if not snapshot.is_in_universe(sym):
            return ()
        latest = snapshot.get_latest_bar(sym)
        if latest is None:
            return ()

        budget = (context.portfolio.cash_micros * self._config.allocation_ppm) // MICRO
        eff_buffer = min(
            MICRO - 1,
            self._config.price_buffer_ppm + self._retry_count * 20_000,
        )
        qty = max_affordable_qty_units(
            budget,
            latest.close_micros,
            context.cost_model,
            volume_units=latest.volume_units,
            qty_step_units=self._config.qty_step_units,
            price_buffer_ppm=eff_buffer,
        )
        if qty <= 0:
            return ()
        self._retry_count += 1
        return (
            OrderIntent(
                instrument_id=sym,
                side="BUY",
                qty_units=qty,
                signal_id=f"bh-entry-{sym}",
            ),
        )


@dataclass(frozen=True, slots=True)
class SimpleMomentumConfig:
    """Immutable pre-registered configuration for 12-1 Simple Momentum baseline.

    Defaults follow ``METRICS.md`` v1: 252-bar lookback skipping the most
    recent 21 bars (12-1 momentum), rebalanced every 21 bars.
    """

    lookback_bars: int = 252
    skip_bars: int = 21
    rebalance_every_bars: int = 21
    top_k: int = 3
    horizon_bars: int | None = 20
    stop_loss_ppm: int | None = 50_000
    allocation_ppm: int = 900_000
    min_return_ppm: int = 1
    price_buffer_ppm: int = 10_000
    qty_step_units: int = 1

    def __post_init__(self) -> None:
        lookback = _require_int(self.lookback_bars, name="lookback_bars", minimum=1)
        _require_int(
            self.skip_bars,
            name="skip_bars",
            minimum=0,
            maximum=lookback - 1,
        )
        _require_int(self.rebalance_every_bars, name="rebalance_every_bars", minimum=1)
        _require_int(self.top_k, name="top_k", minimum=1)
        if self.horizon_bars is not None:
            _require_int(self.horizon_bars, name="horizon_bars", minimum=1)
        if self.stop_loss_ppm is not None:
            _require_int(
                self.stop_loss_ppm,
                name="stop_loss_ppm",
                minimum=1,
                maximum=MICRO - 1,
            )
        _require_int(
            self.allocation_ppm,
            name="allocation_ppm",
            minimum=1,
            maximum=MICRO,
        )
        _require_int(self.min_return_ppm, name="min_return_ppm")
        _require_int(
            self.price_buffer_ppm,
            name="price_buffer_ppm",
            minimum=0,
            maximum=MICRO - 1,
        )
        _require_int(self.qty_step_units, name="qty_step_units", minimum=1)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "allocation_ppm": self.allocation_ppm,
            "horizon_bars": self.horizon_bars,
            "lookback_bars": self.lookback_bars,
            "min_return_ppm": self.min_return_ppm,
            "price_buffer_ppm": self.price_buffer_ppm,
            "qty_step_units": self.qty_step_units,
            "rebalance_every_bars": self.rebalance_every_bars,
            "skip_bars": self.skip_bars,
            "stop_loss_ppm": self.stop_loss_ppm,
            "top_k": self.top_k,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("simple_momentum_config", self.to_canonical())


class SimpleMomentumBaseline:
    """Trailing-return cross-sectional momentum strictly from ``<= asof_ts`` bars."""

    def __init__(self, config: SimpleMomentumConfig | None = None) -> None:
        if config is None:
            resolved = SimpleMomentumConfig()
        elif isinstance(config, SimpleMomentumConfig):
            resolved = config
        else:
            raise TypeError("config must be a SimpleMomentumConfig or None")
        self._config: SimpleMomentumConfig = resolved

    @property
    def config(self) -> SimpleMomentumConfig:
        return self._config

    @property
    def strategy_id(self) -> str:
        return "simple_momentum"

    def fit(self, train_gateway: PITGateway) -> None:
        """Stateless trailing-return baseline; validates train gateway contract."""
        if not isinstance(train_gateway, PITGateway):
            raise TypeError("train_gateway must be a PITGateway")

    def on_bar(
        self,
        snapshot: MarketSnapshot,
        context: StrategyContext,
    ) -> tuple[OrderIntent, ...]:
        if context.bar_index % self._config.rebalance_every_bars != 0:
            return ()

        needed = self._config.lookback_bars + 1
        end_offset = -(self._config.skip_bars + 1)
        start_offset = -(self._config.lookback_bars + 1)
        scored: list[tuple[int, str, MarketBar]] = []
        for sym in snapshot.universe:
            bars = snapshot.get_bars(sym, lookback=needed)
            if len(bars) < needed:
                continue
            start_px = bars[start_offset].close_micros
            end_px = bars[end_offset].close_micros
            delta = end_px - start_px
            ret_ppm = (delta * MICRO) // start_px
            if ret_ppm < self._config.min_return_ppm:
                continue
            rank_score = (delta * MICRO * MICRO) // start_px
            # bars[-1] is strictly for sizing and stops, never ranking.
            scored.append((rank_score, sym, bars[-1]))

        scored.sort(key=lambda item: (-item[0], item[1]))
        selected = scored[: self._config.top_k]
        target_symbols = {sym for _, sym, _ in selected}

        held_by_sym = {
            pos.instrument_id: pos
            for pos in context.portfolio.positions
            if pos.qty_units > 0
        }
        pending_sells = {
            order.instrument_id
            for order in context.portfolio.open_orders
            if order.side == "SELL"
        }
        pending_buys = {
            order.instrument_id
            for order in context.portfolio.open_orders
            if order.side == "BUY"
        }

        intents: list[OrderIntent] = []

        for sym in sorted(held_by_sym):
            if sym not in target_symbols and sym not in pending_sells:
                intents.append(
                    OrderIntent(
                        instrument_id=sym,
                        side="SELL",
                        qty_units=held_by_sym[sym].qty_units,
                        exit_reason="signal",
                        signal_id=f"mom-exit-{sym}-b{context.bar_index}",
                    )
                )

        remaining_cash = context.portfolio.cash_micros
        slot_budget = (
            context.portfolio.equity_micros * self._config.allocation_ppm
        ) // (MICRO * self._config.top_k)

        for _, sym, latest in selected:
            if sym in held_by_sym or sym in pending_buys:
                continue
            budget = min(remaining_cash, slot_budget)
            if budget <= 0:
                continue
            qty = max_affordable_qty_units(
                budget,
                latest.close_micros,
                context.cost_model,
                volume_units=latest.volume_units,
                qty_step_units=self._config.qty_step_units,
                price_buffer_ppm=self._config.price_buffer_ppm,
            )
            if qty <= 0:
                continue
            buffered_px = ceil_div(
                latest.close_micros * (MICRO + self._config.price_buffer_ppm),
                MICRO,
            )
            est_debit = estimate_buy_debit_micros(
                qty,
                buffered_px,
                context.cost_model,
                volume_units=latest.volume_units,
            )
            if est_debit is None or est_debit > remaining_cash:
                continue
            stop_micros = (
                None
                if self._config.stop_loss_ppm is None
                else max(
                    1,
                    (latest.close_micros * (MICRO - self._config.stop_loss_ppm))
                    // MICRO,
                )
            )
            intents.append(
                OrderIntent(
                    instrument_id=sym,
                    side="BUY",
                    qty_units=qty,
                    stop_micros=stop_micros,
                    horizon_bars=self._config.horizon_bars,
                    signal_id=f"mom-entry-{sym}-b{context.bar_index}",
                )
            )
            remaining_cash -= est_debit

        return tuple(intents)


@dataclass(frozen=True, slots=True)
class SeededRandomConfig:
    """Immutable pre-registered configuration for Seeded Random baseline."""

    seed: int = 0
    entry_prob_ppm: int = 100_000
    horizon_bars: int = 5
    allocation_ppm: int = 200_000
    max_positions: int = 5
    price_buffer_ppm: int = 10_000
    qty_step_units: int = 1

    def __post_init__(self) -> None:
        _require_int(self.seed, name="seed")
        _require_int(
            self.entry_prob_ppm,
            name="entry_prob_ppm",
            minimum=0,
            maximum=MICRO,
        )
        _require_int(self.horizon_bars, name="horizon_bars", minimum=1)
        _require_int(
            self.allocation_ppm,
            name="allocation_ppm",
            minimum=1,
            maximum=MICRO,
        )
        _require_int(self.max_positions, name="max_positions", minimum=1)
        _require_int(
            self.price_buffer_ppm,
            name="price_buffer_ppm",
            minimum=0,
            maximum=MICRO - 1,
        )
        _require_int(self.qty_step_units, name="qty_step_units", minimum=1)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "allocation_ppm": self.allocation_ppm,
            "entry_prob_ppm": self.entry_prob_ppm,
            "horizon_bars": self.horizon_bars,
            "max_positions": self.max_positions,
            "price_buffer_ppm": self.price_buffer_ppm,
            "qty_step_units": self.qty_step_units,
            "seed": self.seed,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("seeded_random_config", self.to_canonical())


class SeededRandomBaseline:
    """Seeded random-entry baseline using an isolated ``random.Random(seed)``."""

    def __init__(self, config: SeededRandomConfig | None = None) -> None:
        if config is None:
            resolved = SeededRandomConfig()
        elif isinstance(config, SeededRandomConfig):
            resolved = config
        else:
            raise TypeError("config must be a SeededRandomConfig or None")
        self._config: SeededRandomConfig = resolved
        self._rng: random.Random = random.Random(resolved.seed)

    @property
    def config(self) -> SeededRandomConfig:
        return self._config

    @property
    def strategy_id(self) -> str:
        return f"seeded_random:{self._config.seed}"

    def fit(self, train_gateway: PITGateway) -> None:
        """Deterministically re-seed isolated RNG per fold (never global RNG)."""
        if not isinstance(train_gateway, PITGateway):
            raise TypeError("train_gateway must be a PITGateway")
        digest = canonical_hash(
            "seeded_random_fold",
            {
                "seed": self._config.seed,
                "train_end_ts": train_gateway.max_asof_ts,
            },
        )
        self._rng = random.Random(int(digest[:16], 16))

    def on_bar(
        self,
        snapshot: MarketSnapshot,
        context: StrategyContext,
    ) -> tuple[OrderIntent, ...]:
        if self._config.entry_prob_ppm == 0:
            return ()

        held_syms = {
            pos.instrument_id
            for pos in context.portfolio.positions
            if pos.qty_units > 0
        }
        pending_syms = {order.instrument_id for order in context.portfolio.open_orders}
        pending_buy_count = sum(
            1 for order in context.portfolio.open_orders if order.side == "BUY"
        )
        active_count = len(held_syms) + pending_buy_count
        if active_count >= self._config.max_positions:
            return ()

        candidates = [
            sym
            for sym in snapshot.universe
            if sym not in held_syms
            and sym not in pending_syms
            and snapshot.get_latest_bar(sym) is not None
        ]
        if not candidates:
            return ()

        self._rng.shuffle(candidates)
        remaining_cash = context.portfolio.cash_micros
        target_budget = (
            context.portfolio.equity_micros * self._config.allocation_ppm
        ) // MICRO

        intents: list[OrderIntent] = []
        for sym in candidates:
            if active_count >= self._config.max_positions:
                break
            draw = self._rng.randrange(MICRO)
            if draw >= self._config.entry_prob_ppm:
                continue
            latest = snapshot.get_latest_bar(sym)
            if latest is None:
                continue
            budget = min(remaining_cash, target_budget)
            if budget <= 0:
                continue
            qty = max_affordable_qty_units(
                budget,
                latest.close_micros,
                context.cost_model,
                volume_units=latest.volume_units,
                qty_step_units=self._config.qty_step_units,
                price_buffer_ppm=self._config.price_buffer_ppm,
            )
            if qty <= 0:
                continue
            buffered_px = ceil_div(
                latest.close_micros * (MICRO + self._config.price_buffer_ppm),
                MICRO,
            )
            est_debit = estimate_buy_debit_micros(
                qty,
                buffered_px,
                context.cost_model,
                volume_units=latest.volume_units,
            )
            if est_debit is None or est_debit > remaining_cash:
                continue
            intents.append(
                OrderIntent(
                    instrument_id=sym,
                    side="BUY",
                    qty_units=qty,
                    horizon_bars=self._config.horizon_bars,
                    signal_id=f"rand-entry-{self._config.seed}-{sym}-b{context.bar_index}",
                )
            )
            remaining_cash -= est_debit
            active_count += 1

        return tuple(intents)


@dataclass(frozen=True, slots=True)
class RandomBaselineSuiteResult:
    """Multi-seed summary across :class:`SeededRandomBaseline` runs."""

    seeds: tuple[int, ...]
    runs: tuple[BacktestResult | WalkForwardResult, ...]
    net_returns: tuple[Decimal, ...]
    mean_net_return: Decimal
    std_net_return: Decimal
    se_net_return: Decimal
    min_net_return: Decimal
    max_net_return: Decimal
    spread_net_return: Decimal
    mean_fees_micros: int
    mean_slippage_micros: int
    mean_trades: Decimal

    def to_float_summary(self) -> dict[str, float]:
        """Export float summary strictly at the reporting boundary."""
        return {
            "mean_fees_usd": lab_metrics.money_usd(self.mean_fees_micros),
            "mean_net_return": float(self.mean_net_return),
            "mean_slippage_usd": lab_metrics.money_usd(self.mean_slippage_micros),
            "mean_trades": float(self.mean_trades),
            "max_net_return": float(self.max_net_return),
            "min_net_return": float(self.min_net_return),
            "se_net_return": float(self.se_net_return),
            "spread_net_return": float(self.spread_net_return),
            "std_net_return": float(self.std_net_return),
        }


def _make_random_factory(
    config: SeededRandomConfig,
) -> Callable[[], SeededRandomBaseline]:
    def _factory() -> SeededRandomBaseline:
        return SeededRandomBaseline(config)

    return _factory


def run_random_baseline_suite(
    bars: Sequence[MarketBar],
    *,
    seeds: Sequence[int],
    initial_cash_micros: int,
    base_config: SeededRandomConfig | None = None,
    cost_model: CostModel | None = None,
    execution_config: ExecutionConfig | None = None,
    corporate_actions: Sequence[CorporateAction] = (),
    records: Sequence[PITRecord] = (),
    universe: Sequence[UniverseMember] | None = None,
    start_ts: TimestampInput | None = None,
    end_ts: TimestampInput | None = None,
    walk_forward_config: WalkForwardConfig | None = None,
    role: EvaluationRole = "baseline",
) -> RandomBaselineSuiteResult:
    """Run :class:`SeededRandomBaseline` across multiple seeds and aggregate spread."""
    if isinstance(seeds, (str, bytes)) or not isinstance(seeds, Sequence):
        raise TypeError("seeds must be a non-empty sequence of integers")
    if len(seeds) == 0:
        raise ValueError("seeds must be non-empty")
    validated_seeds: list[int] = []
    seen: set[int] = set()
    for raw_seed in seeds:
        seed = _require_int(raw_seed, name="seed")
        if seed in seen:
            raise ValueError(f"duplicate seed in random baseline suite: {seed}")
        seen.add(seed)
        validated_seeds.append(seed)

    template = SeededRandomConfig() if base_config is None else base_config
    if not isinstance(template, SeededRandomConfig):
        raise TypeError("base_config must be a SeededRandomConfig or None")

    runs: list[BacktestResult | WalkForwardResult] = []
    net_returns: list[Decimal] = []
    fees_list: list[int] = []
    slippage_list: list[int] = []
    trades_list: list[int] = []

    for seed in validated_seeds:
        cfg = replace(template, seed=seed)
        if walk_forward_config is not None:
            wf_res = run_walk_forward(
                bars,
                _make_random_factory(cfg),
                walk_forward_config,
                initial_cash_micros=initial_cash_micros,
                cost_model=cost_model,
                execution_config=execution_config,
                corporate_actions=corporate_actions,
                records=records,
                universe=universe,
                role=role,
            )
            runs.append(wf_res)
            net_returns.append(wf_res.combined_metrics.net_return)
            fees_list.append(wf_res.combined_summary.fees_total_micros)
            slippage_list.append(wf_res.combined_summary.slippage_total_micros)
            trades_list.append(wf_res.combined_summary.closed_trades)
        else:
            bt_res = run_backtest(
                bars,
                SeededRandomBaseline(cfg),
                initial_cash_micros=initial_cash_micros,
                cost_model=cost_model,
                execution_config=execution_config,
                corporate_actions=corporate_actions,
                records=records,
                universe=universe,
                start_ts=start_ts,
                end_ts=end_ts,
                role=role,
            )
            runs.append(bt_res)
            net_returns.append(bt_res.metrics.net_return)
            fees_list.append(bt_res.summary.fees_total_micros)
            slippage_list.append(bt_res.summary.slippage_total_micros)
            trades_list.append(bt_res.summary.closed_trades)

    count = len(net_returns)
    mean_ret = sum(net_returns, start=Decimal(0)) / Decimal(count)
    if count >= 2:
        variance = sum(
            ((item - mean_ret) ** 2 for item in net_returns),
            start=Decimal(0),
        ) / Decimal(count - 1)
        std_ret = _sqrt_decimal(variance)
        se_ret = std_ret / _sqrt_decimal(Decimal(count))
    else:
        std_ret = Decimal(0)
        se_ret = Decimal(0)

    min_ret = min(net_returns)
    max_ret = max(net_returns)

    return RandomBaselineSuiteResult(
        seeds=tuple(validated_seeds),
        runs=tuple(runs),
        net_returns=tuple(net_returns),
        mean_net_return=mean_ret,
        std_net_return=std_ret,
        se_net_return=se_ret,
        min_net_return=min_ret,
        max_net_return=max_ret,
        spread_net_return=max_ret - min_ret,
        mean_fees_micros=round_half_to_even(sum(fees_list), count),
        mean_slippage_micros=round_half_to_even(sum(slippage_list), count),
        mean_trades=Decimal(sum(trades_list)) / Decimal(count),
    )
