"""Unit and adversarial tests for the G6 uncached stability runner (P3-4: C7)."""

from __future__ import annotations

import json
import math
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.eval.stability import (
    DEFAULT_AGREEMENT_THRESHOLD,
    DEFAULT_MIN_DECISIONS,
    DEFAULT_STABILITY_RERUNS,
    REASON_AGREEMENT_BELOW_THRESHOLD,
    REASON_BUDGET_EXCEEDED,
    REASON_INSUFFICIENT_DECISIONS,
    REASON_STABILITY_OK,
    StabilityConfig,
    run_stability_check,
)
from jev_trading_lab.llm.budget import (
    DEFAULT_MONTHLY_CAP_MICROS,
    BudgetConfig,
    LLMBudgetEnforcer,
)
from jev_trading_lab.llm.cache import CachedResponse, ReplayCache
from jev_trading_lab.llm.client import (
    LLMRateLimitError,
    LLMRequest,
    LLMSignalClient,
    LLMTransportError,
    OfflineMockTransport,
    RetryPolicy,
    SignalMandate,
    TransportResponse,
)
from jev_trading_lab.risk.contracts import SignalSide

_BILLING_TS = datetime_to_utc_us(datetime(2026, 6, 15, 16, 0, 0, tzinfo=UTC))
_BASE_ASOF = datetime_to_utc_us(datetime(2025, 3, 1, 21, 0, 0, tzinfo=UTC))


def _signal_json(
    request: LLMRequest,
    *,
    side: str = "BUY",
    symbol: str | None = None,
    asof_ts_us: int | None = None,
    strategy_id: str = "llm-swing",
) -> str:
    resolved_symbol = (
        symbol if symbol is not None else str(request.input_payload["symbol"])
    )
    payload: dict[str, object] = {
        "symbol": resolved_symbol,
        "side": side,
        "asof_ts_us": request.asof_ts_us if asof_ts_us is None else asof_ts_us,
        "strategy_id": strategy_id,
        "signal_id": f"sig-{request.cache_key[:12]}",
        "rationale": "Deterministic offline mock response",
    }
    if side != "HOLD":
        payload["target_notional_micros"] = 10_000_000
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _make_requests(
    count: int,
    *,
    budget: str = "research",
    estimated_cost_micros: int = 10_000,
) -> tuple[LLMRequest, ...]:
    requests: list[LLMRequest] = []
    for idx in range(count):
        requests.append(
            LLMRequest(
                model="mock-llm",
                model_version="v1",
                prompt="Emit strict JSON signal.",
                input_payload={"symbol": "SPY", "decision_seq": idx},
                asof_ts_us=_BASE_ASOF + idx * 86_400 * 1_000_000,
                budget=budget,  # type: ignore[arg-type]
                estimated_cost_micros=estimated_cost_micros,
            )
        )
    return tuple(requests)


# ---------------------------------------------------------------------------
# 1. Config defaults & fail-closed validation
# ---------------------------------------------------------------------------


def test_stability_config_defaults_and_validation() -> None:
    cfg = StabilityConfig()
    assert cfg.reruns == DEFAULT_STABILITY_RERUNS == 5
    assert cfg.min_decisions == DEFAULT_MIN_DECISIONS == 50
    assert cfg.agreement_threshold == DEFAULT_AGREEMENT_THRESHOLD == 0.80
    assert cfg.seed == 0

    for bad_reruns in (True, False, 5.0, "5"):
        with pytest.raises(TypeError):
            StabilityConfig(reruns=bad_reruns)  # type: ignore[arg-type]
    for bad_reruns_val in (-1, 0, 1, 2, 4):
        with pytest.raises(ValueError, match="reruns"):
            StabilityConfig(reruns=bad_reruns_val)

    for bad_min in (True, False, 50.0, "50"):
        with pytest.raises(TypeError):
            StabilityConfig(min_decisions=bad_min)  # type: ignore[arg-type]
    for bad_min_val in (-5, 0, 1, 49):
        with pytest.raises(ValueError, match="min_decisions"):
            StabilityConfig(min_decisions=bad_min_val)

    for bad_thresh_type in (True, False, "0.8"):
        with pytest.raises(TypeError):
            StabilityConfig(agreement_threshold=bad_thresh_type)  # type: ignore[arg-type]
    for bad_thresh_val in (-0.1, 0.0, 0.5, 0.79, 1.01, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError, match="agreement_threshold"):
            StabilityConfig(agreement_threshold=bad_thresh_val)

    for bad_seed in (True, False, 1.5, "7"):
        with pytest.raises(TypeError):
            StabilityConfig(seed=bad_seed)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="sample_size"):
        StabilityConfig(min_decisions=50, sample_size=49)

    # Tightening above frozen v1 defaults is allowed.
    tighter = StabilityConfig(
        reruns=7,
        min_decisions=60,
        agreement_threshold=0.90,
        seed=7,
        sample_size=75,
    )
    assert tighter.reruns == 7
    assert tighter.min_decisions == 60
    assert tighter.agreement_threshold == 0.90
    assert tighter.sample_size == 75


