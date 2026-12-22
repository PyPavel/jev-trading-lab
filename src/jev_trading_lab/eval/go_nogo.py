"""Deterministic G1-G6 Go/No-Go gate evaluator and T14 invalid-run exclusion (P3-6).

Evaluates a strategy candidate against frozen ``METRICS.md`` v1 thresholds
(``thresholds_version="v1"``). Weakening any threshold below its frozen v1 floor
is rejected with ``ValueError``; only tightening is permitted.

All failure modes fail closed to ``NO_GO``:
- T14 invalid-run exclusion: missing required provenance
  (``thresholds_version``, ``git_commit``, ``data_snapshot_hash``, or
  ``model_cutoff_date`` for LLM runs) or failing
  :func:`~jev_trading_lab.eval.mlflow_params.validate_logged_params` marks the
  run ``invalid`` and forces ``NO_GO``.
- G1: candidate beats all 3 OOS baselines (Buy & Hold SPY, Simple Momentum
  12-1, Seeded Random) net of transaction costs and ``budget="live"`` LLM cost
  with ``excess_return_ci95_low > 0`` via Politis-Romano stationary or circular
  block bootstrap (Politis-White block length floor ``>= 5``, ``>= 10_000``
  resamples, deterministic seed).
- G2: Bailey & Lopez de Prado Deflated Sharpe Ratio ``>= 0.95`` across ``N`` =
  distinct ``trial_key`` with ``role="candidate"`` and
  ``kind in ("backtest", "llm_eval")`` for the given ``experiment_id``
  (including failed/discarded trials, excluding ``role="baseline"`` and
  ``kind="pm_forecast"`` per Q2; fail-closed if ``N < 1``).
- G3 (non-LLM) & G5 (LLM, C1): reuses :mod:`jev_trading_lab.eval.cutoff`.
- G4: ``max_drawdown <= 0.20`` (frozen v1 ceiling) AND
  ``max_drawdown <= bh_max_drawdown``, plus risk invariants and T6 conservation.
- G6 (LLM, C7/C6): requires :class:`~jev_trading_lab.eval.stability.StabilityReport`
  with ``>= 5`` uncached reruns, ``>= 50`` unique decisions,
  ``llm_signal_agreement >= 0.80``, and computes/records
  ``llm_invalid_json_rate`` from ``trader_llm_calls_total{model,outcome}``.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.eval.cutoff import (
    CutoffDateInput,
    CutoffGuardConfig,
    CutoffGuardResult,
    TimestampLike,
    evaluate_cutoff_guard,
    format_cutoff_date_utc,
    validate_model_cutoff_date,
)
from jev_trading_lab.eval.mlflow_params import (
    OPTIONAL_EVAL_PARAM_KEYS,
    PROVENANCE_KEYS,
    MlflowParams,
    validate_logged_params,
)
from jev_trading_lab.eval.runner import EvalRunResult
from jev_trading_lab.eval.stability import (
    DEFAULT_AGREEMENT_THRESHOLD,
    DEFAULT_MIN_DECISIONS,
    DEFAULT_STABILITY_RERUNS,
    StabilityReport,
)
from jev_trading_lab.exporter import LLM_OUTCOMES, MetricsExporter
from jev_trading_lab.ledger import ClosedTrade, EndOfRunSummary
from jev_trading_lab.trial_registry import (
    DSR_KINDS,
    dsr_trial_count,
    verify_trial_chain,
)

THRESHOLDS_VERSION: Final[str] = "v1"

DEFAULT_G1_MIN_EXCESS_CI95_LOW: Final[Decimal] = Decimal("0")
DEFAULT_BOOTSTRAP_RESAMPLES: Final[int] = 10_000
DEFAULT_MIN_BLOCK_LENGTH: Final[int] = 5
DEFAULT_BOOTSTRAP_SEED: Final[int] = 0
DEFAULT_G2_MIN_DSR: Final[Decimal] = Decimal("0.95")
DEFAULT_G4_MAX_DRAWDOWN: Final[Decimal] = Decimal("0.20")
DEFAULT_G6_MIN_RERUNS: Final[int] = DEFAULT_STABILITY_RERUNS
DEFAULT_G6_MIN_DECISIONS: Final[int] = DEFAULT_MIN_DECISIONS
DEFAULT_G6_MIN_AGREEMENT: Final[Decimal] = Decimal(str(DEFAULT_AGREEMENT_THRESHOLD))

REQUIRED_BASELINES: Final[tuple[str, ...]] = (
    "buy_and_hold",
    "simple_momentum",
    "seeded_random",
)
BASELINE_LABELS: Final[Mapping[str, str]] = {
    "buy_and_hold": "Buy & Hold SPY",
    "simple_momentum": "Simple Momentum 12-1",
    "seeded_random": "Seeded Random",
}

_TRADING_DAYS: Final[int] = 252
_CI_PROBABILITY: Final[Decimal] = Decimal("0.025")
_VALID_BOOTSTRAP_METHODS: Final[frozenset[str]] = frozenset({"stationary", "circular"})
_ALL_VALID_LLM_OUTCOMES: Final[frozenset[str]] = LLM_OUTCOMES | {"budget_exceeded"}

BootstrapMethod = Literal["stationary", "circular"]
GoNoGoVerdict = Literal["GO", "NO_GO"]
RunStatus = Literal["valid", "invalid"]


def _require_int(
    value: object,
    *,
    name: str,
    minimum: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} cannot weaken frozen v1 floor ({minimum})")
    return value


def _require_bool(value: object, *, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str or value.strip() == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _to_finite_decimal(value: object, *, name: str) -> Decimal:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite Decimal, int, or float, not bool")
    if type(value) is Decimal:
        dec = value
    elif type(value) is int:
        dec = Decimal(value)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        dec = Decimal(str(value))
    else:
        raise TypeError(f"{name} must be a finite Decimal, int, or float")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite")
    return dec


def _decimal_series(values: Sequence[object], *, name: str) -> tuple[Decimal, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError(f"{name} must be a sequence of finite numeric returns")
    parsed: list[Decimal] = []
    for item in values:
        if isinstance(item, bool):
            raise TypeError(f"{name} must not contain bool values")
        if type(item) is Decimal:
            dec = item
        elif type(item) is int:
            dec = Decimal(item)
        else:
            raise TypeError(f"{name} must contain Decimal or int values, not floats")
        if not dec.is_finite():
            raise ValueError(f"{name} contains a non-finite value")
        parsed.append(dec)
    return tuple(parsed)


def _format_decimal_str(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == 0:
        return "0"
    return format(normalized, "f")


def _to_json_value(value: object) -> object:
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite float cannot be serialized")
        return value
    if type(value) is Decimal:
        if not value.is_finite():
            raise ValueError("non-finite Decimal cannot be serialized")
        return float(value)
    if isinstance(value, Mapping):
        return {str(k): _to_json_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_to_json_value(item) for item in value]
    raise TypeError(f"unsupported JSON value type: {type(value).__name__}")


def _to_canonical_value(value: object) -> CanonicalValue:
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return value
    if type(value) is Decimal:
        if not value.is_finite():
            raise ValueError("non-finite Decimal cannot be canonicalized")
        return _format_decimal_str(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite float cannot be canonicalized")
        return _format_decimal_str(Decimal(str(value)))
    if isinstance(value, Mapping):
        return {str(k): _to_canonical_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_to_canonical_value(item) for item in value]
    raise TypeError(f"unsupported canonical value type: {type(value).__name__}")


def _percentile(samples: Sequence[Decimal], probability: Decimal) -> Decimal:
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _compound_return(daily_returns: Sequence[Decimal]) -> Decimal:
    equity = Decimal(1)
    for ret in daily_returns:
        equity *= Decimal(1) + ret
    return equity - Decimal(1)


def _trapezoidal_kernel(ratio: float) -> float:
    abs_r = abs(ratio)
    if abs_r <= 0.5:
        return 1.0
    if abs_r <= 1.0:
        return 2.0 * (1.0 - abs_r)
    return 0.0


def politis_white_block_length(
    values: Sequence[object],
    *,
    min_block_length: int = DEFAULT_MIN_BLOCK_LENGTH,
    method: BootstrapMethod = "stationary",
) -> int:
    """Estimate optimal block length via Politis-White (2004) / PPW (2009).

    Enforces the frozen v1 floor ``min_block_length >= 5`` and bounds the
    returned block length to ``[min_block_length, len(values)]``.
    """
    floor = _require_int(
        min_block_length,
        name="min_block_length",
        minimum=DEFAULT_MIN_BLOCK_LENGTH,
    )
    if type(method) is not str or method not in _VALID_BOOTSTRAP_METHODS:
        raise ValueError("method must be 'stationary' or 'circular'")
    series = _decimal_series(values, name="daily excess returns")
    n = len(series)
    if n < floor:
        raise ValueError(f"series length ({n}) must be >= min_block_length ({floor})")

    data = [float(item) for item in series]
    mean = sum(data) / n
    centered = [item - mean for item in data]
    gamma0 = sum(x * x for x in centered) / n
    if gamma0 <= 0.0 or not math.isfinite(gamma0):
        return floor

    log10_n = max(1.0, math.log10(n))
    k_n = max(5, int(math.ceil(math.sqrt(log10_n))))
    m_max = min(n - 1, int(math.ceil(math.sqrt(n))) + k_n)

    autocov: list[float] = [gamma0]
    for lag in range(1, m_max + 1):
        cov = sum(centered[i] * centered[i + lag] for i in range(n - lag)) / n
        autocov.append(cov)

    threshold = 2.0 * math.sqrt(log10_n / n)
    m_hat: int | None = None
    search_limit = max(1, m_max - k_n + 1)
    for lag in range(1, search_limit + 1):
        window_end = min(m_max, lag + k_n - 1)
        if all(
            abs(autocov[k] / gamma0) < threshold for k in range(lag, window_end + 1)
        ):
            m_hat = lag
            break
    if m_hat is None:
        m_hat = max(1, m_max - k_n)

    bandwidth = min(2 * m_hat, n - 1)
    while len(autocov) <= bandwidth:
        lag = len(autocov)
        cov = sum(centered[i] * centered[i + lag] for i in range(n - lag)) / n
        autocov.append(cov)

    g_hat = 0.0
    g0_hat = autocov[0]
    for lag in range(1, bandwidth + 1):
        weight = _trapezoidal_kernel(lag / bandwidth)
        if weight == 0.0:
            continue
        g_hat += 2.0 * weight * lag * autocov[lag]
        g0_hat += 2.0 * weight * autocov[lag]

    if g0_hat <= 0.0 or not math.isfinite(g0_hat) or not math.isfinite(g_hat):
        return floor

    d_hat = (2.0 if method == "stationary" else (4.0 / 3.0)) * (g0_hat**2)
    if d_hat <= 0.0:
        return floor

    b_opt = ((2.0 * (g_hat**2)) / d_hat) ** (1.0 / 3.0) * (n ** (1.0 / 3.0))
    if not math.isfinite(b_opt):
        return floor

    estimated = int(math.ceil(b_opt))
    return max(floor, min(estimated, n))


def stationary_excess_return_ci95_low(
    daily_excess: Sequence[object],
    *,
    block_length: int,
    resamples: int,
    seed: int,
) -> Decimal:
    """Politis-Romano stationary block bootstrap annualised 2.5th percentile."""
    series = _decimal_series(daily_excess, name="daily excess returns")
    length = len(series)
    if length == 0:
        raise ValueError("daily excess returns must be non-empty")
    if type(block_length) is not int or not 1 <= block_length <= length:
        raise ValueError(
            "block_length must be an integer from 1 through the sample length"
        )
    if type(resamples) is not int or resamples < 1:
        raise ValueError("resamples must be a positive integer")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")

    restart_prob = 1.0 / block_length
    scale = Decimal(_TRADING_DAYS) / Decimal(length)
    generator = random.Random(seed)
    randrange = generator.randrange
    rand_float = generator.random

    samples: list[Decimal] = []
    for _ in range(resamples):
        idx = randrange(length)
        total = series[idx]
        for _ in range(1, length):
            if rand_float() < restart_prob:
                idx = randrange(length)
            else:
                idx = idx + 1
                if idx == length:
                    idx = 0
            total += series[idx]
        samples.append(total * scale)

    return _percentile(samples, _CI_PROBABILITY)


def compute_excess_return_ci95_low(
    daily_excess: Sequence[object],
    *,
    block_length: int,
    resamples: int,
    seed: int,
    method: BootstrapMethod = "stationary",
) -> Decimal:
    """Compute annualised 2.5th percentile CI low via block bootstrap."""
    if type(method) is not str or method not in _VALID_BOOTSTRAP_METHODS:
        raise ValueError("method must be 'stationary' or 'circular'")
    if method == "circular":
        return lab_metrics.excess_return_ci95_low(
            daily_excess,
            block_length=block_length,
            resamples=resamples,
            seed=seed,
        )
    return stationary_excess_return_ci95_low(
        daily_excess,
        block_length=block_length,
        resamples=resamples,
        seed=seed,
    )


def verify_summary_t6_conservation(summary: EndOfRunSummary) -> bool:
    """Verify exact zero-tolerance T6 net and gross conservation on a summary."""
    if not isinstance(summary, EndOfRunSummary):
        raise TypeError("summary must be an EndOfRunSummary")
    if summary.cash_micros + summary.positions_value_micros != summary.equity_micros:
        return False
    lhs = (
        summary.cash_micros
        + summary.positions_value_micros
        - summary.initial_cash_micros
    )
    rhs_net = (
        summary.realized_pnl_micros
        + summary.unrealized_pnl_micros
        + summary.dividends_total_micros
        - summary.llm_cost_total_micros
    )
    rhs_gross = (
        summary.gross_realized_pnl_micros
        + summary.gross_unrealized_pnl_micros
        + summary.dividends_total_micros
        - summary.fees_total_micros
        - summary.llm_cost_total_micros
    )
    return lhs == rhs_net and lhs == rhs_gross


def extract_llm_call_counts_from_exporter(
    exporter: MetricsExporter,
    *,
    model: str | None = None,
) -> dict[str, int]:
    """Read ``trader_llm_calls_total{model,outcome}`` integer counts from exporter."""
    if not isinstance(exporter, MetricsExporter):
        raise TypeError("exporter must be a MetricsExporter")
    if model is not None:
        _require_nonempty_str(model, name="model")

    counts: dict[str, int] = {outcome: 0 for outcome in sorted(LLM_OUTCOMES)}
    for family in exporter.registry.collect():
        if family.name != "trader_llm_calls":
            continue
        for sample in family.samples:
            if sample.name != "trader_llm_calls_total":
                continue
            sample_model = sample.labels.get("model")
            sample_outcome = sample.labels.get("outcome")
            if model is not None and sample_model != model:
                continue
            if sample_outcome not in LLM_OUTCOMES:
                raise ValueError(
                    f"unexpected llm call outcome label: {sample_outcome!r}"
                )
            raw_val = sample.value
            if (
                not math.isfinite(raw_val)
                or raw_val < 0
                or not float(raw_val).is_integer()
            ):
                raise ValueError(
                    "trader_llm_calls_total must be a non-negative integer"
                )
            counts[sample_outcome] += int(raw_val)
    return counts


def compute_llm_invalid_json_rate(
    call_counts: Mapping[str, int] | Mapping[tuple[str, str], int],
    *,
    model: str | None = None,
) -> tuple[Decimal | None, int, int, dict[str, int]]:
    """Compute ``llm_invalid_json_rate`` from ``trader_llm_calls_total`` counts.

    Accepts either ``{outcome: count}`` or ``{(model, outcome): count}``.
    The numerator is ``invalid_json + out_of_mandate`` per frozen METRICS.md v1.
    Returns ``(rate_or_none, numerator_count, total_calls, outcome_counts)``.
    """
    if not isinstance(call_counts, Mapping):
        raise TypeError("call_counts must be a mapping")
    if model is not None:
        _require_nonempty_str(model, name="model")

    normalized: dict[str, int] = {}
    for key, raw_count in call_counts.items():
        count = _require_int(raw_count, name="llm call count", minimum=0)
        if isinstance(key, tuple):
            if len(key) != 2 or type(key[0]) is not str or type(key[1]) is not str:
                raise ValueError("tuple key must be (model, outcome) strings")
            key_model, outcome = key
            if model is not None and key_model != model:
                continue
        elif type(key) is str:
            outcome = key
        else:
            raise TypeError("call_counts keys must be outcome str or (model, outcome)")

        if outcome not in _ALL_VALID_LLM_OUTCOMES:
            raise ValueError(f"unknown llm outcome: {outcome!r}")
        normalized[outcome] = normalized.get(outcome, 0) + count

    total = sum(normalized.values())
    invalid_json = normalized.get("invalid_json", 0) + normalized.get(
        "out_of_mandate", 0
    )
    rate = None if total == 0 else Decimal(invalid_json) / Decimal(total)
    return rate, invalid_json, total, normalized


def count_experiment_dsr_trials(
    rows: Sequence[Mapping[str, object]],
    *,
    experiment_id: str,
    verify_chain: bool = False,
) -> tuple[int, frozenset[str]]:
    """Count distinct Q2 DSR candidate trials for ``experiment_id``.

    Counts distinct ``trial_key`` with ``role == "candidate"`` and
    ``kind in ("backtest", "llm_eval")`` for ``experiment_id``, including failed
    or discarded trials and excluding ``role == "baseline"`` and
    ``kind == "pm_forecast"``.
    """
    exp_id = _require_nonempty_str(experiment_id, name="experiment_id")
    _require_bool(verify_chain, name="verify_chain")
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise ValueError("trial_registry rows must be a sequence")

    if verify_chain:
        verify_trial_chain(rows)

    filtered: list[dict[str, str]] = []
    candidate_keys: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("trial_registry row must be a mapping")
        row_exp = row.get("experiment_id")
        role = row.get("role")
        kind = row.get("kind")
        trial_key = row.get("trial_key")
        if (
            type(row_exp) is not str
            or row_exp.strip() == ""
            or type(role) is not str
            or role.strip() == ""
            or type(kind) is not str
            or kind.strip() == ""
            or type(trial_key) is not str
            or trial_key.strip() == ""
        ):
            raise ValueError(
                "trial_registry row must have non-empty string experiment_id, "
                "role, kind, and trial_key"
            )
        if row_exp != exp_id:
            continue
        filtered.append({"role": role, "kind": kind, "trial_key": trial_key})
        if role == "candidate" and kind in DSR_KINDS:
            candidate_keys.add(trial_key)

    n_trials = dsr_trial_count(filtered)
    return n_trials, frozenset(candidate_keys)


@dataclass(frozen=True, slots=True)
class GoNoGoConfig:
    """Frozen ``METRICS.md`` v1 thresholds; weakening below v1 floors raises."""

    thresholds_version: str = THRESHOLDS_VERSION
    min_excess_return_ci95_low: Decimal = DEFAULT_G1_MIN_EXCESS_CI95_LOW
    bootstrap_resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES
    min_block_length: int = DEFAULT_MIN_BLOCK_LENGTH
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED
    bootstrap_method: BootstrapMethod = "stationary"
    min_dsr: Decimal = DEFAULT_G2_MIN_DSR
    cutoff_config: CutoffGuardConfig = CutoffGuardConfig()
    max_drawdown: Decimal = DEFAULT_G4_MAX_DRAWDOWN
    g6_min_reruns: int = DEFAULT_G6_MIN_RERUNS
    g6_min_decisions: int = DEFAULT_G6_MIN_DECISIONS
    g6_min_agreement: Decimal = DEFAULT_G6_MIN_AGREEMENT

    def __post_init__(self) -> None:
        if (
            type(self.thresholds_version) is not str
            or self.thresholds_version != THRESHOLDS_VERSION
        ):
            raise ValueError(
                f"thresholds_version must be frozen {THRESHOLDS_VERSION!r}"
            )
        ci_floor = _to_finite_decimal(
            self.min_excess_return_ci95_low, name="min_excess_return_ci95_low"
        )
        if ci_floor < DEFAULT_G1_MIN_EXCESS_CI95_LOW:
            raise ValueError(
                "min_excess_return_ci95_low cannot weaken frozen v1 floor "
                f"({DEFAULT_G1_MIN_EXCESS_CI95_LOW})"
            )
        _require_int(
            self.bootstrap_resamples,
            name="bootstrap_resamples",
            minimum=DEFAULT_BOOTSTRAP_RESAMPLES,
        )
        _require_int(
            self.min_block_length,
            name="min_block_length",
            minimum=DEFAULT_MIN_BLOCK_LENGTH,
        )
        _require_int(self.bootstrap_seed, name="bootstrap_seed")
        if (
            type(self.bootstrap_method) is not str
            or self.bootstrap_method not in _VALID_BOOTSTRAP_METHODS
        ):
            raise ValueError("bootstrap_method must be 'stationary' or 'circular'")

        dsr_floor = _to_finite_decimal(self.min_dsr, name="min_dsr")
        if dsr_floor < DEFAULT_G2_MIN_DSR or dsr_floor > Decimal("1"):
            raise ValueError(
                "min_dsr cannot weaken frozen v1 floor "
                f"({DEFAULT_G2_MIN_DSR}) and must be <= 1"
            )

        if not isinstance(self.cutoff_config, CutoffGuardConfig):
            raise TypeError("cutoff_config must be a CutoffGuardConfig")

        dd_ceiling = _to_finite_decimal(self.max_drawdown, name="max_drawdown")
        if dd_ceiling < Decimal("0") or dd_ceiling > DEFAULT_G4_MAX_DRAWDOWN:
            raise ValueError(
                "max_drawdown cannot weaken frozen v1 ceiling "
                f"({DEFAULT_G4_MAX_DRAWDOWN}) and must be >= 0"
            )

        _require_int(
            self.g6_min_reruns,
            name="g6_min_reruns",
            minimum=DEFAULT_G6_MIN_RERUNS,
        )
        _require_int(
            self.g6_min_decisions,
            name="g6_min_decisions",
            minimum=DEFAULT_G6_MIN_DECISIONS,
        )
        agreement_floor = _to_finite_decimal(
            self.g6_min_agreement, name="g6_min_agreement"
        )
        if agreement_floor < DEFAULT_G6_MIN_AGREEMENT or agreement_floor > Decimal("1"):
            raise ValueError(
                "g6_min_agreement cannot weaken frozen v1 floor "
                f"({DEFAULT_G6_MIN_AGREEMENT}) and must be <= 1"
            )

        object.__setattr__(self, "min_excess_return_ci95_low", ci_floor)
        object.__setattr__(self, "min_dsr", dsr_floor)
        object.__setattr__(self, "max_drawdown", dd_ceiling)
        object.__setattr__(self, "g6_min_agreement", agreement_floor)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "bootstrap_method": self.bootstrap_method,
            "bootstrap_resamples": self.bootstrap_resamples,
            "bootstrap_seed": self.bootstrap_seed,
            "cutoff_config": self.cutoff_config.to_canonical(),
            "g6_min_agreement": _format_decimal_str(self.g6_min_agreement),
            "g6_min_decisions": self.g6_min_decisions,
            "g6_min_reruns": self.g6_min_reruns,
            "max_drawdown": _format_decimal_str(self.max_drawdown),
            "min_block_length": self.min_block_length,
            "min_dsr": _format_decimal_str(self.min_dsr),
            "min_excess_return_ci95_low": _format_decimal_str(
                self.min_excess_return_ci95_low
            ),
            "thresholds_version": self.thresholds_version,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("go_nogo_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class BaselinePerformance:
    """OOS baseline return series and drawdown used by G1 and G4."""

    name: str
    daily_returns: tuple[Decimal, ...]
    net_return: Decimal | None = None
    max_drawdown: Decimal | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.name, name="baseline name")
        parsed_returns = _decimal_series(
            self.daily_returns, name=f"{self.name}.daily_returns"
        )
        net_ret = (
            _compound_return(parsed_returns)
            if self.net_return is None
            else _to_finite_decimal(self.net_return, name=f"{self.name}.net_return")
        )
        max_dd = (
            None
            if self.max_drawdown is None
            else _to_finite_decimal(self.max_drawdown, name=f"{self.name}.max_drawdown")
        )
        if max_dd is not None and (max_dd < Decimal("0") or max_dd > Decimal("1")):
            raise ValueError(f"{self.name}.max_drawdown must be in [0, 1]")
        object.__setattr__(self, "daily_returns", parsed_returns)
        object.__setattr__(self, "net_return", net_ret)
        object.__setattr__(self, "max_drawdown", max_dd)


@dataclass(frozen=True, slots=True)
class GoNoGoInput:
    """All deterministic evidence required to evaluate T14 and gates G1-G6."""

    experiment_id: str
    strategy_id: str
    is_llm: bool
    mlflow_params: Mapping[str, object] | MlflowParams | None
    candidate_daily_returns: Sequence[Decimal | int]
    baselines: Mapping[str, BaselinePerformance]
    trial_registry_rows: Sequence[Mapping[str, object]] | None
    candidate_net_return: Decimal | None = None
    candidate_max_drawdown: Decimal | None = None
    candidate_equity_curve: Sequence[int] | None = None
    candidate_summary: EndOfRunSummary | None = None
    candidate_trial_key: str | None = None
    trial_sr_variance: Decimal | None = None
    candidate_trial_sharpes: Sequence[Decimal | int] | None = None
    verify_trial_chain: bool = False
    live_llm_cost_included: bool = True
    cutoff_result: CutoffGuardResult | None = None
    window_start: TimestampLike | None = None
    window_end: TimestampLike | None = None
    closed_trades: Sequence[ClosedTrade] = ()
    model_cutoff_date: CutoffDateInput | None = None
    pre_cutoff_stress_passed: bool = True
    pre_cutoff_edge_positive: bool | None = None
    post_cutoff_edge_positive: bool | None = None
    risk_invariants_passed: bool = True
    conservation_verified: bool = True
    stability_report: StabilityReport | None = None
    llm_call_counts: Mapping[str, int] | Mapping[tuple[str, str], int] | None = None
    metrics_exporter: MetricsExporter | None = None
    llm_model: str | None = None


@dataclass(frozen=True, slots=True)
class GateCheckResult:
    """Per-gate deterministic verdict record."""

    gate: str
    passed: bool
    observed: Mapping[str, object]
    threshold: Mapping[str, object]
    reason: str
    thresholds_version: str = THRESHOLDS_VERSION
    applicable: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "applicable": self.applicable,
            "gate": self.gate,
            "observed": _to_json_value(self.observed),
            "passed": self.passed,
            "reason": self.reason,
            "threshold": _to_json_value(self.threshold),
            "thresholds_version": self.thresholds_version,
        }

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "applicable": self.applicable,
            "gate": self.gate,
            "observed": _to_canonical_value(self.observed),
            "passed": self.passed,
            "reason": self.reason,
            "threshold": _to_canonical_value(self.threshold),
            "thresholds_version": self.thresholds_version,
        }


@dataclass(frozen=True, slots=True)
class ProvenanceCheckResult:
    """T14 provenance and MLflow parameter whitelist verification outcome."""

    valid: bool
    run_status: RunStatus
    reason: str
    reason_codes: tuple[str, ...]
    validated_params: Mapping[str, str] | None

    def to_dict(self) -> dict[str, object]:
        return {
            "reason": self.reason,
            "reason_codes": list(self.reason_codes),
            "run_status": self.run_status,
            "valid": self.valid,
            "validated_params": (
                None
                if self.validated_params is None
                else dict(sorted(self.validated_params.items()))
            ),
        }

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "reason": self.reason,
            "reason_codes": list(self.reason_codes),
            "run_status": self.run_status,
            "valid": self.valid,
        }


@dataclass(frozen=True, slots=True)
class GoNoGoResult:
    """Overall deterministic Go/No-Go evaluation output."""

    verdict: GoNoGoVerdict
    passed: bool
    valid: bool
    run_status: RunStatus
    thresholds_version: str
    experiment_id: str
    strategy_id: str
    is_llm: bool
    provenance: ProvenanceCheckResult
    gates: tuple[GateCheckResult, ...]
    failing_gates: tuple[str, ...]
    failing_reasons: tuple[str, ...]
    prometheus_checked: bool
    prometheus_passed: bool | None
    prometheus_reason: str | None
    llm_invalid_json_rate: Decimal | None
    config: GoNoGoConfig

    @property
    def gate_map(self) -> dict[str, GateCheckResult]:
        return {item.gate: item for item in self.gates}

    def to_report_dict(
        self,
        *,
        generated_at: str | None = None,
        prometheus_alerts: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Serialize to a deterministic JSON-ready report dictionary."""
        payload: dict[str, object] = {
            "experiment_id": self.experiment_id,
            "failing_gates": list(self.failing_gates),
            "failing_reasons": list(self.failing_reasons),
            "gates": [gate.to_dict() for gate in self.gates],
            "is_llm": self.is_llm,
            "llm_invalid_json_rate": (
                None
                if self.llm_invalid_json_rate is None
                else float(self.llm_invalid_json_rate)
            ),
            "passed": self.passed,
            "prometheus": {
                "checked": self.prometheus_checked,
                "passed": self.prometheus_passed,
                "reason": self.prometheus_reason,
            },
            "provenance": self.provenance.to_dict(),
            "run_status": self.run_status,
            "strategy_id": self.strategy_id,
            "thresholds_version": self.thresholds_version,
            "valid": self.valid,
            "verdict": self.verdict,
        }
        if generated_at is not None:
            payload["generated_at"] = generated_at
        if prometheus_alerts is not None:
            payload["alerts"] = _to_json_value(prometheus_alerts)
        return payload

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "config": self.config.to_canonical(),
            "experiment_id": self.experiment_id,
            "failing_gates": list(self.failing_gates),
            "failing_reasons": list(self.failing_reasons),
            "gates": [gate.to_canonical() for gate in self.gates],
            "is_llm": self.is_llm,
            "llm_invalid_json_rate": (
                None
                if self.llm_invalid_json_rate is None
                else _format_decimal_str(self.llm_invalid_json_rate)
            ),
            "passed": self.passed,
            "prometheus_checked": self.prometheus_checked,
            "prometheus_passed": self.prometheus_passed,
            "prometheus_reason": self.prometheus_reason,
            "provenance": self.provenance.to_canonical(),
            "run_status": self.run_status,
            "strategy_id": self.strategy_id,
            "thresholds_version": self.thresholds_version,
            "valid": self.valid,
            "verdict": self.verdict,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("go_nogo_result", self.to_canonical())


