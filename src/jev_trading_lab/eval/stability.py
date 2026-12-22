"""G6 uncached LLM stability runner (P3-4: C7).

Runs ``N`` uncached reruns (default ``5``) across at least ``min_decisions``
(default ``50``) sampled decisions via
:class:`~jev_trading_lab.llm.client.LLMSignalClient`:

- Enforces ``bypass_cache=True`` on every call and verifies fail-closed that no
  rerun hits the replay cache.
- Enforces ``budget="research"`` on every request so stability spend is billed
  strictly to the ``research`` bucket under the shared monthly ``$100/mo`` cap
  (never ``live``).
- Computes ``llm_signal_agreement`` via
  :func:`~jev_trading_lab.metrics.llm_signal_agreement` where non-``ok``
  outcomes (``invalid_json``, ``out_of_mandate``, ``rate_limited``, ``error``,
  ``budget_exceeded``) never count as matching each other or as agreeing.
- Fails closed on insufficient decisions (``< min_decisions``), monthly budget
  exhaustion (``BudgetExceededError``), or ``agreement < agreement_threshold``.
- All cost arithmetic stays in strict built-in ``int`` microdollars.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import validate_utc_us
from jev_trading_lab.llm.budget import BudgetExceededError
from jev_trading_lab.llm.client import (
    LLMRequest,
    LLMSignalClient,
    SignalMandate,
)

DEFAULT_STABILITY_RERUNS: Final[int] = 5
DEFAULT_MIN_DECISIONS: Final[int] = 50
DEFAULT_AGREEMENT_THRESHOLD: Final[float] = 0.80

REASON_STABILITY_OK: Final[str] = "ok"
REASON_INSUFFICIENT_DECISIONS: Final[str] = "insufficient_decisions"
REASON_BUDGET_EXCEEDED: Final[str] = "budget_exceeded"
REASON_AGREEMENT_BELOW_THRESHOLD: Final[str] = "agreement_below_threshold"

StabilityRerunOutcome = Literal[
    "ok",
    "error",
    "rate_limited",
    "invalid_json",
    "out_of_mandate",
    "budget_exceeded",
]


def _require_int(value: object, *, name: str, minimum: int | None = None) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_threshold(
    value: object,
    *,
    name: str = "agreement_threshold",
    minimum: float = DEFAULT_AGREEMENT_THRESHOLD,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number in [{minimum}, 1]")
    as_float = float(value)
    if not math.isfinite(as_float) or not minimum <= as_float <= 1.0:
        raise ValueError(f"{name} must be in [{minimum}, 1]")
    return as_float


def _require_positive_utc_us(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    validated = validate_utc_us(value)
    if validated <= 0:
        raise ValueError(f"{name} must be > 0")
    return validated


def _as_research_request(request: LLMRequest) -> LLMRequest:
    """Return an equivalent :class:`LLMRequest` strictly scoped to ``research``."""
    if request.budget == "research":
        return request
    return LLMRequest(
        model=request.model,
        model_version=request.model_version,
        prompt=request.prompt,
        input_payload=dict(request.input_payload),
        asof_ts_us=request.asof_ts_us,
        schema_version=request.schema_version,
        budget="research",
        estimated_cost_micros=request.estimated_cost_micros,
    )


@dataclass(frozen=True, slots=True)
class StabilityConfig:
    """Immutable configuration for G6 uncached stability evaluation."""

    reruns: int = DEFAULT_STABILITY_RERUNS
    min_decisions: int = DEFAULT_MIN_DECISIONS
    agreement_threshold: float = DEFAULT_AGREEMENT_THRESHOLD
    seed: int = 0
    sample_size: int | None = None

    def __post_init__(self) -> None:
        _require_int(
            self.reruns,
            name="reruns",
            minimum=DEFAULT_STABILITY_RERUNS,
        )
        min_dec = _require_int(
            self.min_decisions,
            name="min_decisions",
            minimum=DEFAULT_MIN_DECISIONS,
        )
        validated_threshold = _require_threshold(
            self.agreement_threshold,
            name="agreement_threshold",
            minimum=DEFAULT_AGREEMENT_THRESHOLD,
        )
        _require_int(self.seed, name="seed")
        if self.sample_size is not None:
            _require_int(self.sample_size, name="sample_size", minimum=min_dec)
        object.__setattr__(self, "agreement_threshold", validated_threshold)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "agreement_threshold": str(Decimal(str(self.agreement_threshold))),
            "min_decisions": self.min_decisions,
            "reruns": self.reruns,
            "sample_size": self.sample_size,
            "seed": self.seed,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("stability_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class DecisionStabilityResult:
    """Per-decision uncached rerun breakdown across ``N`` stability reruns."""

    decision_index: int
    cache_key: str
    asof_ts_us: int
    actions: tuple[str | None, ...]
    outcomes: tuple[StabilityRerunOutcome, ...]
    agreed: bool
    dominant_action: str | None
    agreement_fraction: Decimal
    cost_micros: int
    ok_count: int
    invalid_json_count: int
    out_of_mandate_count: int
    budget_exceeded_count: int
    rate_limited_count: int
    error_count: int

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "actions": list(self.actions),
            "agreed": self.agreed,
            "agreement_fraction": str(self.agreement_fraction),
            "asof_ts_us": self.asof_ts_us,
            "budget_exceeded_count": self.budget_exceeded_count,
            "cache_key": self.cache_key,
            "cost_micros": self.cost_micros,
            "decision_index": self.decision_index,
            "dominant_action": self.dominant_action,
            "error_count": self.error_count,
            "invalid_json_count": self.invalid_json_count,
            "ok_count": self.ok_count,
            "out_of_mandate_count": self.out_of_mandate_count,
            "outcomes": list(self.outcomes),
            "rate_limited_count": self.rate_limited_count,
        }


@dataclass(frozen=True, slots=True)
class StabilityReport:
    """Frozen deterministic G6 uncached stability report."""

    passed: bool
    reason: str
    reason_codes: tuple[str, ...]
    agreement: Decimal
    threshold: float
    reruns: int
    min_decisions: int
    decisions_provided: int
    decisions_evaluated: int
    agreed_decisions: int
    seed: int
    total_cost_micros: int
    ok_count: int
    invalid_json_count: int
    out_of_mandate_count: int
    budget_exceeded_count: int
    rate_limited_count: int
    error_count: int
    non_ok_count: int
    decisions: tuple[DecisionStabilityResult, ...]

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "agreed_decisions": self.agreed_decisions,
            "agreement": str(self.agreement),
            "budget_exceeded_count": self.budget_exceeded_count,
            "decisions": [item.to_canonical() for item in self.decisions],
            "decisions_evaluated": self.decisions_evaluated,
            "decisions_provided": self.decisions_provided,
            "error_count": self.error_count,
            "invalid_json_count": self.invalid_json_count,
            "min_decisions": self.min_decisions,
            "non_ok_count": self.non_ok_count,
            "ok_count": self.ok_count,
            "out_of_mandate_count": self.out_of_mandate_count,
            "passed": self.passed,
            "rate_limited_count": self.rate_limited_count,
            "reason": self.reason,
            "reason_codes": list(self.reason_codes),
            "reruns": self.reruns,
            "seed": self.seed,
            "threshold": str(Decimal(str(self.threshold))),
            "total_cost_micros": self.total_cost_micros,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("stability_report", self.to_canonical())


def run_stability_check(
    client: LLMSignalClient,
    decisions: Sequence[LLMRequest],
    *,
    config: StabilityConfig | None = None,
    mandate: SignalMandate | None = None,
    billing_ts_us: int | None = None,
) -> StabilityReport:
    """Execute the G6 uncached stability check over sampled LLM decisions.

    Enforces ``bypass_cache=True`` and ``budget="research"`` on every call.
    Fails closed when ``len(decisions) < config.min_decisions``, when the
    monthly budget cap is exhausted, or when ``llm_signal_agreement`` falls
    below ``config.agreement_threshold``.
    """
    if not isinstance(client, LLMSignalClient):
        raise TypeError("client must be an LLMSignalClient")
    if isinstance(decisions, (str, bytes)) or not isinstance(decisions, Sequence):
        raise TypeError("decisions must be a sequence of LLMRequest")
    seen_cache_keys: set[str] = set()
    for request in decisions:
        if not isinstance(request, LLMRequest):
            raise TypeError("decisions must contain LLMRequest instances")
        if request.cache_key in seen_cache_keys:
            raise ValueError(f"duplicate decision cache_key: {request.cache_key!r}")
        seen_cache_keys.add(request.cache_key)

    if config is None:
        cfg = StabilityConfig()
    elif isinstance(config, StabilityConfig):
        cfg = config
    else:
        raise TypeError("config must be a StabilityConfig or None")

    if mandate is not None and not isinstance(mandate, SignalMandate):
        raise TypeError("mandate must be a SignalMandate or None")
    if billing_ts_us is not None:
        _require_positive_utc_us(billing_ts_us, name="billing_ts_us")

    decisions_provided = len(decisions)
    if decisions_provided < cfg.min_decisions:
        return StabilityReport(
            passed=False,
            reason=REASON_INSUFFICIENT_DECISIONS,
            reason_codes=(REASON_INSUFFICIENT_DECISIONS,),
            agreement=Decimal(0),
            threshold=cfg.agreement_threshold,
            reruns=cfg.reruns,
            min_decisions=cfg.min_decisions,
            decisions_provided=decisions_provided,
            decisions_evaluated=0,
            agreed_decisions=0,
            seed=cfg.seed,
            total_cost_micros=0,
            ok_count=0,
            invalid_json_count=0,
            out_of_mandate_count=0,
            budget_exceeded_count=0,
            rate_limited_count=0,
            error_count=0,
            non_ok_count=0,
            decisions=(),
        )

    target_count = (
        cfg.min_decisions
        if cfg.sample_size is None
        else min(cfg.sample_size, decisions_provided)
    )
    if decisions_provided == target_count:
        selected_indices = tuple(range(decisions_provided))
    else:
        rng = random.Random(cfg.seed)
        selected_indices = tuple(
            sorted(rng.sample(range(decisions_provided), target_count))
        )

    decision_results: list[DecisionStabilityResult] = []
    metric_sequences: list[tuple[str, ...]] = []
    total_cost_micros = 0
    total_ok = 0
    total_invalid_json = 0
    total_out_of_mandate = 0
    total_budget_exceeded = 0
    total_rate_limited = 0
    total_error = 0
    budget_exhausted = False

    for decision_index in selected_indices:
        research_request = _as_research_request(decisions[decision_index])
        actions: list[str | None] = []
        outcomes: list[StabilityRerunOutcome] = []
        metric_directions: list[str] = []
        decision_cost = 0
        dec_ok = 0
        dec_invalid_json = 0
        dec_out_of_mandate = 0
        dec_budget_exceeded = 0
        dec_rate_limited = 0
        dec_error = 0

        for rerun_idx in range(cfg.reruns):
            try:
                call_result = client.generate_signal(
                    research_request,
                    bypass_cache=True,
                    mandate=mandate,
                    billing_ts_us=billing_ts_us,
                )
            except BudgetExceededError:
                outcomes.append("budget_exceeded")
                actions.append(None)
                metric_directions.append(f"__non_ok_budget_exceeded_{rerun_idx}__")
                dec_budget_exceeded += 1
                total_budget_exceeded += 1
                budget_exhausted = True
                break

            if call_result.cache_hit:
                raise RuntimeError(
                    "G6 stability rerun unexpectedly hit replay cache despite "
                    "bypass_cache=True"
                )

            decision_cost += call_result.cost_micros
            total_cost_micros += call_result.cost_micros
            outcome: StabilityRerunOutcome = call_result.outcome
            outcomes.append(outcome)

            if outcome == "ok" and call_result.signal is not None:
                direction = call_result.signal.side.value
                actions.append(direction)
                metric_directions.append(direction)
                dec_ok += 1
                total_ok += 1
            else:
                actions.append(None)
                metric_directions.append(f"__non_ok_{outcome}_{rerun_idx}__")
                if outcome == "invalid_json":
                    dec_invalid_json += 1
                    total_invalid_json += 1
                elif outcome == "out_of_mandate":
                    dec_out_of_mandate += 1
                    total_out_of_mandate += 1
                elif outcome == "rate_limited":
                    dec_rate_limited += 1
                    total_rate_limited += 1
                else:
                    dec_error += 1
                    total_error += 1

        # Pad any budget-aborted sequence with unique sentinels so a single
        # aborted rerun can never appear unanimous in llm_signal_agreement().
        for pad_idx in range(len(metric_directions), cfg.reruns):
            metric_directions.append(f"__aborted_budget_exceeded_{pad_idx}__")

        valid_actions = [a for a in actions if a is not None]
        if valid_actions:
            counts = Counter(valid_actions)
            # Deterministic tie-break by count descending, then action name.
            dominant_action, dominant_count = sorted(
                counts.items(), key=lambda pair: (-pair[1], pair[0])
            )[0]
            agreement_fraction = Decimal(dominant_count) / Decimal(cfg.reruns)
        else:
            dominant_action = None
            agreement_fraction = Decimal(0)

        agreed = (
            len(outcomes) == cfg.reruns
            and dec_ok == cfg.reruns
            and len(valid_actions) == cfg.reruns
            and all(action == valid_actions[0] for action in valid_actions)
        )

        decision_results.append(
            DecisionStabilityResult(
                decision_index=decision_index,
                cache_key=research_request.cache_key,
                asof_ts_us=research_request.asof_ts_us,
                actions=tuple(actions),
                outcomes=tuple(outcomes),
                agreed=agreed,
                dominant_action=dominant_action,
                agreement_fraction=agreement_fraction,
                cost_micros=decision_cost,
                ok_count=dec_ok,
                invalid_json_count=dec_invalid_json,
                out_of_mandate_count=dec_out_of_mandate,
                budget_exceeded_count=dec_budget_exceeded,
                rate_limited_count=dec_rate_limited,
                error_count=dec_error,
            )
        )
        metric_sequences.append(tuple(metric_directions))

        if budget_exhausted:
            break

    agreement = (
        lab_metrics.llm_signal_agreement(metric_sequences)
        if metric_sequences
        else Decimal(0)
    )
    decisions_evaluated = len(decision_results)
    agreed_decisions = sum(1 for item in decision_results if item.agreed)
    non_ok_count = (
        total_invalid_json
        + total_out_of_mandate
        + total_budget_exceeded
        + total_rate_limited
        + total_error
    )

    reason_codes: list[str] = []
    if total_budget_exceeded > 0:
        reason_codes.append(REASON_BUDGET_EXCEEDED)
    if decisions_evaluated < cfg.min_decisions:
        reason_codes.append(REASON_INSUFFICIENT_DECISIONS)
    if agreement < Decimal(str(cfg.agreement_threshold)):
        reason_codes.append(REASON_AGREEMENT_BELOW_THRESHOLD)

    passed = len(reason_codes) == 0
    reason = REASON_STABILITY_OK if passed else ",".join(reason_codes)

    return StabilityReport(
        passed=passed,
        reason=reason,
        reason_codes=tuple(reason_codes),
        agreement=agreement,
        threshold=cfg.agreement_threshold,
        reruns=cfg.reruns,
        min_decisions=cfg.min_decisions,
        decisions_provided=decisions_provided,
        decisions_evaluated=decisions_evaluated,
        agreed_decisions=agreed_decisions,
        seed=cfg.seed,
        total_cost_micros=total_cost_micros,
        ok_count=total_ok,
        invalid_json_count=total_invalid_json,
        out_of_mandate_count=total_out_of_mandate,
        budget_exceeded_count=total_budget_exceeded,
        rate_limited_count=total_rate_limited,
        error_count=total_error,
        non_ok_count=non_ok_count,
        decisions=tuple(decision_results),
    )