# ---------------------------------------------------------------------------
# 2. bypass_cache=True & budget="research" enforcement under shared $100/mo cap
# ---------------------------------------------------------------------------


def test_stability_enforces_bypass_cache_and_research_budget() -> None:
    # Provide requests mistakenly tagged budget="live" AND pre-populate cache
    # for every single decision: stability runner MUST bypass cache on every
    # rerun and bill 100% of spend strictly to "research" (never "live").
    requests = _make_requests(50, budget="live", estimated_cost_micros=5_000)
    cache = ReplayCache()
    for req in requests:
        cache.put(
            CachedResponse.from_raw(
                model=req.model,
                model_version=req.model_version,
                prompt_hash=req.prompt_hash,
                input_hash=req.input_hash,
                schema_version=req.schema_version,
                raw_output=_signal_json(req, side="SELL"),
                recorded_ts_us=_BILLING_TS,
                cost_micros=0,
            )
        )

    transport = OfflineMockTransport(
        responder=lambda req: TransportResponse(
            raw_output=_signal_json(req, side="BUY"),
            cost_micros=5_000,
            latency_seconds=0.01,
        ),
        is_free=False,
    )
    budget = LLMBudgetEnforcer(
        BudgetConfig(monthly_cap_micros=DEFAULT_MONTHLY_CAP_MICROS),
        billing_clock=lambda: _BILLING_TS,
    )
    client = LLMSignalClient(
        transport=transport,
        cache=cache,
        budget_enforcer=budget,
    )

    report = run_stability_check(client, requests, billing_ts_us=_BILLING_TS)

    assert report.passed is True
    assert report.reason == REASON_STABILITY_OK
    assert report.reruns == 5
    assert report.decisions_evaluated == 50
    assert report.agreed_decisions == 50
    assert report.agreement == Decimal(1)
    # 50 decisions * 5 uncached reruns = 250 transport calls (zero cache hits)
    assert transport.call_count == 250
    assert all(call.budget == "research" for call in transport.calls)
    # Every decision got "BUY" from transport, never the cached "SELL"
    assert all(dec.actions == ("BUY",) * 5 for dec in report.decisions)
    # Exact int microdollar billing to research only
    expected_cost = 250 * 5_000
    assert type(report.total_cost_micros) is int
    assert report.total_cost_micros == expected_cost
    snap = budget.snapshot(ts_us=_BILLING_TS)
    assert snap.live_spent_micros == 0
    assert snap.research_spent_micros == expected_cost
    assert snap.total_spent_micros == expected_cost