def _mapping_value_indicates_llm(value: object) -> bool:
    if value is None:
        return False
    if type(value) is str:
        return value.strip() != ""
    return True


def _mapping_indicates_llm_run(params: Mapping[str, object]) -> bool:
    return any(
        key in params and _mapping_value_indicates_llm(params[key])
        for key in OPTIONAL_EVAL_PARAM_KEYS
    )


def _evaluate_t14(
    mlflow_params: Mapping[str, object] | MlflowParams | None,
    *,
    is_llm: bool,
) -> ProvenanceCheckResult:
    if mlflow_params is None:
        return ProvenanceCheckResult(
            valid=False,
            run_status="invalid",
            reason="missing_mlflow_params",
            reason_codes=("missing_mlflow_params",),
            validated_params=None,
        )

    reason_codes: list[str] = []
    raw_mapping: Mapping[str, object]
    if isinstance(mlflow_params, MlflowParams):
        if mlflow_params.is_llm != is_llm:
            reason_codes.append("is_llm_mismatch")
        if is_llm and mlflow_params.model_cutoff_date is None:
            reason_codes.append("missing_model_cutoff_date")
        raw_mapping = mlflow_params.to_mlflow_params()
    elif isinstance(mlflow_params, Mapping):
        raw_mapping = mlflow_params
        if not is_llm and _mapping_indicates_llm_run(raw_mapping):
            reason_codes.append("is_llm_mismatch")
    else:
        return ProvenanceCheckResult(
            valid=False,
            run_status="invalid",
            reason="invalid_mlflow_params_type",
            reason_codes=("invalid_mlflow_params_type",),
            validated_params=None,
        )

    required_provenance = (
        PROVENANCE_KEYS | {"model_cutoff_date"} if is_llm else PROVENANCE_KEYS
    )
    for key in sorted(required_provenance):
        value = raw_mapping.get(key)
        if type(value) is not str or value.strip() == "":
            reason_codes.append(f"missing_provenance:{key}")
    if (
        "thresholds_version" in raw_mapping
        and raw_mapping.get("thresholds_version") != THRESHOLDS_VERSION
        and "missing_provenance:thresholds_version" not in reason_codes
    ):
        reason_codes.append("invalid_thresholds_version")

    try:
        validated = validate_logged_params(raw_mapping, is_llm=is_llm)
    except (TypeError, ValueError) as error:
        reason_codes.append(f"validate_logged_params_failed:{error}")
        deduped = tuple(dict.fromkeys(reason_codes))
        return ProvenanceCheckResult(
            valid=False,
            run_status="invalid",
            reason="; ".join(deduped),
            reason_codes=deduped,
            validated_params=None,
        )

    if reason_codes:
        deduped = tuple(dict.fromkeys(reason_codes))
        return ProvenanceCheckResult(
            valid=False,
            run_status="invalid",
            reason="; ".join(deduped),
            reason_codes=deduped,
            validated_params=None,
        )

    return ProvenanceCheckResult(
        valid=True,
        run_status="valid",
        reason="ok",
        reason_codes=(),
        validated_params=validated,
    )


