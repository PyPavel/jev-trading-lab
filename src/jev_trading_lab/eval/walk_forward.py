"""Deterministic walk-forward engine and OOS backtest harness (P3-1: R4, T1, T7).

All money, PnL, and position sizing arithmetic executes through
:class:`jev_trading_lab.ledger.PortfolioLedger` in strict built-in ``int``
micros (``1_000_000 = $1.00``). Floating-point numbers appear only in explicit
reporting exports (:meth:`EvaluationMetrics.to_float_report`) and are never
fed into canonical hashes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Final, Literal, Protocol, runtime_checkable

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.eval.pit_gateway import (
    MarketSnapshot,
    PITGateway,
    PITRecord,
    TimestampInput,
    UniverseMember,
    fixed_clock,
    to_utc_us,
)
from jev_trading_lab.ledger import (
    ClosedTrade,
    CorporateAction,
    CostModel,
    DelistingAction,
    DividendAction,
    EndOfRunSummary,
    ExecutionConfig,
    ExitReason,
    Fill,
    LedgerSnapshot,
    MarketBar,
    Order,
    PortfolioLedger,
    Side,
    SplitAction,
    TimeInForce,
    UnmodelledCorporateAction,
    validate_raw_bars,
)

WalkForwardMode = Literal["rolling", "anchored"]
EvaluationRole = Literal["baseline", "candidate"]

_VALID_MODES: Final[frozenset[str]] = frozenset({"rolling", "anchored"})
_VALID_ROLES: Final[frozenset[str]] = frozenset({"baseline", "candidate"})
_VALID_SIDES: Final[frozenset[str]] = frozenset({"BUY", "SELL"})
_VALID_EXIT_REASONS: Final[frozenset[str]] = frozenset(
    {"signal", "stop", "horizon", "delisted"}
)
_VALID_TIFS: Final[frozenset[str]] = frozenset({"DAY", "CARRY"})


def _require_int(value: object, *, name: str, minimum: int) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value.strip() == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string without NUL bytes")
    return value


def _require_choice(value: object, *, name: str, allowed: frozenset[str]) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{name} must be one of: {choices}")
    return value


def _action_ts(action: CorporateAction) -> int:
    if isinstance(action, (SplitAction, DividendAction)):
        return action.ex_date_ts
    if isinstance(action, DelistingAction):
        return action.delist_ts
    return action.effective_ts


class _SimulationClock:
    """Mutable deterministic clock driven strictly by bar timestamps (R9)."""

    __slots__ = ("_current_dt",)

    def __init__(self, initial_ts_us: int) -> None:
        self._current_dt: datetime = utc_us_to_datetime(initial_ts_us)

    def advance(self, ts_us: int) -> None:
        self._current_dt = utc_us_to_datetime(ts_us)

    def now(self) -> datetime:
        return self._current_dt


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """Strategy-emitted order intent translated to a next-open ledger Order."""

    instrument_id: str
    side: Side
    qty_units: int
    signal_id: str | None = None
    client_order_id: str | None = None
    exit_reason: ExitReason | None = None
    stop_micros: int | None = None
    horizon_bars: int | None = None
    tif: TimeInForce = "DAY"
    carry_bars: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_int(self.qty_units, name="qty_units", minimum=1)
        if self.signal_id is not None:
            _require_nonempty_str(self.signal_id, name="signal_id")
        if self.client_order_id is not None:
            _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_choice(self.tif, name="tif", allowed=_VALID_TIFS)
        if self.carry_bars is not None:
            _require_int(self.carry_bars, name="carry_bars", minimum=0)
            if self.tif == "CARRY" and self.carry_bars == 0:
                raise ValueError("tif='CARRY' requires carry_bars >= 1 or None")
        if self.side == "BUY":
            if self.exit_reason is not None:
                raise ValueError("BUY intent cannot specify exit_reason")
            if self.stop_micros is not None:
                _require_int(self.stop_micros, name="stop_micros", minimum=1)
            if self.horizon_bars is not None:
                _require_int(self.horizon_bars, name="horizon_bars", minimum=1)
        else:
            if self.stop_micros is not None:
                raise ValueError("SELL intent cannot specify stop_micros")
            if self.horizon_bars is not None:
                raise ValueError("SELL intent cannot specify horizon_bars")
            if self.exit_reason is not None:
                _require_choice(
                    self.exit_reason, name="exit_reason", allowed=_VALID_EXIT_REASONS
                )


@dataclass(frozen=True, slots=True)
class StrategyContext:
    """Strictly causal runtime context provided alongside each MarketSnapshot."""

    bar_index: int
    portfolio: LedgerSnapshot
    cost_model: CostModel
    role: EvaluationRole = "baseline"

    def __post_init__(self) -> None:
        _require_int(self.bar_index, name="bar_index", minimum=0)
        if not isinstance(self.portfolio, LedgerSnapshot):
            raise TypeError("portfolio must be a LedgerSnapshot")
        if not isinstance(self.cost_model, CostModel):
            raise TypeError("cost_model must be a CostModel")
        _require_choice(self.role, name="role", allowed=_VALID_ROLES)


@runtime_checkable
class Strategy(Protocol):
    """Shared strategy protocol for baselines and candidates."""

    @property
    def strategy_id(self) -> str:
        """Stable identifier for this strategy."""
        ...

    def fit(self, train_gateway: PITGateway) -> None:
        """Fit strictly on the fold's train-only PITGateway (R4)."""
        ...

    def on_bar(
        self,
        snapshot: MarketSnapshot,
        context: StrategyContext,
    ) -> Sequence[OrderIntent | Order]:
        """Produce next-open orders using only ``snapshot`` (``<= asof_ts``)."""
        ...