def test_stability_respects_shared_monthly_cap_and_fails_closed_on_exhaustion() -> None:
    # Shared $100/mo cap already has $99.90 spent in "live", leaving only
    # $0.10 (100_000 micros) for research stability reruns.
    requests = _make_requests(50, budget="research", estimated_cost_micros=30_000)
    transport = OfflineMockTransport(
        responder=lambda req: TransportResponse(
            raw_output=_signal_json(req, side="BUY"),
            cost_micros=30_000,
        ),
        is_free=False,
    )
    budget = LLMBudgetEnforcer(
        BudgetConfig(monthly_cap_micros=DEFAULT_MONTHLY_CAP_MICROS),
        billing_clock=lambda: _BILLING_TS,
    )
    budget.record_spend(
        budget="live",
        cost_micros=DEFAULT_MONTHLY_CAP_MICROS - 100_000,
        ts_us=_BILLING_TS,
    )
    client = LLMSignalClient(transport=transport, budget_enforcer=budget)

    report = run_stability_check(client, requests, billing_ts_us=_BILLING_TS)

    assert report.passed is False
    assert REASON_BUDGET_EXCEEDED in report.reason_codes
    assert report.budget_exceeded_count == 1
    # Only 3 calls of 30_000 micros fit in 100_000 micros; 4th call blocked pre-call!
    assert transport.call_count == 3
    assert report.total_cost_micros == 90_000
    assert report.decisions_evaluated == 1
    assert report.decisions[0].agreed is False
    assert report.decisions[0].outcomes == ("ok", "ok", "ok", "budget_exceeded")
    assert report.agreement == Decimal(0)
    assert budget.snapshot(ts_us=_BILLING_TS).research_spent_micros == 90_000


def test_stability_budget_exhausted_before_first_call_fails_closed() -> None:
    requests = _make_requests(50, budget="research", estimated_cost_micros=10_000)
    transport = OfflineMockTransport(
        responder=lambda req: TransportResponse(
            raw_output=_signal_json(req, side="BUY"),
            cost_micros=10_000,
        ),
        is_free=False,
    )
    budget = LLMBudgetEnforcer(
        BudgetConfig(monthly_cap_micros=5_000),
        billing_clock=lambda: _BILLING_TS,
    )
    client = LLMSignalClient(transport=transport, budget_enforcer=budget)

    report = run_stability_check(client, requests, billing_ts_us=_BILLING_TS)

    assert report.passed is False
    assert REASON_BUDGET_EXCEEDED in report.reason_codes
    assert report.budget_exceeded_count == 1
    assert transport.call_count == 0
    assert report.total_cost_micros == 0
    assert report.agreement == Decimal(0)


# ---------------------------------------------------------------------------
# 3. Minimum decisions, sampling determinism, stable vs flipping thresholds
# ---------------------------------------------------------------------------


def test_stability_rejects_fewer_than_min_decisions_without_transport_calls() -> None:
    requests = _make_requests(49, estimated_cost_micros=1_000)
    transport = OfflineMockTransport(
        responder=lambda req: TransportResponse(
            raw_output=_signal_json(req, side="BUY"),
            cost_micros=1_000,
        ),
        is_free=False,
    )
    client = LLMSignalClient(transport=transport)

    report = run_stability_check(client, requests, billing_ts_us=_BILLING_TS)

    assert report.passed is False
    assert report.reason == REASON_INSUFFICIENT_DECISIONS
    assert report.reason_codes == (REASON_INSUFFICIENT_DECISIONS,)
    assert report.decisions_provided == 49
    assert report.decisions_evaluated == 0
    assert report.agreement == Decimal(0)
    assert report.total_cost_micros == 0
    assert transport.call_count == 0