def _evaluate_g1(
    data: GoNoGoInput,
    cfg: GoNoGoConfig,
) -> GateCheckResult:
    threshold_meta: dict[str, object] = {
        "bootstrap_method": cfg.bootstrap_method,
        "bootstrap_resamples": cfg.bootstrap_resamples,
        "bootstrap_seed": cfg.bootstrap_seed,
        "min_block_length": cfg.min_block_length,
        "min_excess_return_ci95_low": cfg.min_excess_return_ci95_low,
        "required_baselines": list(REQUIRED_BASELINES),
        "strictly_greater": True,
    }

    if type(data.live_llm_cost_included) is not bool or not data.live_llm_cost_included:
        return GateCheckResult(
            gate="G1",
            passed=False,
            observed={"live_llm_cost_included": data.live_llm_cost_included},
            threshold=threshold_meta,
            reason="live_llm_cost_not_included",
            thresholds_version=cfg.thresholds_version,
        )

    try:
        cand_returns = _decimal_series(
            data.candidate_daily_returns, name="candidate_daily_returns"
        )
    except (TypeError, ValueError) as error:
        return GateCheckResult(
            gate="G1",
            passed=False,
            observed={"error": str(error)},
            threshold=threshold_meta,
            reason="invalid_candidate_returns",
            thresholds_version=cfg.thresholds_version,
        )

    if len(cand_returns) < cfg.min_block_length:
        return GateCheckResult(
            gate="G1",
            passed=False,
            observed={"return_observations": len(cand_returns)},
            threshold=threshold_meta,
            reason="insufficient_return_observations",
            thresholds_version=cfg.thresholds_version,
        )

    try:
        cand_net_ret = (
            _compound_return(cand_returns)
            if data.candidate_net_return is None
            else _to_finite_decimal(
                data.candidate_net_return, name="candidate_net_return"
            )
        )
    except (TypeError, ValueError):
        return GateCheckResult(
            gate="G1",
            passed=False,
            observed={},
            threshold=threshold_meta,
            reason="invalid_candidate_net_return",
            thresholds_version=cfg.thresholds_version,
        )

    if not isinstance(data.baselines, Mapping):
        return GateCheckResult(
            gate="G1",
            passed=False,
            observed={},
            threshold=threshold_meta,
            reason="missing_baselines",
            thresholds_version=cfg.thresholds_version,
        )

    missing_baselines = [
        name for name in REQUIRED_BASELINES if name not in data.baselines
    ]
    if missing_baselines:
        return GateCheckResult(
            gate="G1",
            passed=False,
            observed={"missing_baselines": missing_baselines},
            threshold=threshold_meta,
            reason="missing_baselines:" + ",".join(missing_baselines),
            thresholds_version=cfg.thresholds_version,
        )

    per_baseline: dict[str, dict[str, object]] = {}
    failing_reasons: list[str] = []
    worst_ci_low: Decimal | None = None
    binding_baseline: str | None = None
    best_baseline: str | None = None
    best_baseline_return: Decimal | None = None

    for base_key in REQUIRED_BASELINES:
        baseline = data.baselines[base_key]
        if not isinstance(baseline, BaselinePerformance):
            failing_reasons.append(f"invalid_baseline:{base_key}")
            continue
        if len(baseline.daily_returns) != len(cand_returns):
            failing_reasons.append(f"length_mismatch:{base_key}")
            continue
        assert baseline.net_return is not None

        if best_baseline_return is None or baseline.net_return > best_baseline_return:
            best_baseline_return = baseline.net_return
            best_baseline = base_key

        daily_excess = tuple(
            c_ret - b_ret
            for c_ret, b_ret in zip(cand_returns, baseline.daily_returns, strict=True)
        )
        block_len = politis_white_block_length(
            daily_excess,
            min_block_length=cfg.min_block_length,
            method=cfg.bootstrap_method,
        )
        ci95_low = compute_excess_return_ci95_low(
            daily_excess,
            block_length=block_len,
            resamples=cfg.bootstrap_resamples,
            seed=cfg.bootstrap_seed,
            method=cfg.bootstrap_method,
        )
        point_excess = lab_metrics.excess_return(cand_net_ret, baseline.net_return)
        beat_baseline = (
            ci95_low > cfg.min_excess_return_ci95_low and point_excess > Decimal("0")
        )
        if not beat_baseline:
            failing_reasons.append(f"failed_vs_{base_key}")

        if worst_ci_low is None or ci95_low < worst_ci_low:
            worst_ci_low = ci95_low
            binding_baseline = base_key

        per_baseline[base_key] = {
            "block_length": block_len,
            "excess_return": point_excess,
            "excess_return_ci95_low": ci95_low,
            "label": BASELINE_LABELS[base_key],
            "net_return": baseline.net_return,
            "passed": beat_baseline,
        }

    passed = len(failing_reasons) == 0 and len(per_baseline) == len(REQUIRED_BASELINES)
    return GateCheckResult(
        gate="G1",
        passed=passed,
        observed={
            "baselines": per_baseline,
            "best_baseline": best_baseline,
            "binding_baseline": binding_baseline,
            "candidate_net_return": cand_net_ret,
            "excess_return_ci95_low": worst_ci_low,
            "live_llm_cost_included": True,
        },
        threshold=threshold_meta,
        reason="ok" if passed else ",".join(failing_reasons),
        thresholds_version=cfg.thresholds_version,
    )