StrategyOrFactory = Strategy | Callable[[], Strategy]


@dataclass(frozen=True, slots=True)
class WalkForwardConfig:
    """Pre-registered walk-forward validation configuration (``METRICS.md`` v1).

    Defaults: 24-month training window (``train_bars=504``), 3-month OOS window
    (``test_bars=63``), 3-month step (``step_bars=63``), and
    ``embargo_bars=6`` (``max_horizon_bars + 1`` for ``max_horizon_bars=5``).
    """

    mode: WalkForwardMode = "rolling"
    train_bars: int = 504
    test_bars: int = 63
    step_bars: int = 63
    embargo_bars: int = 6
    max_horizon_bars: int = 5

    def __post_init__(self) -> None:
        _require_choice(self.mode, name="mode", allowed=_VALID_MODES)
        train = _require_int(self.train_bars, name="train_bars", minimum=1)
        test = _require_int(self.test_bars, name="test_bars", minimum=1)
        step = _require_int(self.step_bars, name="step_bars", minimum=1)
        max_h = _require_int(self.max_horizon_bars, name="max_horizon_bars", minimum=1)
        embargo = _require_int(self.embargo_bars, name="embargo_bars", minimum=0)
        if embargo < max_h:
            raise ValueError(
                f"embargo_bars ({embargo}) must be >= max_horizon_bars ({max_h}) "
                "to prevent label/horizon overlap across train and test"
            )
        if step < test:
            raise ValueError(
                f"step_bars ({step}) must be >= test_bars ({test}) "
                "so OOS test folds do not overlap"
            )
        if train < 1:
            raise ValueError("train_bars must be positive")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "embargo_bars": self.embargo_bars,
            "max_horizon_bars": self.max_horizon_bars,
            "mode": self.mode,
            "step_bars": self.step_bars,
            "test_bars": self.test_bars,
            "train_bars": self.train_bars,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("walk_forward_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class WalkForwardFold:
    """One deterministic train / embargo / OOS-test walk-forward fold."""

    fold_index: int
    train_start_idx: int
    train_end_idx: int
    test_start_idx: int
    test_end_idx: int
    train_start_ts: int
    train_end_ts: int
    embargo_start_ts: int
    embargo_end_ts: int
    test_start_ts: int
    test_end_ts: int
    embargo_bars: int

    def __post_init__(self) -> None:
        _require_int(self.fold_index, name="fold_index", minimum=0)
        _require_int(self.train_start_idx, name="train_start_idx", minimum=0)
        _require_int(self.train_end_idx, name="train_end_idx", minimum=0)
        _require_int(self.test_start_idx, name="test_start_idx", minimum=0)
        _require_int(self.test_end_idx, name="test_end_idx", minimum=0)
        _require_int(self.embargo_bars, name="embargo_bars", minimum=1)
        if self.train_end_idx < self.train_start_idx:
            raise ValueError("train_end_idx must be >= train_start_idx")
        if self.test_end_idx < self.test_start_idx:
            raise ValueError("test_end_idx must be >= test_start_idx")
        gap = self.test_start_idx - self.train_end_idx - 1
        if gap < self.embargo_bars:
            raise ValueError("fold violates embargo gap between train and test")
        if not (
            self.train_start_ts
            <= self.train_end_ts
            < self.embargo_start_ts
            <= self.embargo_end_ts
            < self.test_start_ts
            <= self.test_end_ts
        ):
            raise ValueError("fold timestamps must be strictly ordered with embargo")

    @property
    def train_bar_count(self) -> int:
        return self.train_end_idx - self.train_start_idx + 1

    @property
    def test_bar_count(self) -> int:
        return self.test_end_idx - self.test_start_idx + 1

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "embargo_bars": self.embargo_bars,
            "embargo_end_ts": self.embargo_end_ts,
            "embargo_start_ts": self.embargo_start_ts,
            "fold_index": self.fold_index,
            "test_end_idx": self.test_end_idx,
            "test_end_ts": self.test_end_ts,
            "test_start_idx": self.test_start_idx,
            "test_start_ts": self.test_start_ts,
            "train_end_idx": self.train_end_idx,
            "train_end_ts": self.train_end_ts,
            "train_start_idx": self.train_start_idx,
            "train_start_ts": self.train_start_ts,
        }