def test_stability_boundary_80_pct_passes_and_78_pct_fails() -> None:
    requests = _make_requests(50, estimated_cost_micros=0)

    def _make_client(num_flipping: int) -> LLMSignalClient:
        per_key_counts: dict[str, int] = {}

        def _respond(req: LLMRequest) -> TransportResponse:
            seq = int(req.input_payload["decision_seq"])  # type: ignore[arg-type]
            seen = per_key_counts.get(req.cache_key, 0)
            per_key_counts[req.cache_key] = seen + 1
            if seq < num_flipping and seen == 4:
                side = "SELL"
            else:
                side = "BUY"
            return TransportResponse(raw_output=_signal_json(req, side=side))

        return LLMSignalClient(
            transport=OfflineMockTransport(responder=_respond, is_free=True)
        )

    # 10 flipping out of 50 -> 40/50 = 0.80 == threshold -> PASS
    pass_report = run_stability_check(
        _make_client(10), requests, billing_ts_us=_BILLING_TS
    )
    assert pass_report.passed is True
    assert pass_report.reason == REASON_STABILITY_OK
    assert pass_report.agreed_decisions == 40
    assert pass_report.agreement == Decimal("0.8")

    # 11 flipping out of 50 -> 39/50 = 0.78 < 0.80 -> FAIL
    fail_report = run_stability_check(
        _make_client(11), requests, billing_ts_us=_BILLING_TS
    )
    assert fail_report.passed is False
    assert fail_report.reason == REASON_AGREEMENT_BELOW_THRESHOLD
    assert fail_report.reason_codes == (REASON_AGREEMENT_BELOW_THRESHOLD,)
    assert fail_report.agreed_decisions == 39
    assert fail_report.agreement == Decimal("0.78")


def test_stability_deterministic_seeded_sampling_when_more_than_min_decisions() -> None:
    requests = _make_requests(120, estimated_cost_micros=0)

    def _run_with_seed(seed: int) -> tuple[tuple[int, ...], str]:
        transport = OfflineMockTransport(
            responder=lambda req: TransportResponse(
                raw_output=_signal_json(req, side="HOLD")
            ),
            is_free=True,
        )
        client = LLMSignalClient(transport=transport)
        report = run_stability_check(
            client,
            requests,
            config=StabilityConfig(reruns=5, min_decisions=50, seed=seed),
            billing_ts_us=_BILLING_TS,
        )
        assert report.passed is True
        assert report.decisions_provided == 120
        assert report.decisions_evaluated == 50
        assert transport.call_count == 250
        indices = tuple(dec.decision_index for dec in report.decisions)
        return indices, report.canonical_hash()

    idx_a1, hash_a1 = _run_with_seed(42)
    idx_a2, hash_a2 = _run_with_seed(42)
    idx_b, hash_b = _run_with_seed(99)

    assert idx_a1 == idx_a2
    assert hash_a1 == hash_a2
    assert idx_a1 != idx_b
    assert hash_a1 != hash_b


def test_stability_rejects_duplicate_cache_keys_fail_closed() -> None:
    # 50 copies of the exact same request must NOT pass G6 with agreement=1.0.
    single = _make_requests(1, estimated_cost_micros=0)[0]
    transport = OfflineMockTransport(
        responder=lambda req: TransportResponse(
            raw_output=_signal_json(req, side="BUY")
        ),
        is_free=True,
    )
    client = LLMSignalClient(transport=transport)

    with pytest.raises(ValueError, match="duplicate decision cache_key"):
        run_stability_check(client, [single] * 50, billing_ts_us=_BILLING_TS)
    assert transport.call_count == 0

    # 49 distinct + 1 duplicate also fails closed before any transport call.
    distinct_49 = _make_requests(49, estimated_cost_micros=0)
    with pytest.raises(ValueError, match="duplicate decision cache_key"):
        run_stability_check(
            client,
            (*distinct_49, distinct_49[0]),
            billing_ts_us=_BILLING_TS,
        )
    assert transport.call_count == 0

    # Even when len(decisions) > min_decisions, duplicates anywhere in input fail.
    distinct_60 = _make_requests(60, estimated_cost_micros=0)
    with pytest.raises(ValueError, match="duplicate decision cache_key"):
        run_stability_check(
            client,
            (*distinct_60, distinct_60[17]),
            billing_ts_us=_BILLING_TS,
        )
    assert transport.call_count == 0


# ---------------------------------------------------------------------------
# 4. invalid_json, out_of_mandate, rate_limited, error breakdown & fail-closed
# ---------------------------------------------------------------------------