def _compute_sample_variance(values: Sequence[Decimal | int]) -> Decimal:
    parsed = _decimal_series(values, name="candidate_trial_sharpes")
    if len(parsed) < 2:
        raise ValueError("at least 2 candidate trial Sharpes are required for variance")
    mean = sum(parsed, start=Decimal(0)) / Decimal(len(parsed))
    return sum(((v - mean) ** 2 for v in parsed), start=Decimal(0)) / Decimal(
        len(parsed) - 1
    )


def _evaluate_g2(
    data: GoNoGoInput,
    cfg: GoNoGoConfig,
) -> GateCheckResult:
    threshold_meta: dict[str, object] = {
        "dsr_kinds": sorted(DSR_KINDS),
        "dsr_role": "candidate",
        "min_dsr": cfg.min_dsr,
        "min_n_trials": 1,
    }

    if data.trial_registry_rows is None:
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={"n_trials": 0},
            threshold=threshold_meta,
            reason="missing_trial_registry",
            thresholds_version=cfg.thresholds_version,
        )

    try:
        n_trials, counted_keys = count_experiment_dsr_trials(
            data.trial_registry_rows,
            experiment_id=data.experiment_id,
            verify_chain=data.verify_trial_chain,
        )
    except (TypeError, ValueError) as error:
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={"error": str(error)},
            threshold=threshold_meta,
            reason="invalid_trial_registry",
            thresholds_version=cfg.thresholds_version,
        )

    if n_trials < 1:
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={"n_trials": n_trials},
            threshold=threshold_meta,
            reason="incomplete_trial_registry_n_lt_1",
            thresholds_version=cfg.thresholds_version,
        )

    if (
        data.candidate_trial_key is not None
        and data.candidate_trial_key not in counted_keys
    ):
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={
                "candidate_trial_key": data.candidate_trial_key,
                "n_trials": n_trials,
            },
            threshold=threshold_meta,
            reason="candidate_trial_not_registered",
            thresholds_version=cfg.thresholds_version,
        )

    if data.candidate_trial_sharpes is not None:
        try:
            sharpe_count = len(data.candidate_trial_sharpes)
        except TypeError:
            return GateCheckResult(
                gate="G2",
                passed=False,
                observed={"n_trials": n_trials},
                threshold=threshold_meta,
                reason="invalid_candidate_trial_sharpes",
                thresholds_version=cfg.thresholds_version,
            )
        if sharpe_count != n_trials:
            return GateCheckResult(
                gate="G2",
                passed=False,
                observed={
                    "candidate_trial_sharpes_count": sharpe_count,
                    "n_trials": n_trials,
                },
                threshold=threshold_meta,
                reason="candidate_trial_sharpes_n_mismatch",
                thresholds_version=cfg.thresholds_version,
            )

    sr_variance: Decimal
    if data.trial_sr_variance is not None:
        try:
            sr_variance = _to_finite_decimal(
                data.trial_sr_variance, name="trial_sr_variance"
            )
            if sr_variance < Decimal("0"):
                raise ValueError("trial_sr_variance must be >= 0")
        except (TypeError, ValueError):
            return GateCheckResult(
                gate="G2",
                passed=False,
                observed={"n_trials": n_trials},
                threshold=threshold_meta,
                reason="invalid_trial_sr_variance",
                thresholds_version=cfg.thresholds_version,
            )
    elif n_trials == 1:
        sr_variance = Decimal("0")
    elif data.candidate_trial_sharpes is not None:
        try:
            sr_variance = _compute_sample_variance(data.candidate_trial_sharpes)
        except (TypeError, ValueError):
            return GateCheckResult(
                gate="G2",
                passed=False,
                observed={"n_trials": n_trials},
                threshold=threshold_meta,
                reason="invalid_candidate_trial_sharpes",
                thresholds_version=cfg.thresholds_version,
            )
    else:
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={"n_trials": n_trials},
            threshold=threshold_meta,
            reason="missing_trial_sr_variance",
            thresholds_version=cfg.thresholds_version,
        )

    if n_trials > 1 and sr_variance <= Decimal("0"):
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={
                "n_trials": n_trials,
                "trial_sr_variance": sr_variance,
            },
            threshold=threshold_meta,
            reason="nonpositive_trial_sr_variance",
            thresholds_version=cfg.thresholds_version,
        )

    try:
        cand_returns = _decimal_series(
            data.candidate_daily_returns, name="candidate_daily_returns"
        )
        dsr_value = lab_metrics.deflated_sharpe(
            cand_returns,
            n_trials,
            trial_sr_variance=sr_variance,
        )
    except (TypeError, ValueError) as error:
        return GateCheckResult(
            gate="G2",
            passed=False,
            observed={
                "error": str(error),
                "n_trials": n_trials,
                "trial_sr_variance": sr_variance,
            },
            threshold=threshold_meta,
            reason="deflated_sharpe_undefined",
            thresholds_version=cfg.thresholds_version,
        )

    passed = dsr_value >= cfg.min_dsr
    return GateCheckResult(
        gate="G2",
        passed=passed,
        observed={
            "deflated_sharpe": dsr_value,
            "n_trials": n_trials,
            "trial_sr_variance": sr_variance,
        },
        threshold=threshold_meta,
        reason="ok" if passed else "deflated_sharpe_below_threshold",
        thresholds_version=cfg.thresholds_version,
    )