def generate_folds(
    timestamps: Sequence[TimestampInput],
    config: WalkForwardConfig,
) -> tuple[WalkForwardFold, ...]:
    """Generate deterministic non-overlapping folds with explicit embargo gap."""
    if not isinstance(config, WalkForwardConfig):
        raise TypeError("config must be a WalkForwardConfig")
    if isinstance(timestamps, (str, bytes)) or not isinstance(timestamps, Sequence):
        raise TypeError("timestamps must be a sequence of UTC datetimes or int us")
    if len(timestamps) == 0:
        raise ValueError("timestamps must be non-empty")

    ordered: list[int] = []
    for raw_ts in timestamps:
        ts_us = to_utc_us(raw_ts, name="timestamp")
        if ordered and ts_us <= ordered[-1]:
            raise ValueError(
                "timestamps must be strictly increasing without duplicates"
            )
        ordered.append(ts_us)

    total = len(ordered)
    min_required = config.train_bars + config.embargo_bars + config.test_bars
    if total < min_required:
        raise ValueError(
            f"insufficient timestamps ({total}) for walk-forward config; "
            f"need at least {min_required} bars"
        )

    folds: list[WalkForwardFold] = []
    fold_index = 0
    while True:
        if config.mode == "rolling":
            train_start = fold_index * config.step_bars
            train_end = train_start + config.train_bars - 1
        else:
            train_start = 0
            train_end = config.train_bars - 1 + fold_index * config.step_bars

        embargo_start = train_end + 1
        embargo_end = train_end + config.embargo_bars
        test_start = embargo_end + 1
        test_end = test_start + config.test_bars - 1

        if test_end >= total:
            break

        folds.append(
            WalkForwardFold(
                fold_index=fold_index,
                train_start_idx=train_start,
                train_end_idx=train_end,
                test_start_idx=test_start,
                test_end_idx=test_end,
                train_start_ts=ordered[train_start],
                train_end_ts=ordered[train_end],
                embargo_start_ts=ordered[embargo_start],
                embargo_end_ts=ordered[embargo_end],
                test_start_ts=ordered[test_start],
                test_end_ts=ordered[test_end],
                embargo_bars=config.embargo_bars,
            )
        )
        fold_index += 1

    return tuple(folds)


