"""Deterministic performance metrics.

Names live in ``docs/metrics_dictionary.yaml``. Money inputs are integer
micros. These functions do not consult a calendar: pass daily returns that
are already restricted to exchange trading days. Annualisation uses 252.
Nothing returned here is fed to ``canonical_hash``. Polymarket calibration
metrics use finite Decimal probabilities in ``[0, 1]`` and binary outcomes
in ``{0, 1}``. ``delta_brier_ci95_high`` is the 97.5th percentile of a
seeded event-clustered bootstrap of ``brier - brier_market``.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from statistics import NormalDist
from typing import Final

_TRADING_DAYS: Final = 252
_CONTEXT: Final = Context(prec=50, rounding=ROUND_HALF_EVEN)
_EULER: Final = 0.5772156649015329
_NORM: Final = NormalDist()
_CI_PROBABILITY: Final = Decimal("0.025")
_CI_HIGH_PROBABILITY: Final = Decimal("0.975")
_DEFAULT_PM_BOOTSTRAP_RESAMPLES: Final = 10_000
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
        "brier",
        "brier_market",
        "delta_brier_ci95_high",
        "log_loss",
        "resolved_markets",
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


def deflated_sharpe(
    daily_net_returns: Sequence[object],
    n_trials: int,
    *,
    trial_sr_variance: Decimal,
) -> Decimal:
    """Return the Bailey and López de Prado deflated Sharpe probability.

    The Sharpe ratio inside the formula is the non-annualised daily ratio.
    Skewness and kurtosis use the observed sample moments with divisor T.
    Kurtosis is the raw fourth-moment ratio, not the excess kurtosis.
    ``trial_sr_variance`` is the cross-trial variance of the candidate trials'
    Sharpe estimates. It is not the variance of this return series. With one
    trial the benchmark is 0, so the result is the probabilistic Sharpe ratio.
    """
    series = _decimals(daily_net_returns, name="daily net returns")
    if len(series) < 3:
        raise ValueError("deflated sharpe requires at least three daily returns")
    if type(n_trials) is not int or n_trials < 1:
        raise ValueError("n_trials must be an integer of at least 1")
    variance = _nonnegative_decimal(trial_sr_variance, name="trial_sr_variance")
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
    scale = 1 - skewness * ratio + ((kurtosis - 1) / 4) * ratio**2
    if scale <= 0.0:
        raise ValueError("deflated sharpe test scale must be positive")
    if n_trials == 1:
        benchmark = 0.0
    else:
        benchmark = math.sqrt(float(variance)) * (
            (1 - _EULER) * _NORM.inv_cdf(1 - 1 / n_trials)
            + _EULER * _NORM.inv_cdf(1 - 1 / (n_trials * math.e))
        )
    statistic = (ratio - benchmark) * math.sqrt(count - 1) / math.sqrt(scale)
    return Decimal(str(_NORM.cdf(statistic)))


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


def brier(probabilities: object, outcomes: object) -> Decimal:
    """Return mean ``(p - outcome)^2`` over resolved markets."""
    probs, labels = _pm_pairs(probabilities, outcomes)
    total = sum(
        ((prob - Decimal(label)) ** 2 for prob, label in zip(probs, labels)),
        Decimal(0),
    )
    return total / Decimal(len(probs))


def brier_score(probabilities: object, outcomes: object) -> Decimal:
    """Alias of :func:`brier`."""
    return brier(probabilities, outcomes)


def brier_market(market_probabilities: object, outcomes: object) -> Decimal:
    """Return the Brier score of the market mid at forecast time."""
    return brier(market_probabilities, outcomes)


def delta_brier(
    probabilities: object, market_probabilities: object, outcomes: object
) -> Decimal:
    """Return ``brier - brier_market``. Negative means beating the market."""
    probs, mids, labels = _pm_triples(probabilities, market_probabilities, outcomes)
    return brier(probs, labels) - brier_market(mids, labels)


def brier_skill_score(
    probabilities: object, market_probabilities: object, outcomes: object
) -> Decimal:
    """Return ``1 - brier / brier_market``. Undefined when market Brier is 0."""
    probs, mids, labels = _pm_triples(probabilities, market_probabilities, outcomes)
    baseline = brier_market(mids, labels)
    if baseline == 0:
        raise ValueError("brier_skill_score is undefined when brier_market is 0")
    return Decimal(1) - (brier(probs, labels) / baseline)


def log_loss(probabilities: object, outcomes: object) -> Decimal:
    """Return mean binary log loss. Fail closed when a certain forecast misses."""
    probs, labels = _pm_pairs(probabilities, outcomes)
    total = Decimal(0)
    for prob, label in zip(probs, labels):
        if label == 1:
            if prob == 0:
                raise ValueError("log_loss is undefined for a certain miss")
            total -= _ln(prob)
        else:
            if prob == 1:
                raise ValueError("log_loss is undefined for a certain miss")
            total -= _ln(Decimal(1) - prob)
    return total / Decimal(len(probs))


def resolved_markets(count: object) -> int:
    """Return the count of resolved markets with a valid pre-resolution forecast."""
    if type(count) is not int or count < 0:
        raise ValueError("resolved_markets must be a non-negative integer")
    return count


def delta_brier_ci95_high(
    probabilities: object,
    market_probabilities: object,
    outcomes: object,
    event_ids: object,
    *,
    resamples: int = _DEFAULT_PM_BOOTSTRAP_RESAMPLES,
    seed: int = 0,
) -> Decimal:
    """97.5th percentile of an event-clustered bootstrap of ``delta_brier``.

    Markets that share an ``event_id`` are resampled together. Draws use
    ``random.Random(seed).randrange``. Default resample count is 10_000.
    """
    probs, mids, labels = _pm_triples(probabilities, market_probabilities, outcomes)
    events = _event_ids(event_ids, expected=len(probs))
    if type(resamples) is not int or resamples < 1:
        raise ValueError("resamples must be a positive integer")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    clusters = _event_clusters(events)
    generator = random.Random(seed)
    samples: list[Decimal] = []
    cluster_count = len(clusters)
    for _ in range(resamples):
        indexes: list[int] = []
        for _draw in range(cluster_count):
            indexes.extend(clusters[generator.randrange(cluster_count)])
        samples.append(
            delta_brier(
                tuple(probs[index] for index in indexes),
                tuple(mids[index] for index in indexes),
                tuple(labels[index] for index in indexes),
            )
        )
    return _percentile(samples, _CI_HIGH_PROBABILITY)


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


def _nonnegative_decimal(value: object, *, name: str) -> Decimal:
    number = _ratio(value, name=name)
    if number < 0:
        raise ValueError(f"{name} must not be negative")
    return number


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


def _pm_sequence(values: object, *, name: str) -> tuple[object, ...]:
    if (
        isinstance(values, (str, bytes))
        or not isinstance(values, Sequence)
        or len(values) == 0
    ):
        raise ValueError(f"{name} must be a non-empty sequence")
    return tuple(values)


def _probability(value: object, *, name: str) -> Decimal:
    if type(value) is bool:
        raise ValueError(f"{name} must not be a bool")
    if type(value) is int:
        if value not in (0, 1):
            raise ValueError(f"{name} must be in [0, 1]")
        return Decimal(value)
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal in [0, 1]")
    if value < 0 or value > 1:
        raise ValueError(f"{name} must be in [0, 1]")
    return value


def _outcome(value: object) -> int:
    if type(value) is not int or value not in (0, 1):
        raise ValueError("outcomes must be binary integers in {0, 1}")
    return value


def _pm_pairs(
    probabilities: object, outcomes: object
) -> tuple[tuple[Decimal, ...], tuple[int, ...]]:
    probs = tuple(
        _probability(item, name="probability")
        for item in _pm_sequence(probabilities, name="probabilities")
    )
    labels = tuple(_outcome(item) for item in _pm_sequence(outcomes, name="outcomes"))
    if len(probs) != len(labels):
        raise ValueError("probabilities and outcomes must have the same length")
    return probs, labels


def _pm_triples(
    probabilities: object, market_probabilities: object, outcomes: object
) -> tuple[tuple[Decimal, ...], tuple[Decimal, ...], tuple[int, ...]]:
    probs, labels = _pm_pairs(probabilities, outcomes)
    mids = tuple(
        _probability(item, name="market probability")
        for item in _pm_sequence(market_probabilities, name="market probabilities")
    )
    if len(mids) != len(probs):
        raise ValueError(
            "probabilities, market probabilities and outcomes must have the same length"
        )
    return probs, mids, labels


def _event_ids(values: object, *, expected: int) -> tuple[str, ...]:
    events = _pm_sequence(values, name="event_ids")
    if len(events) != expected:
        raise ValueError("event_ids must have the same length as the scored markets")
    parsed: list[str] = []
    for item in events:
        if type(item) is not str or item == "":
            raise ValueError("event_ids must be non-empty strings")
        parsed.append(item)
    return tuple(parsed)


def _event_clusters(event_ids: Sequence[str]) -> tuple[tuple[int, ...], ...]:
    order: list[str] = []
    grouped: dict[str, list[int]] = {}
    for index, event_id in enumerate(event_ids):
        if event_id not in grouped:
            grouped[event_id] = []
            order.append(event_id)
        grouped[event_id].append(index)
    return tuple(tuple(grouped[event_id]) for event_id in order)


def _ln(value: Decimal) -> Decimal:
    with localcontext(_CONTEXT) as ctx:
        return ctx.ln(value)