def _resolve_cutoff_result(
    data: GoNoGoInput,
    cfg: GoNoGoConfig,
) -> tuple[CutoffGuardResult | None, str | None]:
    if data.cutoff_result is not None:
        if not isinstance(data.cutoff_result, CutoffGuardResult):
            return None, "invalid_cutoff_result"
        if data.cutoff_result.is_llm != data.is_llm:
            return None, "cutoff_result_is_llm_mismatch"
        return data.cutoff_result, None

    if data.window_start is None or data.window_end is None:
        return None, "missing_cutoff_window"

    try:
        result = evaluate_cutoff_guard(
            is_llm=data.is_llm,
            window_start=data.window_start,
            window_end=data.window_end,
            trades=data.closed_trades,
            model_cutoff_date=data.model_cutoff_date,
            config=cfg.cutoff_config,
            pre_cutoff_stress_passed=data.pre_cutoff_stress_passed,
            pre_cutoff_edge_positive=data.pre_cutoff_edge_positive,
            post_cutoff_edge_positive=data.post_cutoff_edge_positive,
        )
    except (TypeError, ValueError) as error:
        return None, f"cutoff_guard_error:{error}"
    return result, None


def _evaluate_g3_and_g5(
    data: GoNoGoInput,
    cfg: GoNoGoConfig,
    provenance: ProvenanceCheckResult,
) -> tuple[GateCheckResult, GateCheckResult]:
    ccfg = cfg.cutoff_config
    g3_threshold: dict[str, object] = {
        "min_trades": ccfg.baseline_min_trades,
        "min_years": ccfg.baseline_min_years,
        "required_year": ccfg.baseline_required_year,
    }
    g5_threshold: dict[str, object] = {
        "min_post_cutoff_months": ccfg.llm_min_post_cutoff_months,
        "min_post_cutoff_trades": ccfg.llm_min_post_cutoff_trades,
        "pre_cutoff_cannot_approve": True,
    }

    cutoff_res, err = _resolve_cutoff_result(data, cfg)

    if not data.is_llm:
        g5 = GateCheckResult(
            gate="G5",
            passed=True,
            applicable=False,
            observed={"applicable": False},
            threshold={"applicable": False},
            reason="not_applicable_non_llm",
            thresholds_version=cfg.thresholds_version,
        )
        if cutoff_res is None:
            g3 = GateCheckResult(
                gate="G3",
                passed=False,
                observed={},
                threshold=g3_threshold,
                reason=err or "missing_cutoff_result",
                thresholds_version=cfg.thresholds_version,
            )
            return g3, g5

        reasons: list[str] = list(cutoff_res.reason_codes)
        if (
            cutoff_res.total_trades < ccfg.baseline_min_trades
            and "insufficient_trades" not in reasons
        ):
            reasons.append("insufficient_trades")
        if (
            cutoff_res.total_span_years < ccfg.baseline_min_years
            and "insufficient_span_years" not in reasons
        ):
            reasons.append("insufficient_span_years")
        if (
            not cutoff_res.includes_required_year
            and "missing_required_year" not in reasons
        ):
            reasons.append("missing_required_year")

        passed = cutoff_res.passed and len(reasons) == 0
        g3 = GateCheckResult(
            gate="G3",
            passed=passed,
            observed={
                "includes_required_year": cutoff_res.includes_required_year,
                "total_span_years": cutoff_res.total_span_years,
                "total_trades": cutoff_res.total_trades,
            },
            threshold=g3_threshold,
            reason="ok" if passed else ",".join(reasons),
            thresholds_version=cfg.thresholds_version,
        )
        return g3, g5

    # LLM candidate: G3 is superseded by G5 (strictly post-cutoff C1 sample rules).
    g3 = GateCheckResult(
        gate="G3",
        passed=True,
        applicable=False,
        observed={"applicable": False},
        threshold={"applicable": False},
        reason="not_applicable_superseded_by_g5_llm",
        thresholds_version=cfg.thresholds_version,
    )
    if cutoff_res is None:
        g5 = GateCheckResult(
            gate="G5",
            passed=False,
            observed={},
            threshold=g5_threshold,
            reason=err or "missing_cutoff_result",
            thresholds_version=cfg.thresholds_version,
        )
        return g3, g5

    reasons = list(cutoff_res.reason_codes)
    if (
        cutoff_res.model_cutoff_date is None
        and "missing_model_cutoff_date" not in reasons
    ):
        reasons.append("missing_model_cutoff_date")
    if (
        cutoff_res.post_cutoff_trades < ccfg.llm_min_post_cutoff_trades
        and "insufficient_post_cutoff_trades" not in reasons
    ):
        reasons.append("insufficient_post_cutoff_trades")
    if (
        cutoff_res.post_cutoff_months < ccfg.llm_min_post_cutoff_months
        and "insufficient_post_cutoff_months" not in reasons
    ):
        reasons.append("insufficient_post_cutoff_months")

    logged_cutoff: object = None
    if provenance.validated_params is not None:
        logged_cutoff = provenance.validated_params.get("model_cutoff_date")
    try:
        parsed_logged_cutoff = validate_model_cutoff_date(logged_cutoff, required=True)
        parsed_observed_cutoff = (
            None
            if cutoff_res.model_cutoff_date is None
            else validate_model_cutoff_date(cutoff_res.model_cutoff_date)
        )
    except (TypeError, ValueError):
        parsed_logged_cutoff = None
        parsed_observed_cutoff = None
    if (
        parsed_logged_cutoff is None
        or parsed_observed_cutoff is None
        or parsed_logged_cutoff != parsed_observed_cutoff
    ) and "model_cutoff_date_mismatch" not in reasons:
        reasons.append("model_cutoff_date_mismatch")

    passed = cutoff_res.passed and len(reasons) == 0
    g5 = GateCheckResult(
        gate="G5",
        passed=passed,
        observed={
            "model_cutoff_date": (
                None
                if cutoff_res.model_cutoff_date is None
                else format_cutoff_date_utc(cutoff_res.model_cutoff_date)
            ),
            "post_cutoff_months": cutoff_res.post_cutoff_months,
            "post_cutoff_trades": cutoff_res.post_cutoff_trades,
            "pre_cutoff_trades": cutoff_res.pre_cutoff_trades,
            "regime": cutoff_res.regime,
            "verdict": cutoff_res.verdict,
        },
        threshold=g5_threshold,
        reason="ok" if passed else ",".join(reasons),
        thresholds_version=cfg.thresholds_version,
    )
    return g3, g5