@dataclass(frozen=True, slots=True)
class EvaluationMetrics:
    """Deterministic metrics computed via ``jev_trading_lab.metrics``."""

    net_return: Decimal
    max_drawdown: Decimal
    sharpe: Decimal | None
    trades: int
    hit_rate: Decimal | None
    turnover: Decimal
    fees_total_micros: int
    slippage_total_micros: int
    llm_cost_total_micros: int

    def to_float_report(self) -> dict[str, float]:
        """Export float metrics strictly at the reporting boundary."""
        report: dict[str, float] = {
            "net_return": float(self.net_return),
            "max_drawdown": float(self.max_drawdown),
            "trades": float(self.trades),
            "turnover": float(self.turnover),
            "fees_total_usd": lab_metrics.money_usd(self.fees_total_micros),
            "slippage_total_usd": lab_metrics.money_usd(self.slippage_total_micros),
            "llm_cost_total_usd": lab_metrics.money_usd(self.llm_cost_total_micros),
        }
        if self.sharpe is not None:
            report["sharpe"] = float(self.sharpe)
        if self.hit_rate is not None:
            report["hit_rate"] = float(self.hit_rate)
        return report


def _compute_metrics(
    *,
    initial_cash_micros: int,
    summary: EndOfRunSummary,
    equity_curve: Sequence[int],
    returns: Sequence[Decimal],
    fills: Sequence[Fill],
    closed_trades: Sequence[ClosedTrade],
) -> EvaluationMetrics:
    net_ret = lab_metrics.net_return(initial_cash_micros, summary.equity_micros)
    max_dd = lab_metrics.max_drawdown(equity_curve)
    sharpe_val: Decimal | None
    if len(returns) >= 2:
        try:
            sharpe_val = lab_metrics.sharpe(returns)
        except ValueError:
            sharpe_val = None
    else:
        sharpe_val = None

    total_trades = lab_metrics.trades(summary.closed_trades)
    if total_trades > 0:
        wins = sum(1 for trade in closed_trades if trade.realized_pnl_micros > 0)
        hit_rate_val: Decimal | None = lab_metrics.hit_rate(wins, total_trades)
    else:
        hit_rate_val = None

    if fills:
        mean_eq = sum(equity_curve) // len(equity_curve)
        if mean_eq > 0:
            turnover_val = lab_metrics.turnover(
                tuple(fill.notional_micros for fill in fills),
                mean_eq,
            )
        else:
            turnover_val = Decimal(0)
    else:
        turnover_val = Decimal(0)

    fees_micros = lab_metrics.fees_total_usd((summary.fees_total_micros,))
    slippage_micros = lab_metrics.slippage_total_usd((summary.slippage_total_micros,))
    llm_cost_micros = lab_metrics.llm_cost_total_usd((summary.llm_cost_total_micros,))

    return EvaluationMetrics(
        net_return=net_ret,
        max_drawdown=max_dd,
        sharpe=sharpe_val,
        trades=total_trades,
        hit_rate=hit_rate_val,
        turnover=turnover_val,
        fees_total_micros=fees_micros,
        slippage_total_micros=slippage_micros,
        llm_cost_total_micros=llm_cost_micros,
    )


@dataclass(frozen=True, slots=True)
class BacktestResult:
    """Deterministic outcome of a single backtest run over PortfolioLedger."""

    strategy_id: str
    role: EvaluationRole
    start_ts: int
    end_ts: int
    bar_timestamps: tuple[int, ...]
    equity_curve: tuple[int, ...]
    returns: tuple[Decimal, ...]
    summary: EndOfRunSummary
    events_hash: str
    state_hash: str
    fills: tuple[Fill, ...]
    closed_trades: tuple[ClosedTrade, ...]
    metrics: EvaluationMetrics

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "bar_timestamps": list(self.bar_timestamps),
            "end_ts": self.end_ts,
            "equity_curve": list(self.equity_curve),
            "events_hash": self.events_hash,
            "role": self.role,
            "start_ts": self.start_ts,
            "state_hash": self.state_hash,
            "strategy_id": self.strategy_id,
            "summary": self.summary.to_canonical(),
        }


