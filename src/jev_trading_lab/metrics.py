"""Deterministic performance metrics.

Names live in ``docs/metrics_dictionary.yaml``. Money inputs are integer
micros. These functions do not consult a calendar: pass daily returns that
are already restricted to exchange trading days. Annualisation uses 252.
Nothing returned here is fed to ``canonical_hash``. ``brier``,
``brier_market``, ``log_loss``, ``resolved_markets`` and
``delta_brier_ci95_high`` are phase 3 and are not implemented here.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from typing import Final

_TRADING_DAYS: Final = 252
_CONTEXT: Final = Context(prec=50, rounding=ROUND_HALF_EVEN)
_EULER: Final = 0.5772156649015329
_CI_PROBABILITY: Final = Decimal("0.025")
_MICROS_PER_USD: Final = 1_000_000

Statistic = Callable[[Sequence[Decimal]], Decimal]

METRIC_NAMES: frozenset[str] = frozenset(
    {
        "net_return",
        "excess_return",
        "excess_return_ci95_low",
        "sharpe",
        "deflated_sharpe",
        "max_drawdown",
        "trades",
        "hit_rate",
        "turnover",
        "fees_total_usd",
        "slippage_total_usd",
        "llm_cost_total_usd",
        "llm_signal_agreement",
        "fill_price_diff",
        "trade_match_rate",
    }
)


def net_return(start_equity: int, end_equity: int) -> Decimal:
    """Return (end - start) / start. Equities are integer micros."""
    start = _equity_point(start_equity, name="start_equity")
    end = _equity_point(end_equity, name="end_equity", allow_zero=True)
    if start == 0:
        raise ValueError("start_equity must be positive")
    return (end - start) / start


def excess_return(strategy_net: Decimal, baseline_net: Decimal) -> Decimal:
    """Return strategy net return minus the baseline net return."""
    return _ratio(strategy_net, name="strategy net return") - _ratio(
        baseline_net, name="baseline net return"
    )


def sharpe(daily_net_returns: Sequence[object]) -> Decimal:
    """Annualised Sharpe with a zero risk-free rate and a sample standard deviation."""
    series = _decimals(daily_net_returns, name="daily net returns")
    if len(series) < 2:
        raise ValueError("sharpe requires at least two daily returns")
    mean = sum(series, start=Decimal(0)) / len(series)
    variance = sum(((item - mean) ** 2 for item in series), start=Decimal(0)) / (
        len(series) - 1
    )
    if variance == 0:
        raise ValueError("sharpe is undefined when daily returns have zero variance")
    return mean / _sqrt(variance) * _sqrt(Decimal(_TRADING_DAYS))


def max_drawdown(equity: Sequence[object]) -> Decimal:
    """Return the largest peak-to-trough loss as a positive fraction of the peak."""
    curve = _equity_curve(equity)
    peak = curve[0]
    worst = Decimal(0)
    for point in curve:
        if point > peak:
            peak = point
        if peak == 0:
            raise ValueError("max_drawdown requires a positive equity peak")
        drawdown = (peak - point) / peak
        if drawdown > worst:
            worst = drawdown
    return worst


def trades(round_trips: int) -> int:
    """Return the count of filled out-of-sample round-trips."""
    if type(round_trips) is not int or round_trips < 0:
        raise ValueError("trades must be a non-negative integer")
    return round_trips


def hit_rate(winning_round_trips: int, filled_round_trips: int) -> Decimal:
    """Return winning round-trips divided by filled round-trips."""
    wins = trades(winning_round_trips)
    total = trades(filled_round_trips)
    if total == 0 or wins > total:
        raise ValueError("hit_rate requires a positive trade count and wins within it")
    return Decimal(wins) / Decimal(total)


def turnover(traded_notionals: Sequence[object], mean_equity: int) -> Decimal:
    """Return sum of absolute traded notionals divided by mean equity.

    Pass one year's notionals and that year's mean equity. Both are integer micros.
    """
    notionals = _integers(traded_notionals, name="traded notionals")
    equity = _equity_point(mean_equity, name="mean_equity")
    if equity == 0:
        raise ValueError("mean_equity must be positive")
    traded = sum(abs(item) for item in notionals)
    return Decimal(traded) / equity


def fees_total_usd(fees: Sequence[object]) -> int:
    """Return the sum of fees in integer micros."""
    return _money_sum(fees, name="fees")


def slippage_total_usd(slippage: Sequence[object]) -> int:
    """Return the sum of slippage in integer micros."""
    return _money_sum(slippage, name="slippage")


def llm_cost_total_usd(costs: Sequence[object]) -> int:
    """Return the sum of LLM costs in integer micros."""
    return _money_sum(costs, name="LLM costs")


def fill_price_diff(paper_fill: int, backtest_fill: int) -> Decimal:
    """Return abs(paper fill - backtest fill) / backtest fill for one trade."""
    paper = _integer(paper_fill, name="paper fill")
    backtest = _integer(backtest_fill, name="backtest fill")
    if backtest <= 0:
        raise ValueError("backtest fill must be positive")
    return abs(paper - backtest) / Decimal(backtest)


def trade_match_rate(matched_trades: int, backtest_trades: int) -> Decimal:
    """Return paper trades that match the backtest, divided by backtest trades."""
    matched = trades(matched_trades)
    total = trades(backtest_trades)
    if total == 0 or matched > total:
        raise ValueError(
            "trade_match_rate requires backtest trades and matches within them"
        )
    return Decimal(matched) / Decimal(total)


def block_bootstrap(
    values: Sequence[object],
    *,
    block_length: int,
    resamples: int,
    seed: int,
    statistic: Statistic,
) -> tuple[Decimal, ...]:
    """Circular block bootstrap. Every stats parameter is required.

    Blocks wrap around the series. Draws use ``random.Random(seed).randrange``.
    ``statistic`` receives each resample and must return a finite ``Decimal``.
    """
    series = _decimals(values, name="bootstrap sample")
    if type(block_length) is not int or not 1 <= block_length <= len(series):
        raise ValueError(
            "block_length must be an integer from 1 through the sample length"
        )
    if type(resamples) is not int or resamples < 1:
        raise ValueError("resamples must be a positive integer")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if not callable(statistic):
        raise ValueError("statistic must be a callable")
    length = len(series)
    generator = random.Random(seed)
    samples: list[Decimal] = []
    for _ in range(resamples):
        indexes: list[int] = []
        while len(indexes) < length:
            start = generator.randrange(length)
            for offset in range(block_length):
                if len(indexes) == length:
                    break
                indexes.append((start + offset) % length)
        result = statistic(tuple(series[index] for index in indexes))
        if type(result) is not Decimal or not result.is_finite():
            raise ValueError("bootstrap statistic must return a finite Decimal")
        samples.append(result)
    return tuple(samples)


def excess_return_ci95_low(
    daily_excess: Sequence[object],
    *,
    block_length: int,
    resamples: int,
    seed: int,
) -> Decimal:
    """Annualised 2.5th percentile of a block bootstrap of daily excess returns.

    The resample statistic is the mean multiplied by 252. Block length, resample
    count and seed are required; this function does not choose them.
    """

    def _annualised_mean(sample: Sequence[Decimal]) -> Decimal:
        return sum(sample, start=Decimal(0)) / len(sample) * _TRADING_DAYS

    samples = block_bootstrap(
        daily_excess,
        block_length=block_length,
        resamples=resamples,
        seed=seed,
        statistic=_annualised_mean,
    )
    return _percentile(samples, _CI_PROBABILITY)


def deflated_sharpe(daily_net_returns: Sequence[object], n_trials: int) -> Decimal:
    """Return the Bailey and López de Prado deflated Sharpe probability.

    The Sharpe ratio inside the formula is the non-annualised daily ratio.
    Skewness and kurtosis use the observed sample moments with divisor T.
    ``n_trials`` is passed in; use ``dsr_trial_count`` for the registry definition.
    """
    series = _decimals(daily_net_returns, name="daily net returns")
    if len(series) < 3:
        raise ValueError("deflated sharpe requires at least three daily returns")
    if type(n_trials) is not int or n_trials < 2:
        raise ValueError("n_trials must be an integer of at least 2")
    data = tuple(float(item) for item in series)
    count = len(data)
    mean = sum(data) / count
    second = sum((item - mean) ** 2 for item in data) / count
    if second == 0.0:
        raise ValueError(
            "deflated sharpe is undefined when daily returns have zero variance"
        )
    third = sum((item - mean) ** 3 for item in data) / count
    fourth = sum((item - mean) ** 4 for item in data) / count
    deviation = math.sqrt(second)
    ratio = mean / deviation
    skewness = third / deviation**3
    kurtosis = fourth / deviation**4
    variance = (1 / (count - 1)) * (
        1 + 0.5 * ratio**2 - skewness * ratio + ((kurtosis - 3) / 4) * ratio**2
    )
    if variance <= 0.0:
        raise ValueError("deflated sharpe variance estimate must be positive")
    benchmark = math.sqrt(variance) * (
        (1 - _EULER) * _norm_ppf(1 - 1 / n_trials)
        + _EULER * _norm_ppf(1 - 1 / (n_trials * math.e))
    )
    scale = 1 - skewness * ratio + ((kurtosis - 3) / 4) * ratio**2
    if scale <= 0.0:
        raise ValueError("deflated sharpe test scale must be positive")
    statistic = (ratio - benchmark) * math.sqrt(count - 1) / math.sqrt(scale)
    return Decimal(str(_norm_cdf(statistic)))


def llm_signal_agreement(reruns: Sequence[Sequence[str]]) -> Decimal:
    """Return the share of decisions whose uncached reruns all share one direction."""
    if (
        isinstance(reruns, (str, bytes))
        or not isinstance(reruns, Sequence)
        or len(reruns) == 0
    ):
        raise ValueError("reruns must be a non-empty sequence of direction sequences")
    agreements = 0
    for decision in reruns:
        if (
            isinstance(decision, (str, bytes))
            or not isinstance(decision, Sequence)
            or len(decision) == 0
        ):
            raise ValueError("each decision needs at least one rerun direction")
        if any(type(direction) is not str or direction == "" for direction in decision):
            raise ValueError("rerun directions must be non-empty strings")
        if all(direction == decision[0] for direction in decision):
            agreements += 1
    return Decimal(agreements) / Decimal(len(reruns))


def money_usd(micros: int) -> float:
    """Convert integer micros to float USD at the export boundary."""
    if type(micros) is not int:
        raise ValueError("money must be integer micros")
    return micros / _MICROS_PER_USD


def _equity_point(value: object, *, name: str, allow_zero: bool = False) -> Decimal:
    number = _integer(value, name=name)
    if number < 0 or (number == 0 and not allow_zero):
        raise ValueError(f"{name} must be a positive integer equity amount")
    return Decimal(number)


def _equity_curve(values: Sequence[object]) -> tuple[Decimal, ...]:
    curve = tuple(Decimal(item) for item in _integers(values, name="equity"))
    if any(point < 0 for point in curve):
        raise ValueError("equity must not be negative")
    return curve


def _integers(values: Sequence[object], *, name: str) -> tuple[int, ...]:
    if (
        isinstance(values, (str, bytes))
        or not isinstance(values, Sequence)
        or len(values) == 0
    ):
        raise ValueError(f"{name} must be a non-empty sequence")
    return tuple(_integer(item, name=name) for item in values)


def _integer(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    return value


def _decimals(values: Sequence[object], *, name: str) -> tuple[Decimal, ...]:
    if (
        isinstance(values, (str, bytes))
        or not isinstance(values, Sequence)
        or len(values) == 0
    ):
        raise ValueError(f"{name} must be a non-empty sequence")
    parsed: list[Decimal] = []
    for item in values:
        if type(item) is int:
            parsed.append(Decimal(item))
            continue
        if type(item) is not Decimal:
            raise ValueError(f"{name} must contain integers or Decimals, not floats")
        if not item.is_finite():
            raise ValueError(f"{name} contains a non-finite value")
        parsed.append(item)
    return tuple(parsed)


def _ratio(value: object, *, name: str) -> Decimal:
    if type(value) is int:
        return Decimal(value)
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    return value


def _money_sum(values: Sequence[object], *, name: str) -> int:
    return sum(_integers(values, name=name))


def _sqrt(value: Decimal) -> Decimal:
    with localcontext(_CONTEXT) as ctx:
        return ctx.sqrt(value)


def _percentile(samples: Sequence[Decimal], probability: Decimal) -> Decimal:
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _norm_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _norm_ppf(probability: float) -> float:
    if not 0.0 < probability < 1.0:
        raise ValueError(
            "normal quantile probability must lie strictly between 0 and 1"
        )
    lower, upper = -10.0, 10.0
    for _ in range(200):
        mid = (lower + upper) / 2.0
        if _norm_cdf(mid) < probability:
            lower = mid
        else:
            upper = mid
    return (lower + upper) / 2.0