def _evaluate_g4(
    data: GoNoGoInput,
    cfg: GoNoGoConfig,
) -> GateCheckResult:
    bh_baseline = (
        data.baselines.get("buy_and_hold")
        if isinstance(data.baselines, Mapping)
        else None
    )
    bh_dd: Decimal | None = (
        bh_baseline.max_drawdown
        if isinstance(bh_baseline, BaselinePerformance)
        else None
    )

    threshold_meta: dict[str, object] = {
        "bh_max_drawdown": bh_dd,
        "max_drawdown_ceiling": cfg.max_drawdown,
        "require_conservation": True,
        "require_risk_invariants": True,
    }

    reasons: list[str] = []

    cand_dd: Decimal | None = None
    if data.candidate_max_drawdown is not None:
        try:
            cand_dd = _to_finite_decimal(
                data.candidate_max_drawdown, name="candidate_max_drawdown"
            )
            if cand_dd < Decimal("0") or cand_dd > Decimal("1"):
                raise ValueError("candidate_max_drawdown out of [0, 1]")
        except (TypeError, ValueError):
            reasons.append("invalid_candidate_max_drawdown")
    elif data.candidate_equity_curve is not None:
        try:
            cand_dd = lab_metrics.max_drawdown(data.candidate_equity_curve)
        except (TypeError, ValueError):
            reasons.append("invalid_candidate_equity_curve")
    else:
        reasons.append("missing_candidate_max_drawdown")

    if bh_dd is None:
        reasons.append("missing_bh_max_drawdown")

    if cand_dd is not None:
        if cand_dd > cfg.max_drawdown:
            reasons.append("max_drawdown_exceeds_ceiling")
        if bh_dd is not None and cand_dd > bh_dd:
            reasons.append("max_drawdown_exceeds_buy_and_hold")

    risk_ok = type(data.risk_invariants_passed) is bool and data.risk_invariants_passed
    if not risk_ok:
        reasons.append("risk_invariants_failed")

    conservation_flag_ok = (
        type(data.conservation_verified) is bool and data.conservation_verified
    )
    summary_conservation_ok = True
    if data.candidate_summary is not None:
        try:
            summary_conservation_ok = verify_summary_t6_conservation(
                data.candidate_summary
            )
        except TypeError:
            summary_conservation_ok = False
    conservation_ok = conservation_flag_ok and summary_conservation_ok
    if not conservation_ok:
        reasons.append("t6_conservation_failed")

    passed = len(reasons) == 0
    return GateCheckResult(
        gate="G4",
        passed=passed,
        observed={
            "bh_max_drawdown": bh_dd,
            "conservation_verified": conservation_ok,
            "max_drawdown": cand_dd,
            "risk_invariants_passed": risk_ok,
        },
        threshold=threshold_meta,
        reason="ok" if passed else ",".join(reasons),
        thresholds_version=cfg.thresholds_version,
    )