@dataclass(frozen=True, slots=True)
class FoldResult:
    """OOS evaluation result for a single walk-forward fold."""

    fold: WalkForwardFold
    backtest: BacktestResult

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "backtest": self.backtest.to_canonical(),
            "fold": self.fold.to_canonical(),
        }


@dataclass(frozen=True, slots=True)
class WalkForwardResult:
    """Aggregated OOS results across all walk-forward folds.

    Fold boundary semantics:
    - Each fold runs on an isolated :class:`PortfolioLedger` (open positions do
      not carry across fold boundaries; end-of-fold open positions stay marked
      to close without forced liquidation).
    - Capital chains across folds with ``initial_cash_micros =
      prior_fold.summary.equity_micros``, so the combined OOS equity curve
      compounds continuously without jumps.
    - ``combined_summary.unrealized_pnl_micros`` (and
      ``gross_unrealized_pnl_micros``) is the sum of per-fold end-of-run
      unrealized PnLs across all folds so that exact zero-tolerance net and
      gross conservation telescope across the chained fold boundaries, while
      ``cash_micros``, ``positions_value_micros``, ``equity_micros``,
      ``open_positions``, and ``last_mark_micros`` reflect the final fold.
    """

    strategy_id: str
    role: EvaluationRole
    config: WalkForwardConfig
    folds: tuple[FoldResult, ...]
    combined_summary: EndOfRunSummary
    combined_bar_timestamps: tuple[int, ...]
    combined_equity_curve: tuple[int, ...]
    combined_returns: tuple[Decimal, ...]
    combined_metrics: EvaluationMetrics
    events_hash: str
    state_hash: str

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "combined_bar_timestamps": list(self.combined_bar_timestamps),
            "combined_equity_curve": list(self.combined_equity_curve),
            "combined_summary": self.combined_summary.to_canonical(),
            "config": self.config.to_canonical(),
            "events_hash": self.events_hash,
            "folds": [item.to_canonical() for item in self.folds],
            "role": self.role,
            "state_hash": self.state_hash,
            "strategy_id": self.strategy_id,
        }


def _resolve_strategy(strategy: StrategyOrFactory) -> Strategy:
    if isinstance(strategy, Strategy):
        return strategy
    if callable(strategy):
        instance = strategy()
        if not isinstance(instance, Strategy):
            raise TypeError("strategy factory must return a Strategy instance")
        return instance
    raise TypeError("strategy must implement Strategy protocol or be a factory")


def _materialize_order(
    item: OrderIntent | Order,
    *,
    strategy_id: str,
    asof_ts: int,
    bar_index: int,
    order_seq: int,
) -> Order:
    if isinstance(item, Order):
        if item.created_asof_ts != asof_ts:
            raise ValueError(
                f"Order.created_asof_ts ({item.created_asof_ts}) must match "
                f"current asof_ts ({asof_ts})"
            )
        if item.earliest_fill_bar_ts <= asof_ts:
            raise ValueError("Order.earliest_fill_bar_ts must be > asof_ts")
        return item
    if not isinstance(item, OrderIntent):
        raise TypeError("strategy.on_bar must yield OrderIntent or Order instances")
    client_order_id = (
        item.client_order_id
        if item.client_order_id is not None
        else f"{strategy_id}-b{bar_index}-o{order_seq}"
    )
    signal_id = (
        item.signal_id
        if item.signal_id is not None
        else f"sig-{strategy_id}-b{bar_index}-o{order_seq}"
    )
    return Order(
        client_order_id=client_order_id,
        signal_id=signal_id,
        instrument_id=item.instrument_id,
        side=item.side,
        qty_units=item.qty_units,
        order_type="MKT_NEXT_OPEN",
        created_asof_ts=asof_ts,
        earliest_fill_bar_ts=asof_ts + 1,
        exit_reason=item.exit_reason,
        stop_micros=item.stop_micros,
        horizon_bars=item.horizon_bars,
        tif=item.tif,
        carry_bars=item.carry_bars,
    )