def test_stability_invalid_json_never_counts_as_agreement() -> None:
    # Adversarial check: if all 5 reruns produce invalid_json, agreement MUST
    # be 0 (never falsely treated as 100% matching!).
    requests = _make_requests(50, estimated_cost_micros=0)
    transport = OfflineMockTransport(
        responder=lambda _req: TransportResponse(raw_output="{not valid json"),
        is_free=True,
    )
    client = LLMSignalClient(transport=transport)

    report = run_stability_check(client, requests, billing_ts_us=_BILLING_TS)

    assert report.passed is False
    assert report.reason == REASON_AGREEMENT_BELOW_THRESHOLD
    assert report.agreement == Decimal(0)
    assert report.agreed_decisions == 0
    assert report.ok_count == 0
    assert report.invalid_json_count == 250
    assert report.non_ok_count == 250
    assert all(dec.agreed is False for dec in report.decisions)
    assert all(dec.dominant_action is None for dec in report.decisions)
    assert all(dec.agreement_fraction == Decimal(0) for dec in report.decisions)


def test_stability_outcome_breakdown_across_non_ok_classes() -> None:
    # 50 decisions (v1 defaults: min_decisions=50, reruns=5) with 11 failing:
    #   1..3:  4 ok BUY + 1 invalid_json (3)
    #   4..6:  4 ok BUY + 1 out_of_mandate (forbidden symbol TSLA) (3)
    #   7..9:  4 ok BUY + 1 rate_limited (3)
    #   10..11: 4 ok BUY + 1 transport error (2)
    #   0, 12..49: 5 ok unanimous BUY (39/50 = 0.78 < 0.80 -> fail-closed)
    requests = _make_requests(50, estimated_cost_micros=0)
    counts: dict[int, int] = {}

    def _responder(req: LLMRequest) -> TransportResponse:
        seq = int(req.input_payload["decision_seq"])  # type: ignore[arg-type]
        turn = counts.get(seq, 0)
        counts[seq] = turn + 1
        if 1 <= seq <= 3 and turn == 4:
            return TransportResponse(raw_output="not-json")
        if 4 <= seq <= 6 and turn == 4:
            return TransportResponse(
                raw_output=_signal_json(req, side="BUY", symbol="TSLA")
            )
        if 7 <= seq <= 9 and turn == 4:
            raise LLMRateLimitError("429")
        if 10 <= seq <= 11 and turn == 4:
            raise LLMTransportError("backend down")
        return TransportResponse(raw_output=_signal_json(req, side="BUY"))

    client = LLMSignalClient(
        transport=OfflineMockTransport(responder=_responder, is_free=True),
        retry_policy=RetryPolicy(max_retries=0),
        mandate=SignalMandate(
            allowed_symbols=frozenset({"SPY"}),
            allowed_sides=frozenset({SignalSide.BUY, SignalSide.HOLD}),
        ),
    )

    report = run_stability_check(
        client,
        requests,
        config=StabilityConfig(),
        billing_ts_us=_BILLING_TS,
    )

    assert report.passed is False
    assert report.reason == REASON_AGREEMENT_BELOW_THRESHOLD
    assert report.decisions_evaluated == 50
    assert report.agreed_decisions == 39
    assert report.agreement == Decimal("0.78")
    assert report.ok_count == 239
    assert report.invalid_json_count == 3
    assert report.out_of_mandate_count == 3
    assert report.rate_limited_count == 3
    assert report.error_count == 2
    assert report.budget_exceeded_count == 0
    assert report.non_ok_count == 11

    assert report.decisions[0].agreed is True
    assert report.decisions[1].invalid_json_count == 1
    assert report.decisions[1].outcomes == ("ok", "ok", "ok", "ok", "invalid_json")
    assert report.decisions[4].out_of_mandate_count == 1
    assert report.decisions[4].outcomes == ("ok", "ok", "ok", "ok", "out_of_mandate")
    assert report.decisions[7].rate_limited_count == 1
    assert report.decisions[7].outcomes == ("ok", "ok", "ok", "ok", "rate_limited")
    assert report.decisions[10].error_count == 1
    assert report.decisions[10].outcomes == ("ok", "ok", "ok", "ok", "error")

    with pytest.raises(FrozenInstanceError):
        report.passed = True  # type: ignore[misc]