def _evaluate_g6(
    data: GoNoGoInput,
    cfg: GoNoGoConfig,
) -> tuple[GateCheckResult, Decimal | None]:
    if not data.is_llm:
        return (
            GateCheckResult(
                gate="G6",
                passed=True,
                applicable=False,
                observed={"applicable": False},
                threshold={"applicable": False},
                reason="not_applicable_non_llm",
                thresholds_version=cfg.thresholds_version,
            ),
            None,
        )

    threshold_meta: dict[str, object] = {
        "min_agreement": cfg.g6_min_agreement,
        "min_decisions": cfg.g6_min_decisions,
        "min_reruns": cfg.g6_min_reruns,
    }

    report = data.stability_report
    if not isinstance(report, StabilityReport):
        return (
            GateCheckResult(
                gate="G6",
                passed=False,
                observed={},
                threshold=threshold_meta,
                reason="missing_stability_report",
                thresholds_version=cfg.thresholds_version,
            ),
            None,
        )

    reasons: list[str] = []
    if report.reruns < cfg.g6_min_reruns:
        reasons.append("insufficient_reruns")

    unique_decisions = (
        len({item.cache_key for item in report.decisions})
        if len(report.decisions) > 0
        else report.decisions_evaluated
    )
    if (
        report.decisions_evaluated < cfg.g6_min_decisions
        or unique_decisions < cfg.g6_min_decisions
    ):
        reasons.append("insufficient_decisions")

    if report.agreement < cfg.g6_min_agreement:
        reasons.append("agreement_below_threshold")

    if report.budget_exceeded_count > 0:
        reasons.append("budget_exceeded")

    if not report.passed and not reasons:
        reasons.append(report.reason or "stability_report_failed")

    invalid_json_rate: Decimal | None = None
    invalid_json_count = 0
    total_llm_calls = 0
    outcome_counts: dict[str, int] = {}

    try:
        if data.llm_call_counts is not None:
            (
                invalid_json_rate,
                invalid_json_count,
                total_llm_calls,
                outcome_counts,
            ) = compute_llm_invalid_json_rate(
                data.llm_call_counts, model=data.llm_model
            )
        elif data.metrics_exporter is not None:
            extracted = extract_llm_call_counts_from_exporter(
                data.metrics_exporter, model=data.llm_model
            )
            (
                invalid_json_rate,
                invalid_json_count,
                total_llm_calls,
                outcome_counts,
            ) = compute_llm_invalid_json_rate(extracted)
        else:
            derived_counts = {
                "ok": report.ok_count,
                "invalid_json": report.invalid_json_count,
                "out_of_mandate": report.out_of_mandate_count,
                "rate_limited": report.rate_limited_count,
                "error": report.error_count,
                "budget_exceeded": report.budget_exceeded_count,
            }
            (
                invalid_json_rate,
                invalid_json_count,
                total_llm_calls,
                outcome_counts,
            ) = compute_llm_invalid_json_rate(derived_counts)
    except (TypeError, ValueError):
        reasons.append("invalid_llm_call_counts")

    passed = len(reasons) == 0
    return (
        GateCheckResult(
            gate="G6",
            passed=passed,
            observed={
                "decisions_evaluated": report.decisions_evaluated,
                "llm_invalid_json_count": invalid_json_count,
                "llm_invalid_json_rate": invalid_json_rate,
                "llm_outcome_counts": outcome_counts,
                "llm_signal_agreement": report.agreement,
                "llm_total_calls": total_llm_calls,
                "reruns": report.reruns,
                "unique_decisions": unique_decisions,
            },
            threshold=threshold_meta,
            reason="ok" if passed else ",".join(reasons),
            thresholds_version=cfg.thresholds_version,
        ),
        invalid_json_rate,
    )