def run_backtest(
    bars: Sequence[MarketBar],
    strategy: Strategy,
    *,
    initial_cash_micros: int,
    cost_model: CostModel | None = None,
    execution_config: ExecutionConfig | None = None,
    corporate_actions: Sequence[CorporateAction] = (),
    records: Sequence[PITRecord] = (),
    universe: Sequence[UniverseMember] | None = None,
    start_ts: TimestampInput | None = None,
    end_ts: TimestampInput | None = None,
    role: EvaluationRole = "baseline",
    gateway: PITGateway | None = None,
) -> BacktestResult:
    """Run a single deterministic PIT backtest over :class:`PortfolioLedger`."""
    if not isinstance(strategy, Strategy):
        raise TypeError("strategy must implement Strategy protocol")
    strategy_id = _require_nonempty_str(strategy.strategy_id, name="strategy_id")
    _require_choice(role, name="role", allowed=_VALID_ROLES)
    initial_cash = _require_int(
        initial_cash_micros, name="initial_cash_micros", minimum=1
    )
    raw_bars = validate_raw_bars(bars)
    if not raw_bars:
        raise ValueError("bars must be non-empty")

    start_us = None if start_ts is None else to_utc_us(start_ts, name="start_ts")
    end_us = None if end_ts is None else to_utc_us(end_ts, name="end_ts")
    if start_us is not None and end_us is not None and start_us > end_us:
        raise ValueError("start_ts must be <= end_ts")

    by_ts: dict[int, list[MarketBar]] = {}
    for bar in raw_bars:
        if start_us is not None and bar.available_ts < start_us:
            continue
        if end_us is not None and bar.available_ts > end_us:
            continue
        by_ts.setdefault(bar.available_ts, []).append(bar)

    ordered_ts = sorted(by_ts)
    if not ordered_ts:
        raise ValueError("no bars fall within the requested backtest window")

    first_open_us = min(bar.bar_ts_open for bar in by_ts[ordered_ts[0]])
    last_avail_us = ordered_ts[-1]
    window_actions = tuple(
        action
        for action in corporate_actions
        if first_open_us <= _action_ts(action) <= last_avail_us
    )

    sim_clock = _SimulationClock(ordered_ts[0])
    if gateway is None:
        active_gateway = PITGateway(
            raw_bars,
            clock=sim_clock.now,
            records=records,
            universe=universe,
            max_asof_ts=last_avail_us,
        )
    else:
        if not isinstance(gateway, PITGateway):
            raise TypeError("gateway must be a PITGateway or None")
        active_gateway = gateway.capped_at(last_avail_us, clock=sim_clock.now)

    ledger = PortfolioLedger(
        initial_cash_micros=initial_cash,
        cost_model=cost_model,
        execution_config=execution_config,
        corporate_actions=window_actions,
    )

    equity_curve: list[int] = [initial_cash]
    bar_returns: list[Decimal] = []

    for bar_index, asof_ts in enumerate(ordered_ts):
        sim_clock.advance(asof_ts)
        batch = sorted(by_ts[asof_ts], key=lambda b: b.instrument_id)
        ledger.process_bars(batch, asof_ts=asof_ts)

        prev_equity = equity_curve[-1]
        curr_equity = ledger.equity_micros
        equity_curve.append(curr_equity)
        if prev_equity > 0:
            bar_returns.append(
                Decimal(curr_equity - prev_equity) / Decimal(prev_equity)
            )
        else:
            bar_returns.append(Decimal(0))

        market_snap = active_gateway.snapshot(asof_ts=asof_ts)
        context = StrategyContext(
            bar_index=bar_index,
            portfolio=ledger.snapshot(),
            cost_model=ledger.cost_model,
            role=role,
        )
        emitted = strategy.on_bar(market_snap, context)
        for order_seq, item in enumerate(emitted):
            order = _materialize_order(
                item,
                strategy_id=strategy_id,
                asof_ts=asof_ts,
                bar_index=bar_index,
                order_seq=order_seq,
            )
            ledger.submit_order(order)

    summary = ledger.finalize_run()
    eval_metrics = _compute_metrics(
        initial_cash_micros=initial_cash,
        summary=summary,
        equity_curve=equity_curve,
        returns=bar_returns,
        fills=ledger.fills,
        closed_trades=ledger.closed_trades,
    )
    return BacktestResult(
        strategy_id=strategy_id,
        role=role,
        start_ts=ordered_ts[0],
        end_ts=ordered_ts[-1],
        bar_timestamps=tuple(ordered_ts),
        equity_curve=tuple(equity_curve),
        returns=tuple(bar_returns),
        summary=summary,
        events_hash=ledger.events_hash(),
        state_hash=ledger.state_hash(),
        fills=ledger.fills,
        closed_trades=ledger.closed_trades,
        metrics=eval_metrics,
    )


def run_walk_forward(
    bars: Sequence[MarketBar],
    strategy: StrategyOrFactory,
    config: WalkForwardConfig,
    *,
    initial_cash_micros: int,
    cost_model: CostModel | None = None,
    execution_config: ExecutionConfig | None = None,
    corporate_actions: Sequence[CorporateAction] = (),
    records: Sequence[PITRecord] = (),
    universe: Sequence[UniverseMember] | None = None,
    role: EvaluationRole = "baseline",
) -> WalkForwardResult:
    """Run strict PIT walk-forward evaluation with train-only ``fit()`` (R4).

    Each OOS fold starts a fresh :class:`PortfolioLedger` seeded with
    ``initial_cash_micros = prior_fold.summary.equity_micros`` (starting from
    ``initial_cash_micros`` on fold 0). End-of-fold open positions remain
    marked to close without forced liquidation, and ``combined_summary`` sums
    per-fold ``realized_pnl_micros`` and ``unrealized_pnl_micros`` (as well as
    gross equivalents, dividends, fees, slippage, and LLM costs) so exact
    zero-tolerance T6 conservation holds across all chained folds.
    """
    if not isinstance(config, WalkForwardConfig):
        raise TypeError("config must be a WalkForwardConfig")
    _require_choice(role, name="role", allowed=_VALID_ROLES)
    initial_cash = _require_int(
        initial_cash_micros, name="initial_cash_micros", minimum=1
    )
    raw_bars = validate_raw_bars(bars)
    if not raw_bars:
        raise ValueError("bars must be non-empty")

    distinct_timestamps = sorted({bar.available_ts for bar in raw_bars})
    folds = generate_folds(distinct_timestamps, config)

    master_gateway = PITGateway(
        raw_bars,
        clock=fixed_clock(distinct_timestamps[-1]),
        records=records,
        universe=universe,
    )

    fold_results: list[FoldResult] = []
    chained_cash = initial_cash
    resolved_strategy_id: str | None = None

    for fold in folds:
        fold_strategy = _resolve_strategy(strategy)
        sid = _require_nonempty_str(fold_strategy.strategy_id, name="strategy_id")
        if resolved_strategy_id is None:
            resolved_strategy_id = sid
        elif sid != resolved_strategy_id:
            raise ValueError(
                f"inconsistent strategy_id across folds: {sid!r} != "
                f"{resolved_strategy_id!r}"
            )

        train_gateway = master_gateway.capped_at(
            fold.train_end_ts,
            min_available_ts=fold.train_start_ts,
            clock=fixed_clock(fold.train_end_ts),
        )
        fold_strategy.fit(train_gateway)

        if chained_cash < 1:
            raise ValueError(
                f"fold {fold.fold_index}: prior fold exhausted equity "
                f"({chained_cash}); cannot chain subsequent walk-forward fold"
            )
        bt = run_backtest(
            raw_bars,
            fold_strategy,
            initial_cash_micros=chained_cash,
            cost_model=cost_model,
            execution_config=execution_config,
            corporate_actions=corporate_actions,
            records=records,
            universe=universe,
            start_ts=fold.test_start_ts,
            end_ts=fold.test_end_ts,
            role=role,
            gateway=master_gateway,
        )
        fold_results.append(FoldResult(fold=fold, backtest=bt))
        chained_cash = bt.summary.equity_micros

    assert resolved_strategy_id is not None
    assert fold_results

    combined_timestamps: list[int] = []
    combined_equity: list[int] = [initial_cash]
    combined_returns: list[Decimal] = []
    combined_fills: list[Fill] = []
    combined_trades: list[ClosedTrade] = []
    combined_unmodelled: list[UnmodelledCorporateAction] = []

    total_event_seq = 0
    total_realized = 0
    total_unrealized = 0
    total_gross_realized = 0
    total_gross_unrealized = 0
    total_fees = 0
    total_slippage = 0
    total_llm_cost = 0
    total_closed_trades = 0
    total_dividends = 0

    for item in fold_results:
        bt = item.backtest
        summ = bt.summary
        combined_timestamps.extend(bt.bar_timestamps)
        combined_equity.extend(bt.equity_curve[1:])
        combined_returns.extend(bt.returns)
        combined_fills.extend(bt.fills)
        combined_trades.extend(bt.closed_trades)
        combined_unmodelled.extend(summ.unmodelled_corporate_actions)
        total_event_seq += summ.event_seq
        total_realized += summ.realized_pnl_micros
        total_unrealized += summ.unrealized_pnl_micros
        total_gross_realized += summ.gross_realized_pnl_micros
        total_gross_unrealized += summ.gross_unrealized_pnl_micros
        total_fees += summ.fees_total_micros
        total_slippage += summ.slippage_total_micros
        total_llm_cost += summ.llm_cost_total_micros
        total_closed_trades += summ.closed_trades
        total_dividends += summ.dividends_total_micros

    final_summary = fold_results[-1].backtest.summary
    combined_events_hash = canonical_hash(
        "walk_forward_events",
        [item.backtest.events_hash for item in fold_results],
    )
    combined_state_hash = canonical_hash(
        "walk_forward_state",
        {
            "config": config.to_canonical(),
            "folds": [item.to_canonical() for item in fold_results],
            "role": role,
            "strategy_id": resolved_strategy_id,
        },
    )
    combined_marks: Mapping[str, int] = MappingProxyType(
        {
            sym: final_summary.last_mark_micros[sym]
            for sym in sorted(final_summary.last_mark_micros)
        }
    )
    combined_summary = EndOfRunSummary(
        asof_ts=final_summary.asof_ts,
        event_seq=total_event_seq,
        initial_cash_micros=initial_cash,
        cash_micros=final_summary.cash_micros,
        positions_value_micros=final_summary.positions_value_micros,
        equity_micros=final_summary.equity_micros,
        realized_pnl_micros=total_realized,
        unrealized_pnl_micros=total_unrealized,
        gross_realized_pnl_micros=total_gross_realized,
        gross_unrealized_pnl_micros=total_gross_unrealized,
        fees_total_micros=total_fees,
        slippage_total_micros=total_slippage,
        llm_cost_total_micros=total_llm_cost,
        closed_trades=total_closed_trades,
        open_positions=final_summary.open_positions,
        last_mark_micros=combined_marks,
        state_hash=combined_state_hash,
        dividends_total_micros=total_dividends,
        unmodelled_corporate_actions=tuple(combined_unmodelled),
    )
    combined_metrics = _compute_metrics(
        initial_cash_micros=initial_cash,
        summary=combined_summary,
        equity_curve=combined_equity,
        returns=combined_returns,
        fills=combined_fills,
        closed_trades=combined_trades,
    )
    return WalkForwardResult(
        strategy_id=resolved_strategy_id,
        role=role,
        config=config,
        folds=tuple(fold_results),
        combined_summary=combined_summary,
        combined_bar_timestamps=tuple(combined_timestamps),
        combined_equity_curve=tuple(combined_equity),
        combined_returns=tuple(combined_returns),
        combined_metrics=combined_metrics,
        events_hash=combined_events_hash,
        state_hash=combined_state_hash,
    )