def evaluate_go_nogo(
    data: GoNoGoInput,
    *,
    config: GoNoGoConfig | None = None,
    prometheus_passed: bool | None = None,
    prometheus_reason: str | None = None,
) -> GoNoGoResult:
    """Evaluate T14 and gates G1-G6 deterministically against frozen v1 thresholds.

    Parameters
    ----------
    data:
        Structured :class:`GoNoGoInput` evidence bundle.
    config:
        Optional :class:`GoNoGoConfig` (defaults to frozen ``METRICS.md`` v1).
    prometheus_passed:
        When not ``None``, incorporates Prometheus gate health directly into
        the overall verdict (``False`` forces ``NO_GO``).
    prometheus_reason:
        Optional reason string recorded when ``prometheus_passed`` is supplied.
    """
    if not isinstance(data, GoNoGoInput):
        raise TypeError("data must be a GoNoGoInput")
    _require_nonempty_str(data.experiment_id, name="experiment_id")
    _require_nonempty_str(data.strategy_id, name="strategy_id")
    _require_bool(data.is_llm, name="is_llm")
    if prometheus_passed is not None:
        _require_bool(prometheus_passed, name="prometheus_passed")

    if config is None:
        cfg = GoNoGoConfig()
    elif isinstance(config, GoNoGoConfig):
        cfg = config
    else:
        raise TypeError("config must be a GoNoGoConfig or None")

    provenance = _evaluate_t14(data.mlflow_params, is_llm=data.is_llm)
    g1 = _evaluate_g1(data, cfg)
    g2 = _evaluate_g2(data, cfg)
    g3, g5 = _evaluate_g3_and_g5(data, cfg, provenance)
    g4 = _evaluate_g4(data, cfg)
    g6, invalid_json_rate = _evaluate_g6(data, cfg)

    gates = (g1, g2, g3, g4, g5, g6)
    failing_gates: list[str] = []
    failing_reasons: list[str] = []

    if not provenance.valid:
        failing_gates.append("T14")
        failing_reasons.append(f"T14:{provenance.reason}")

    prometheus_checked = prometheus_passed is not None
    if prometheus_checked and prometheus_passed is not True:
        failing_gates.append("PROMETHEUS")
        reason_text = prometheus_reason or "prometheus_gate_failed"
        failing_reasons.append(f"PROMETHEUS:{reason_text}")

    for gate in gates:
        if not gate.passed:
            failing_gates.append(gate.gate)
            failing_reasons.append(f"{gate.gate}:{gate.reason}")

    overall_passed = len(failing_gates) == 0
    verdict: GoNoGoVerdict = "GO" if overall_passed else "NO_GO"

    return GoNoGoResult(
        verdict=verdict,
        passed=overall_passed,
        valid=provenance.valid,
        run_status=provenance.run_status,
        thresholds_version=cfg.thresholds_version,
        experiment_id=data.experiment_id,
        strategy_id=data.strategy_id,
        is_llm=data.is_llm,
        provenance=provenance,
        gates=gates,
        failing_gates=tuple(failing_gates),
        failing_reasons=tuple(failing_reasons),
        prometheus_checked=prometheus_checked,
        prometheus_passed=prometheus_passed,
        prometheus_reason=prometheus_reason,
        llm_invalid_json_rate=invalid_json_rate,
        config=cfg,
    )


def build_go_nogo_input_from_eval_result(
    eval_result: EvalRunResult,
    *,
    trial_registry_rows: Sequence[Mapping[str, object]],
    trial_sr_variance: Decimal | None = None,
    candidate_trial_sharpes: Sequence[Decimal | int] | None = None,
    verify_trial_chain: bool = False,
    risk_invariants_passed: bool = True,
    conservation_verified: bool = True,
    llm_call_counts: (Mapping[str, int] | Mapping[tuple[str, str], int] | None) = None,
    metrics_exporter: MetricsExporter | None = None,
) -> GoNoGoInput:
    """Construct a :class:`GoNoGoInput` directly from an :class:`EvalRunResult`."""
    if not isinstance(eval_result, EvalRunResult):
        raise TypeError("eval_result must be an EvalRunResult")

    cand = eval_result.candidate
    bh_wf = eval_result.buy_and_hold.walk_forward
    mom_wf = eval_result.simple_momentum.walk_forward
    rand_suite = eval_result.seeded_random.random_suite

    baselines: dict[str, BaselinePerformance] = {}
    if bh_wf is not None:
        baselines["buy_and_hold"] = BaselinePerformance(
            name="buy_and_hold",
            daily_returns=bh_wf.combined_returns,
            net_return=bh_wf.combined_metrics.net_return,
            max_drawdown=bh_wf.combined_metrics.max_drawdown,
        )
    if mom_wf is not None:
        baselines["simple_momentum"] = BaselinePerformance(
            name="simple_momentum",
            daily_returns=mom_wf.combined_returns,
            net_return=mom_wf.combined_metrics.net_return,
            max_drawdown=mom_wf.combined_metrics.max_drawdown,
        )
    if rand_suite is not None and rand_suite.runs:
        run_return_series: list[tuple[Decimal, ...]] = []
        for run_item in rand_suite.runs:
            series = (
                run_item.combined_returns
                if hasattr(run_item, "combined_returns")
                else run_item.returns
            )
            run_return_series.append(tuple(series))
        if run_return_series and len({len(s) for s in run_return_series}) == 1:
            count = Decimal(len(run_return_series))
            mean_daily = tuple(
                sum((s[idx] for s in run_return_series), start=Decimal(0)) / count
                for idx in range(len(run_return_series[0]))
            )
            baselines["seeded_random"] = BaselinePerformance(
                name="seeded_random",
                daily_returns=mean_daily,
                net_return=rand_suite.mean_net_return,
            )

    live_cost_included = (
        eval_result.config.candidate_budget == "live"
        if eval_result.config.is_llm
        else True
    )

    return GoNoGoInput(
        experiment_id=eval_result.config.experiment_id,
        strategy_id=cand.strategy_id,
        is_llm=eval_result.config.is_llm,
        mlflow_params=cand.mlflow_params,
        candidate_daily_returns=cand.walk_forward.combined_returns,
        candidate_net_return=cand.walk_forward.combined_metrics.net_return,
        candidate_max_drawdown=cand.walk_forward.combined_metrics.max_drawdown,
        candidate_equity_curve=cand.walk_forward.combined_equity_curve,
        candidate_summary=cand.walk_forward.combined_summary,
        candidate_trial_key=cand.trial_key,
        baselines=baselines,
        trial_registry_rows=trial_registry_rows,
        trial_sr_variance=trial_sr_variance,
        candidate_trial_sharpes=candidate_trial_sharpes,
        verify_trial_chain=verify_trial_chain,
        live_llm_cost_included=live_cost_included,
        cutoff_result=cand.cutoff_result,
        risk_invariants_passed=risk_invariants_passed,
        conservation_verified=conservation_verified,
        stability_report=cand.stability_report,
        llm_call_counts=llm_call_counts,
        metrics_exporter=metrics_exporter,
        llm_model=eval_result.config.model_name if eval_result.config.is_llm else None,
    )


__all__ = [
    "BASELINE_LABELS",
    "DEFAULT_BOOTSTRAP_RESAMPLES",
    "DEFAULT_BOOTSTRAP_SEED",
    "DEFAULT_G1_MIN_EXCESS_CI95_LOW",
    "DEFAULT_G2_MIN_DSR",
    "DEFAULT_G4_MAX_DRAWDOWN",
    "DEFAULT_G6_MIN_AGREEMENT",
    "DEFAULT_G6_MIN_DECISIONS",
    "DEFAULT_G6_MIN_RERUNS",
    "DEFAULT_MIN_BLOCK_LENGTH",
    "REQUIRED_BASELINES",
    "THRESHOLDS_VERSION",
    "BaselinePerformance",
    "BootstrapMethod",
    "GateCheckResult",
    "GoNoGoConfig",
    "GoNoGoInput",
    "GoNoGoResult",
    "GoNoGoVerdict",
    "ProvenanceCheckResult",
    "RunStatus",
    "build_go_nogo_input_from_eval_result",
    "compute_excess_return_ci95_low",
    "compute_llm_invalid_json_rate",
    "count_experiment_dsr_trials",
    "evaluate_go_nogo",
    "extract_llm_call_counts_from_exporter",
    "politis_white_block_length",
    "stationary_excess_return_ci95_low",
    "verify_summary_t6_conservation",
]
