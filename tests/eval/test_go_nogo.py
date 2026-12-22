"""Unit and adversarial tests for P3-6 Go/No-Go evaluator and atomic gate reports."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.eval import (
    DEFAULT_BOOTSTRAP_RESAMPLES,
    DEFAULT_G1_MIN_EXCESS_CI95_LOW,
    DEFAULT_G2_MIN_DSR,
    DEFAULT_G4_MAX_DRAWDOWN,
    DEFAULT_G6_MIN_AGREEMENT,
    DEFAULT_G6_MIN_DECISIONS,
    DEFAULT_G6_MIN_RERUNS,
    DEFAULT_MIN_BLOCK_LENGTH,
    THRESHOLDS_VERSION,
    BaselinePerformance,
    CutoffGuardConfig,
    DecisionStabilityResult,
    EvalRunnerConfig,
    GoNoGoConfig,
    GoNoGoInput,
    InMemoryTrialRegistry,
    StabilityReport,
    WalkForwardConfig,
    build_go_nogo_input_from_eval_result,
    compute_excess_return_ci95_low,
    compute_llm_invalid_json_rate,
    count_experiment_dsr_trials,
    evaluate_cutoff_guard,
    evaluate_go_nogo,
    extract_llm_call_counts_from_exporter,
    generate_offline_eval_bars,
    politis_white_block_length,
    run_evaluation,
    verify_summary_t6_conservation,
)
from jev_trading_lab.exporter import MetricsExporter
from jev_trading_lab.gate_report import (
    GateReportError,
    publish_go_nogo_reports,
    render_go_nogo_markdown,
    run_go_nogo_gate_report,
    write_go_nogo_json_atomic,
    write_go_nogo_markdown_atomic,
)
from jev_trading_lab.ledger import ClosedTrade, EndOfRunSummary
from jev_trading_lab.mlflow_params import MlflowParams
from jev_trading_lab.trial_registry import trial_row_hash

_FIXED_NOW = datetime(2026, 12, 14, 23, 59, 1, tzinfo=UTC)
_GENERATED_AT = "2026-12-14T23:59:01Z"
_CUTOFF = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)


def _clock() -> datetime:
    return _FIXED_NOW


def _make_daily_returns(
    count: int = 60,
    *,
    base: Decimal = Decimal("0.0020"),
    wiggle: Decimal = Decimal("0.0005"),
) -> tuple[Decimal, ...]:
    return tuple(base + (wiggle if i % 2 == 0 else -wiggle) for i in range(count))


def _make_trade(
    trade_id: str,
    entry_dt: datetime,
    exit_dt: datetime,
    *,
    realized_pnl_micros: int = 50_000,
) -> ClosedTrade:
    fees = 1_000
    return ClosedTrade(
        trade_id=trade_id,
        instrument_id="SPY",
        entry_ts=datetime_to_utc_us(entry_dt),
        exit_ts=datetime_to_utc_us(exit_dt),
        qty_units=1_000_000,
        entry_cost_micros=100_000_000,
        entry_gross_cost_micros=100_000_000,
        exit_proceeds_micros=100_000_000 + realized_pnl_micros + fees,
        fees_micros=fees,
        realized_pnl_micros=realized_pnl_micros,
        gross_realized_pnl_micros=realized_pnl_micros + fees,
        bars_held=2,
        exit_reason="signal",
    )


def _make_trades(
    count: int,
    start_dt: datetime,
    *,
    prefix: str = "t",
    step_hours: int = 24,
    realized_pnl_micros: int = 50_000,
) -> tuple[ClosedTrade, ...]:
    return tuple(
        _make_trade(
            f"{prefix}-{i}",
            start_dt + timedelta(hours=i * step_hours),
            start_dt + timedelta(hours=i * step_hours + 4),
            realized_pnl_micros=realized_pnl_micros,
        )
        for i in range(count)
    )


def _make_mlflow_params(*, is_llm: bool) -> dict[str, str]:
    params: dict[str, str] = {
        "strategy_id": "llm-swing" if is_llm else "mom-swing",
        "strategy_version": "1",
        "git_commit": "92e65e0a5ab818118314d03bd5b3382b994a3acc",
        "data_snapshot_hash": "a" * 64,
        "model_name": "mock-llm" if is_llm else "none",
        "model_version": "v1" if is_llm else "0",
        "prompt_hash": "b" * 64 if is_llm else "none",
        "cost_model_version": "v1",
        "thresholds_version": "v1",
        "window_start": "2025-01-02" if is_llm else "2021-12-01",
        "window_end": "2026-03-01" if is_llm else "2024-03-01",
        "seed": "7",
    }
    if is_llm:
        params["model_cutoff_date"] = "2025-01-01"
    return params


def _make_stability_report(
    *,
    decisions_evaluated: int = 50,
    agreed_decisions: int = 45,
    reruns: int = 5,
    invalid_json_count: int = 0,
    duplicate_keys: bool = False,
) -> StabilityReport:
    decisions: list[DecisionStabilityResult] = []
    ok_total = 0
    for idx in range(decisions_evaluated):
        agreed = idx < agreed_decisions
        actions: tuple[str | None, ...] = (
            tuple("BUY" for _ in range(reruns))
            if agreed
            else ("BUY", "SELL") + tuple("BUY" for _ in range(max(0, reruns - 2)))
        )
        outcomes = tuple("ok" for _ in range(reruns))
        ok_total += reruns
        cache_key = "dup-key" if (duplicate_keys and idx < 2) else f"key-{idx}"
        decisions.append(
            DecisionStabilityResult(
                decision_index=idx,
                cache_key=cache_key,
                asof_ts_us=1_740_000_000_000_000 + idx * 86_400_000_000,
                actions=actions,
                outcomes=outcomes,  # type: ignore[arg-type]
                agreed=agreed,
                dominant_action="BUY",
                agreement_fraction=(
                    Decimal(1) if agreed else Decimal(reruns - 1) / Decimal(reruns)
                ),
                cost_micros=10_000,
                ok_count=reruns,
                invalid_json_count=0,
                out_of_mandate_count=0,
                budget_exceeded_count=0,
                rate_limited_count=0,
                error_count=0,
            )
        )
    agreement = (
        Decimal(agreed_decisions) / Decimal(decisions_evaluated)
        if decisions_evaluated > 0
        else Decimal(0)
    )
    passed = reruns >= 5 and decisions_evaluated >= 50 and agreement >= Decimal("0.80")
    return StabilityReport(
        passed=passed,
        reason="ok" if passed else "failed",
        reason_codes=() if passed else ("failed",),
        agreement=agreement,
        threshold=0.80,
        reruns=reruns,
        min_decisions=50,
        decisions_provided=decisions_evaluated,
        decisions_evaluated=decisions_evaluated,
        agreed_decisions=agreed_decisions,
        seed=0,
        total_cost_micros=decisions_evaluated * 10_000,
        ok_count=ok_total - invalid_json_count,
        invalid_json_count=invalid_json_count,
        out_of_mandate_count=0,
        budget_exceeded_count=0,
        rate_limited_count=0,
        error_count=0,
        non_ok_count=invalid_json_count,
        decisions=tuple(decisions),
    )


def _make_trial_row(
    *,
    experiment_id: str = "exp-1",
    trial_key: str = "cand-1",
    kind: str = "llm_eval",
    role: str = "candidate",
) -> dict[str, object]:
    return {
        "experiment_id": experiment_id,
        "trial_key": trial_key,
        "kind": kind,
        "role": role,
    }


def _make_conserved_summary(*, valid: bool = True) -> EndOfRunSummary:
    initial_cash = 100_000_000_000
    realized = 5_000_000_000
    fees = 250_000_000
    llm_cost = 100_000_000
    equity = initial_cash + realized - llm_cost
    bad_offset = 0 if valid else 1
    return EndOfRunSummary(
        asof_ts=1_750_000_000_000_000,
        event_seq=10,
        initial_cash_micros=initial_cash,
        cash_micros=equity + bad_offset,
        positions_value_micros=0,
        equity_micros=equity + bad_offset,
        realized_pnl_micros=realized,
        unrealized_pnl_micros=0,
        gross_realized_pnl_micros=realized + fees,
        gross_unrealized_pnl_micros=0,
        fees_total_micros=fees,
        slippage_total_micros=50_000_000,
        llm_cost_total_micros=llm_cost,
        closed_trades=100,
        open_positions=(),
        last_mark_micros={},
        state_hash="c" * 64,
        dividends_total_micros=0,
    )


def _make_passing_llm_input() -> GoNoGoInput:
    cand_returns = _make_daily_returns(
        60, base=Decimal("0.0040"), wiggle=Decimal("0.0004")
    )
    baselines = {
        "buy_and_hold": BaselinePerformance(
            name="buy_and_hold",
            daily_returns=_make_daily_returns(
                60, base=Decimal("0.0008"), wiggle=Decimal("0.0003")
            ),
            max_drawdown=Decimal("0.18"),
        ),
        "simple_momentum": BaselinePerformance(
            name="simple_momentum",
            daily_returns=_make_daily_returns(
                60, base=Decimal("0.0006"), wiggle=Decimal("0.0003")
            ),
            max_drawdown=Decimal("0.16"),
        ),
        "seeded_random": BaselinePerformance(
            name="seeded_random",
            daily_returns=_make_daily_returns(
                60, base=Decimal("0.0001"), wiggle=Decimal("0.0003")
            ),
            max_drawdown=Decimal("0.19"),
        ),
    }
    post_trades = _make_trades(100, datetime(2025, 1, 5, 14, 0, tzinfo=UTC))
    cutoff_result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2025, 1, 2, 0, 0, tzinfo=UTC),
        window_end=datetime(2026, 2, 1, 0, 0, tzinfo=UTC),
        trades=post_trades,
        model_cutoff_date=_CUTOFF,
    )
    return GoNoGoInput(
        experiment_id="exp-llm-1",
        strategy_id="llm-swing",
        is_llm=True,
        mlflow_params=_make_mlflow_params(is_llm=True),
        candidate_daily_returns=cand_returns,
        candidate_max_drawdown=Decimal("0.12"),
        candidate_summary=_make_conserved_summary(valid=True),
        candidate_trial_key="cand-llm-1",
        baselines=baselines,
        trial_registry_rows=(
            _make_trial_row(
                experiment_id="exp-llm-1",
                trial_key="cand-llm-1",
                kind="llm_eval",
                role="candidate",
            ),
            _make_trial_row(
                experiment_id="exp-llm-1",
                trial_key="base-bh",
                kind="backtest",
                role="baseline",
            ),
        ),
        cutoff_result=cutoff_result,
        risk_invariants_passed=True,
        conservation_verified=True,
        stability_report=_make_stability_report(
            decisions_evaluated=50, agreed_decisions=45
        ),
        llm_call_counts={"ok": 245, "invalid_json": 5},
    )


def _make_passing_non_llm_input() -> GoNoGoInput:
    cand_returns = _make_daily_returns(
        60, base=Decimal("0.0040"), wiggle=Decimal("0.0004")
    )
    baselines = {
        "buy_and_hold": BaselinePerformance(
            name="buy_and_hold",
            daily_returns=_make_daily_returns(
                60, base=Decimal("0.0008"), wiggle=Decimal("0.0003")
            ),
            max_drawdown=Decimal("0.18"),
        ),
        "simple_momentum": BaselinePerformance(
            name="simple_momentum",
            daily_returns=_make_daily_returns(
                60, base=Decimal("0.0006"), wiggle=Decimal("0.0003")
            ),
            max_drawdown=Decimal("0.16"),
        ),
        "seeded_random": BaselinePerformance(
            name="seeded_random",
            daily_returns=_make_daily_returns(
                60, base=Decimal("0.0001"), wiggle=Decimal("0.0003")
            ),
            max_drawdown=Decimal("0.19"),
        ),
    }
    trades = _make_trades(100, datetime(2022, 1, 10, 14, 0, tzinfo=UTC))
    cutoff_result = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2021, 12, 1, 0, 0, tzinfo=UTC),
        window_end=datetime(2024, 3, 1, 0, 0, tzinfo=UTC),
        trades=trades,
        model_cutoff_date=None,
    )
    return GoNoGoInput(
        experiment_id="exp-non-llm-1",
        strategy_id="mom-swing",
        is_llm=False,
        mlflow_params=_make_mlflow_params(is_llm=False),
        candidate_daily_returns=cand_returns,
        candidate_max_drawdown=Decimal("0.12"),
        candidate_summary=_make_conserved_summary(valid=True),
        candidate_trial_key="cand-bt-1",
        baselines=baselines,
        trial_registry_rows=(
            _make_trial_row(
                experiment_id="exp-non-llm-1",
                trial_key="cand-bt-1",
                kind="backtest",
                role="candidate",
            ),
        ),
        cutoff_result=cutoff_result,
        risk_invariants_passed=True,
        conservation_verified=True,
    )


def _write_rules(directory: Path, alerts: list[tuple[str, str]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["groups:", "  - name: fixture", "    rules:"]
    for name, duration in alerts:
        lines.extend(
            [
                f"      - alert: {name}",
                "        expr: up == 1",
                f"        for: {duration}",
            ]
        )
    (directory / "fixture.yml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _prom_client(
    *,
    alerts: list[dict[str, object]],
    rule_names: list[str],
    start_time: str = "2026-12-14T22:59:01Z",
    fail_with: Exception | None = None,
) -> Callable[[str, float], tuple[int, bytes]]:
    def _client(url: str, timeout: float) -> tuple[int, bytes]:
        if fail_with is not None:
            raise fail_with
        if url.endswith("/api/v1/alerts"):
            return (
                200,
                json.dumps({"status": "success", "data": {"alerts": alerts}}).encode(),
            )
        if url.endswith("/api/v1/rules"):
            rules = [
                {
                    "name": name,
                    "type": "alerting",
                    "health": "ok",
                    "lastEvaluation": _GENERATED_AT,
                    "query": "up == 1",
                    "state": "inactive",
                    "duration": 60.0,
                }
                for name in rule_names
            ]
            payload = {
                "status": "success",
                "data": {
                    "groups": [{"name": "fixture", "interval": 15, "rules": rules}]
                },
            }
            return 200, json.dumps(payload).encode()
        if url.endswith("/api/v1/status/runtimeinfo"):
            return (
                200,
                json.dumps(
                    {"status": "success", "data": {"startTime": start_time}}
                ).encode(),
            )
        return 404, b"missing"

    return _client


# ---------------------------------------------------------------------------
# 1. Frozen v1 threshold floor enforcement
# ---------------------------------------------------------------------------


def test_go_nogo_config_frozen_v1_defaults_and_tightening() -> None:
    cfg = GoNoGoConfig()
    assert cfg.thresholds_version == THRESHOLDS_VERSION == "v1"
    assert (
        cfg.min_excess_return_ci95_low == DEFAULT_G1_MIN_EXCESS_CI95_LOW == Decimal("0")
    )
    assert cfg.bootstrap_resamples == DEFAULT_BOOTSTRAP_RESAMPLES == 10_000
    assert cfg.min_block_length == DEFAULT_MIN_BLOCK_LENGTH == 5
    assert cfg.min_dsr == DEFAULT_G2_MIN_DSR == Decimal("0.95")
    assert cfg.max_drawdown == DEFAULT_G4_MAX_DRAWDOWN == Decimal("0.20")
    assert cfg.g6_min_reruns == DEFAULT_G6_MIN_RERUNS == 5
    assert cfg.g6_min_decisions == DEFAULT_G6_MIN_DECISIONS == 50
    assert cfg.g6_min_agreement == DEFAULT_G6_MIN_AGREEMENT == Decimal("0.80")
    assert cfg.canonical_hash() == GoNoGoConfig().canonical_hash()

    # Tightening above v1 floors / below v1 ceiling is allowed.
    tightened = GoNoGoConfig(
        min_excess_return_ci95_low=Decimal("0.01"),
        bootstrap_resamples=12_000,
        min_block_length=8,
        bootstrap_seed=42,
        bootstrap_method="circular",
        min_dsr=Decimal("0.98"),
        cutoff_config=CutoffGuardConfig(
            llm_min_post_cutoff_trades=120,
            llm_min_post_cutoff_months=14,
            baseline_min_trades=150,
            baseline_min_years=3,
        ),
        max_drawdown=Decimal("0.15"),
        g6_min_reruns=7,
        g6_min_decisions=60,
        g6_min_agreement=Decimal("0.85"),
    )
    assert tightened.max_drawdown == Decimal("0.15")
    assert tightened.min_dsr == Decimal("0.98")


@pytest.mark.parametrize(
    "kwargs",
    (
        {"thresholds_version": "v2"},
        {"thresholds_version": ""},
        {"min_excess_return_ci95_low": Decimal("-0.0001")},
        {"bootstrap_resamples": 9_999},
        {"min_block_length": 4},
        {"bootstrap_method": "moving"},
        {"min_dsr": Decimal("0.9499")},
        {"min_dsr": Decimal("1.01")},
        {"max_drawdown": Decimal("0.2001")},
        {"max_drawdown": Decimal("-0.01")},
        {"g6_min_reruns": 4},
        {"g6_min_decisions": 49},
        {"g6_min_agreement": Decimal("0.7999")},
        {"g6_min_agreement": Decimal("1.01")},
    ),
)
def test_go_nogo_config_rejects_weakening_below_v1_floors(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        GoNoGoConfig(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    (
        {"bootstrap_resamples": True},
        {"min_block_length": False},
        {"bootstrap_seed": True},
        {"g6_min_reruns": True},
        {"g6_min_decisions": False},
        {"min_dsr": True},
        {"max_drawdown": False},
        {"g6_min_agreement": True},
        {"min_excess_return_ci95_low": False},
    ),
)
def test_go_nogo_config_rejects_bool_where_int_or_number_expected(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(TypeError):
        GoNoGoConfig(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Full GO scenarios (LLM + Non-LLM) & deterministic structure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ("stationary", "circular"))
def test_llm_candidate_full_go_both_bootstrap_methods(method: str) -> None:
    data = _make_passing_llm_input()
    cfg = GoNoGoConfig(bootstrap_method=method)  # type: ignore[arg-type]
    result = evaluate_go_nogo(data, config=cfg)

    assert result.verdict == "GO"
    assert result.passed is True
    assert result.valid is True
    assert result.run_status == "valid"
    assert result.thresholds_version == "v1"
    assert result.failing_gates == ()
    assert result.failing_reasons == ()
    assert result.llm_invalid_json_rate == Decimal("5") / Decimal("250")
    assert tuple(g.gate for g in result.gates) == ("G1", "G2", "G3", "G4", "G5", "G6")
    for gate in result.gates:
        as_dict = gate.to_dict()
        assert {
            "gate",
            "passed",
            "observed",
            "threshold",
            "reason",
            "thresholds_version",
        } <= set(as_dict)
        assert gate.thresholds_version == "v1"
        assert gate.passed is True

    assert result.gate_map["G3"].applicable is False
    assert result.gate_map["G5"].applicable is True
    assert result.gate_map["G6"].applicable is True
    assert (
        result.canonical_hash() == evaluate_go_nogo(data, config=cfg).canonical_hash()
    )


def test_non_llm_candidate_full_go_marks_g5_g6_not_applicable() -> None:
    data = _make_passing_non_llm_input()
    result = evaluate_go_nogo(data)

    assert result.verdict == "GO"
    assert result.passed is True
    assert result.valid is True
    assert result.llm_invalid_json_rate is None
    assert result.gate_map["G3"].applicable is True
    assert result.gate_map["G3"].passed is True
    assert result.gate_map["G5"].applicable is False
    assert result.gate_map["G5"].passed is True
    assert result.gate_map["G5"].reason == "not_applicable_non_llm"
    assert result.gate_map["G6"].applicable is False
    assert result.gate_map["G6"].passed is True
    assert result.gate_map["G6"].reason == "not_applicable_non_llm"


# ---------------------------------------------------------------------------
# 3. G1 boundary & Politis-White / Politis-Romano bootstrap tests
# ---------------------------------------------------------------------------


def test_g1_exact_zero_ci95_low_flips_go_to_no_go() -> None:
    base = _make_passing_llm_input()
    # Identical daily returns vs Buy & Hold yield exact excess_return_ci95_low == 0.
    equal_baselines = dict(base.baselines)
    equal_baselines["buy_and_hold"] = BaselinePerformance(
        name="buy_and_hold",
        daily_returns=tuple(base.candidate_daily_returns),
        max_drawdown=Decimal("0.18"),
    )
    res = evaluate_go_nogo(replace(base, baselines=equal_baselines))
    assert res.verdict == "NO_GO"
    assert res.failing_gates == ("G1",)
    g1 = res.gate_map["G1"]
    assert g1.passed is False
    assert g1.observed["excess_return_ci95_low"] == Decimal("0")
    assert "failed_vs_buy_and_hold" in g1.reason


def test_g1_fails_when_candidate_loses_to_single_baseline() -> None:
    base = _make_passing_llm_input()
    baselines = dict(base.baselines)
    baselines["simple_momentum"] = BaselinePerformance(
        name="simple_momentum",
        daily_returns=_make_daily_returns(
            60, base=Decimal("0.0050"), wiggle=Decimal("0.0002")
        ),
        max_drawdown=Decimal("0.15"),
    )
    res = evaluate_go_nogo(replace(base, baselines=baselines))
    assert res.verdict == "NO_GO"
    assert res.failing_gates == ("G1",)
    assert "failed_vs_simple_momentum" in res.gate_map["G1"].reason


def test_g1_fails_closed_on_missing_baseline_or_unbilled_live_llm_cost() -> None:
    base = _make_passing_llm_input()
    partial_baselines = {
        k: v for k, v in base.baselines.items() if k != "seeded_random"
    }
    res_missing = evaluate_go_nogo(replace(base, baselines=partial_baselines))
    assert res_missing.verdict == "NO_GO"
    assert res_missing.failing_gates == ("G1",)
    assert "missing_baselines:seeded_random" in res_missing.gate_map["G1"].reason

    res_cost = evaluate_go_nogo(replace(base, live_llm_cost_included=False))
    assert res_cost.verdict == "NO_GO"
    assert res_cost.failing_gates == ("G1",)
    assert res_cost.gate_map["G1"].reason == "live_llm_cost_not_included"


def test_politis_white_block_length_floor_and_autocorrelation() -> None:
    constant = [Decimal("0.001")] * 60
    assert politis_white_block_length(constant, min_block_length=5) == 5

    # Strongly autocorrelated AR(1) series (phi=0.85) yields block length > 5.
    ar1: list[Decimal] = []
    val = 0.01
    for i in range(250):
        shock = 0.002 if (i % 7) < 3 else -0.002
        val = 0.85 * val + shock
        ar1.append(Decimal(f"{val:.8f}"))
    estimated = politis_white_block_length(ar1, min_block_length=5)
    assert estimated > 5

    # Circular mode delegates directly to metrics.excess_return_ci95_low.
    ci_circular = compute_excess_return_ci95_low(
        ar1[:40],
        block_length=5,
        resamples=200,
        seed=11,
        method="circular",
    )
    assert ci_circular == lab_metrics.excess_return_ci95_low(
        ar1[:40],
        block_length=5,
        resamples=200,
        seed=11,
    )

    with pytest.raises(ValueError, match="floor"):
        politis_white_block_length(constant, min_block_length=4)


# ---------------------------------------------------------------------------
# 4. G2 Deflated Sharpe Ratio & Q2 trial_registry counting
# ---------------------------------------------------------------------------


def test_g2_dsr_below_0_95_flips_go_to_no_go() -> None:
    base = _make_passing_llm_input()
    # Add 50 candidate trials with positive cross-trial SR variance so DSR drops < 0.95.
    many_trials = tuple(
        _make_trial_row(
            experiment_id="exp-llm-1",
            trial_key=f"cand-llm-{i}",
            kind="llm_eval",
            role="candidate",
        )
        for i in range(1, 51)
    )
    # Positive G1 CI95 low (> 0), modest daily Sharpe so DSR < 0.95 under N=50.
    noisy_cand = tuple(
        Decimal("0.0030") if i % 2 == 0 else Decimal("0.0005") for i in range(60)
    )
    low_baselines = {
        name: BaselinePerformance(
            name=name,
            daily_returns=tuple(Decimal("0.0000") for _ in range(60)),
            max_drawdown=Decimal("0.18"),
        )
        for name in ("buy_and_hold", "simple_momentum", "seeded_random")
    }
    res_single = evaluate_go_nogo(
        replace(
            base,
            candidate_daily_returns=noisy_cand,
            baselines=low_baselines,
        )
    )
    assert res_single.verdict == "GO"

    res_many = evaluate_go_nogo(
        replace(
            base,
            candidate_daily_returns=noisy_cand,
            baselines=low_baselines,
            trial_registry_rows=many_trials,
            trial_sr_variance=Decimal("1.0"),
        )
    )
    assert res_many.verdict == "NO_GO"
    assert res_many.failing_gates == ("G2",)
    g2 = res_many.gate_map["G2"]
    assert g2.passed is False
    assert g2.observed["n_trials"] == 50
    dsr_obs = g2.observed["deflated_sharpe"]
    assert isinstance(dsr_obs, Decimal) and dsr_obs < Decimal("0.95")


def test_g2_q2_trial_count_excludes_baseline_and_pm_forecast_and_includes_failed() -> (
    None
):
    rows = (
        # Two folds sharing the same candidate trial_key -> counts once.
        _make_trial_row(
            experiment_id="exp-q2",
            trial_key="cand-1",
            kind="llm_eval",
            role="candidate",
        ),
        _make_trial_row(
            experiment_id="exp-q2",
            trial_key="cand-1",
            kind="llm_eval",
            role="candidate",
        ),
        # Failed / discarded candidate backtest -> MUST be included in N.
        {
            **_make_trial_row(
                experiment_id="exp-q2",
                trial_key="cand-failed",
                kind="backtest",
                role="candidate",
            ),
            "status": "failed",
        },
        # Baselines -> MUST be excluded per Q2.
        _make_trial_row(
            experiment_id="exp-q2",
            trial_key="base-bh",
            kind="backtest",
            role="baseline",
        ),
        _make_trial_row(
            experiment_id="exp-q2",
            trial_key="base-mom",
            kind="backtest",
            role="baseline",
        ),
        # Polymarket forecast -> MUST be excluded per Q2.
        _make_trial_row(
            experiment_id="exp-q2",
            trial_key="pm-1",
            kind="pm_forecast",
            role="candidate",
        ),
        # Different experiment -> MUST be excluded.
        _make_trial_row(
            experiment_id="exp-other",
            trial_key="cand-other",
            kind="llm_eval",
            role="candidate",
        ),
    )
    n_trials, keys = count_experiment_dsr_trials(rows, experiment_id="exp-q2")
    assert n_trials == 2
    assert keys == frozenset({"cand-1", "cand-failed"})


def test_g2_fail_closed_on_incomplete_registry_missing_variance_or_broken_chain() -> (
    None
):
    base = _make_passing_llm_input()

    # Empty registry -> N == 0 -> NO_GO.
    res_empty = evaluate_go_nogo(replace(base, trial_registry_rows=()))
    assert res_empty.verdict == "NO_GO"
    assert res_empty.failing_gates == ("G2",)
    assert res_empty.gate_map["G2"].reason == "incomplete_trial_registry_n_lt_1"

    # Only baseline and pm_forecast rows -> N == 0 -> NO_GO.
    res_only_excluded = evaluate_go_nogo(
        replace(
            base,
            trial_registry_rows=(
                _make_trial_row(
                    experiment_id="exp-llm-1",
                    trial_key="b1",
                    kind="backtest",
                    role="baseline",
                ),
                _make_trial_row(
                    experiment_id="exp-llm-1",
                    trial_key="pm1",
                    kind="pm_forecast",
                    role="candidate",
                ),
            ),
        )
    )
    assert res_only_excluded.verdict == "NO_GO"
    assert res_only_excluded.failing_gates == ("G2",)

    # Candidate trial key missing from registry -> NO_GO.
    res_unregistered = evaluate_go_nogo(
        replace(base, candidate_trial_key="not-in-registry")
    )
    assert res_unregistered.verdict == "NO_GO"
    assert res_unregistered.gate_map["G2"].reason == "candidate_trial_not_registered"

    # N > 1 without trial_sr_variance or candidate_trial_sharpes -> fail-closed NO_GO.
    two_trials = (
        _make_trial_row(
            experiment_id="exp-llm-1",
            trial_key="cand-llm-1",
            kind="llm_eval",
            role="candidate",
        ),
        _make_trial_row(
            experiment_id="exp-llm-1",
            trial_key="cand-llm-2",
            kind="llm_eval",
            role="candidate",
        ),
    )
    res_no_var = evaluate_go_nogo(replace(base, trial_registry_rows=two_trials))
    assert res_no_var.verdict == "NO_GO"
    assert res_no_var.gate_map["G2"].reason == "missing_trial_sr_variance"

    # Providing candidate_trial_sharpes computes variance and evaluates DSR cleanly.
    res_with_sharpes = evaluate_go_nogo(
        replace(
            base,
            trial_registry_rows=two_trials,
            candidate_trial_sharpes=(Decimal("0.30"), Decimal("0.28")),
        )
    )
    assert res_with_sharpes.verdict == "GO"

    # Sharpe vector length must equal Q2 N; a short vector cannot deflate DSR.
    res_len = evaluate_go_nogo(
        replace(
            base,
            trial_registry_rows=two_trials,
            candidate_trial_sharpes=(Decimal("0.30"),),
        )
    )
    assert res_len.verdict == "NO_GO"
    assert res_len.failing_gates == ("G2",)
    assert res_len.gate_map["G2"].reason == "candidate_trial_sharpes_n_mismatch"

    # N > 1 with sr_variance == 0 zeroes the multiple-testing penalty -> NO_GO.
    res_zero_var = evaluate_go_nogo(
        replace(
            base,
            trial_registry_rows=two_trials,
            trial_sr_variance=Decimal("0"),
        )
    )
    assert res_zero_var.verdict == "NO_GO"
    assert res_zero_var.failing_gates == ("G2",)
    assert res_zero_var.gate_map["G2"].reason == "nonpositive_trial_sr_variance"

    # Identical trial Sharpes also produce sr_variance == 0 and fail closed.
    res_equal_sharpes = evaluate_go_nogo(
        replace(
            base,
            trial_registry_rows=two_trials,
            candidate_trial_sharpes=(Decimal("0.30"), Decimal("0.30")),
        )
    )
    assert res_equal_sharpes.verdict == "NO_GO"
    assert res_equal_sharpes.failing_gates == ("G2",)
    assert res_equal_sharpes.gate_map["G2"].reason == "nonpositive_trial_sr_variance"

    # Broken hash chain fails closed when verify_trial_chain=True.
    valid_row: dict[str, object] = {
        "trial_id": 1,
        "recorded_at": 1_700_000_000_000_000,
        "experiment_id": "exp-llm-1",
        "trial_key": "cand-llm-1",
        "kind": "llm_eval",
        "role": "candidate",
        "strategy_id": "llm-swing",
        "strategy_version": "1",
        "git_commit": "abc",
        "data_snapshot_hash": "a" * 64,
        "model_name_version": "mock:v1",
        "prompt_hash": "b" * 64,
        "cost_model_version": "v1",
        "thresholds_version": "v1",
        "seed": 7,
        "window_start": "2025-01-02",
        "window_end": "2026-02-01",
        "params_hash": "d" * 64,
        "prev_row_hash": "",
    }
    valid_row["row_hash"] = trial_row_hash(valid_row)
    res_valid_chain = evaluate_go_nogo(
        replace(base, trial_registry_rows=(valid_row,), verify_trial_chain=True)
    )
    assert res_valid_chain.verdict == "GO"

    tampered = dict(valid_row)
    tampered["row_hash"] = "0" * 64
    res_broken_chain = evaluate_go_nogo(
        replace(base, trial_registry_rows=(tampered,), verify_trial_chain=True)
    )
    assert res_broken_chain.verdict == "NO_GO"
    assert res_broken_chain.failing_gates == ("G2",)


# ---------------------------------------------------------------------------
# 5. G3 (Non-LLM) and G5 (LLM C1) exact boundary tests
# ---------------------------------------------------------------------------


def test_g3_non_llm_exact_boundaries() -> None:
    base = _make_passing_non_llm_input()

    # 99 trades -> NO_GO.
    c99 = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2021, 12, 1, 0, 0, tzinfo=UTC),
        window_end=datetime(2024, 3, 1, 0, 0, tzinfo=UTC),
        trades=_make_trades(99, datetime(2022, 1, 10, 14, 0, tzinfo=UTC)),
    )
    res_99 = evaluate_go_nogo(replace(base, cutoff_result=c99))
    assert res_99.verdict == "NO_GO"
    assert res_99.failing_gates == ("G3",)
    assert "insufficient_trades" in res_99.gate_map["G3"].reason

    # 100 trades, 23 months (< 2 full years) -> NO_GO.
    c23m = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2022, 1, 1, 0, 0, tzinfo=UTC),
        window_end=datetime(2023, 12, 15, 0, 0, tzinfo=UTC),
        trades=_make_trades(100, datetime(2022, 1, 10, 14, 0, tzinfo=UTC)),
    )
    res_23m = evaluate_go_nogo(replace(base, cutoff_result=c23m))
    assert res_23m.verdict == "NO_GO"
    assert res_23m.failing_gates == ("G3",)
    assert "insufficient_span_years" in res_23m.gate_map["G3"].reason

    # 100 trades, >= 2 years, missing calendar year 2022 -> NO_GO.
    c_no_2022 = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2023, 1, 1, 0, 0, tzinfo=UTC),
        window_end=datetime(2025, 2, 1, 0, 0, tzinfo=UTC),
        trades=_make_trades(100, datetime(2023, 1, 10, 14, 0, tzinfo=UTC)),
    )
    res_no_2022 = evaluate_go_nogo(replace(base, cutoff_result=c_no_2022))
    assert res_no_2022.verdict == "NO_GO"
    assert res_no_2022.failing_gates == ("G3",)
    assert "missing_required_year" in res_no_2022.gate_map["G3"].reason

    # Tightened GoNoGoConfig re-enforces baseline_min_trades on CutoffGuardResult.
    tight_cfg = GoNoGoConfig(cutoff_config=CutoffGuardConfig(baseline_min_trades=120))
    res_tight = evaluate_go_nogo(base, config=tight_cfg)
    assert res_tight.verdict == "NO_GO"
    assert res_tight.failing_gates == ("G3",)


def test_g5_llm_post_cutoff_exact_boundaries_and_knowledge_leak() -> None:
    base = _make_passing_llm_input()

    # 99 post-cutoff trades -> NO_GO.
    c99 = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2025, 1, 2, 0, 0, tzinfo=UTC),
        window_end=datetime(2026, 2, 1, 0, 0, tzinfo=UTC),
        trades=_make_trades(99, datetime(2025, 1, 5, 14, 0, tzinfo=UTC)),
        model_cutoff_date=_CUTOFF,
    )
    res_99 = evaluate_go_nogo(replace(base, cutoff_result=c99))
    assert res_99.verdict == "NO_GO"
    assert res_99.failing_gates == ("G5",)
    assert "insufficient_post_cutoff_trades" in res_99.gate_map["G5"].reason

    # 100 post-cutoff trades, 11 full months (< 12) -> NO_GO.
    c11m = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2025, 1, 2, 0, 0, tzinfo=UTC),
        window_end=datetime(2025, 12, 15, 0, 0, tzinfo=UTC),
        trades=_make_trades(100, datetime(2025, 1, 5, 14, 0, tzinfo=UTC)),
        model_cutoff_date=_CUTOFF,
    )
    res_11m = evaluate_go_nogo(replace(base, cutoff_result=c11m))
    assert res_11m.verdict == "NO_GO"
    assert res_11m.failing_gates == ("G5",)
    assert "insufficient_post_cutoff_months" in res_11m.gate_map["G5"].reason

    # Pre-cutoff-only edge -> NO_GO (knowledge_leak).
    pre_trades = _make_trades(
        110, datetime(2024, 1, 10, 14, 0, tzinfo=UTC), prefix="pre"
    )
    c_leak = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2024, 1, 2, 0, 0, tzinfo=UTC),
        window_end=datetime(2024, 12, 31, 0, 0, tzinfo=UTC),
        trades=pre_trades,
        model_cutoff_date=_CUTOFF,
    )
    res_leak = evaluate_go_nogo(replace(base, cutoff_result=c_leak))
    assert res_leak.verdict == "NO_GO"
    assert res_leak.failing_gates == ("G5",)
    assert "knowledge_leak" in res_leak.gate_map["G5"].reason

    # Pre-cutoff stress failure kills an otherwise passing post-cutoff candidate.
    c_stress = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2025, 1, 2, 0, 0, tzinfo=UTC),
        window_end=datetime(2026, 2, 1, 0, 0, tzinfo=UTC),
        trades=_make_trades(100, datetime(2025, 1, 5, 14, 0, tzinfo=UTC)),
        model_cutoff_date=_CUTOFF,
        pre_cutoff_stress_passed=False,
    )
    res_stress = evaluate_go_nogo(replace(base, cutoff_result=c_stress))
    assert res_stress.verdict == "NO_GO"
    assert res_stress.failing_gates == ("G5",)
    assert "pre_cutoff_stress_failed" in res_stress.gate_map["G5"].reason

    # Logged model_cutoff_date must match the CutoffGuardResult used for G5.
    mismatched_params = dict(base.mlflow_params)
    mismatched_params["model_cutoff_date"] = "2024-06-01"
    res_cutoff_mismatch = evaluate_go_nogo(
        replace(base, mlflow_params=mismatched_params)
    )
    assert res_cutoff_mismatch.verdict == "NO_GO"
    assert res_cutoff_mismatch.valid is True
    assert res_cutoff_mismatch.failing_gates == ("G5",)
    assert "model_cutoff_date_mismatch" in res_cutoff_mismatch.gate_map["G5"].reason


# ---------------------------------------------------------------------------
# 6. G4 drawdown / Buy & Hold cap / risk invariants & T6 conservation
# ---------------------------------------------------------------------------


def test_g4_exact_boundaries_and_t6_conservation() -> None:
    base = _make_passing_llm_input()
    bh_25 = dict(base.baselines)
    bh_25["buy_and_hold"] = BaselinePerformance(
        name="buy_and_hold",
        daily_returns=base.baselines["buy_and_hold"].daily_returns,
        max_drawdown=Decimal("0.25"),
    )

    # Exact 0.20 ceiling passes when <= bh_max_drawdown (0.25).
    res_exact_20 = evaluate_go_nogo(
        replace(base, baselines=bh_25, candidate_max_drawdown=Decimal("0.20"))
    )
    assert res_exact_20.verdict == "GO"

    # 0.200001 exceeds v1 ceiling -> NO_GO.
    res_over_20 = evaluate_go_nogo(
        replace(base, baselines=bh_25, candidate_max_drawdown=Decimal("0.200001"))
    )
    assert res_over_20.verdict == "NO_GO"
    assert res_over_20.failing_gates == ("G4",)
    assert "max_drawdown_exceeds_ceiling" in res_over_20.gate_map["G4"].reason

    # Exceeds Buy & Hold drawdown (0.19 > 0.18) even though <= 0.20 -> NO_GO.
    res_over_bh = evaluate_go_nogo(
        replace(base, candidate_max_drawdown=Decimal("0.19"))
    )
    assert res_over_bh.verdict == "NO_GO"
    assert res_over_bh.failing_gates == ("G4",)
    assert "max_drawdown_exceeds_buy_and_hold" in res_over_bh.gate_map["G4"].reason

    # Tightened ceiling (< 0.20) enforced.
    res_tight = evaluate_go_nogo(
        replace(base, candidate_max_drawdown=Decimal("0.11")),
        config=GoNoGoConfig(max_drawdown=Decimal("0.10")),
    )
    assert res_tight.verdict == "NO_GO"
    assert res_tight.failing_gates == ("G4",)

    # Risk invariant failure -> NO_GO.
    res_risk = evaluate_go_nogo(replace(base, risk_invariants_passed=False))
    assert res_risk.verdict == "NO_GO"
    assert res_risk.failing_gates == ("G4",)
    assert "risk_invariants_failed" in res_risk.gate_map["G4"].reason

    # Conservation flag failure -> NO_GO.
    res_cons = evaluate_go_nogo(replace(base, conservation_verified=False))
    assert res_cons.verdict == "NO_GO"
    assert res_cons.failing_gates == ("G4",)
    assert "t6_conservation_failed" in res_cons.gate_map["G4"].reason

    # Tampered EndOfRunSummary violating T6 conservation -> NO_GO even if flag True.
    bad_summary = _make_conserved_summary(valid=False)
    assert verify_summary_t6_conservation(bad_summary) is False
    res_bad_summary = evaluate_go_nogo(
        replace(base, candidate_summary=bad_summary, conservation_verified=True)
    )
    assert res_bad_summary.verdict == "NO_GO"
    assert res_bad_summary.failing_gates == ("G4",)
    assert "t6_conservation_failed" in res_bad_summary.gate_map["G4"].reason


# ---------------------------------------------------------------------------
# 7. G6 LLM stability boundaries & llm_invalid_json_rate
# ---------------------------------------------------------------------------


def test_g6_exact_boundaries_and_invalid_json_rate() -> None:
    base = _make_passing_llm_input()

    # Exact 0.80 agreement (40/50) passes.
    res_exact_80 = evaluate_go_nogo(
        replace(
            base,
            stability_report=_make_stability_report(
                decisions_evaluated=50, agreed_decisions=40
            ),
        )
    )
    assert res_exact_80.verdict == "GO"

    # 0.78 agreement (39/50) fails G6.
    res_78 = evaluate_go_nogo(
        replace(
            base,
            stability_report=_make_stability_report(
                decisions_evaluated=50, agreed_decisions=39
            ),
        )
    )
    assert res_78.verdict == "NO_GO"
    assert res_78.failing_gates == ("G6",)
    assert "agreement_below_threshold" in res_78.gate_map["G6"].reason

    # 49 decisions (< 50) fails G6.
    res_49 = evaluate_go_nogo(
        replace(
            base,
            stability_report=_make_stability_report(
                decisions_evaluated=49, agreed_decisions=49
            ),
        )
    )
    assert res_49.verdict == "NO_GO"
    assert res_49.failing_gates == ("G6",)
    assert "insufficient_decisions" in res_49.gate_map["G6"].reason

    # Duplicate decision cache_keys dropping unique decisions to 49 fails G6.
    res_dup = evaluate_go_nogo(
        replace(
            base,
            stability_report=_make_stability_report(
                decisions_evaluated=50, agreed_decisions=50, duplicate_keys=True
            ),
        )
    )
    assert res_dup.verdict == "NO_GO"
    assert res_dup.failing_gates == ("G6",)

    # Missing StabilityReport for LLM fails closed.
    res_none = evaluate_go_nogo(replace(base, stability_report=None))
    assert res_none.verdict == "NO_GO"
    assert res_none.failing_gates == ("G6",)
    assert res_none.gate_map["G6"].reason == "missing_stability_report"


def test_llm_invalid_json_rate_from_metrics_exporter_and_mapping() -> None:
    exporter = MetricsExporter()
    for _ in range(18):
        exporter.add_llm_call("mock-llm", "ok")
    for _ in range(2):
        exporter.add_llm_call("mock-llm", "invalid_json")
    exporter.add_llm_call("other-model", "invalid_json")

    counts_model = extract_llm_call_counts_from_exporter(exporter, model="mock-llm")
    assert counts_model["ok"] == 18
    assert counts_model["invalid_json"] == 2
    rate, inv, total, _ = compute_llm_invalid_json_rate(counts_model)
    assert rate == Decimal("0.1")
    assert inv == 2
    assert total == 20

    # Wire directly into evaluate_go_nogo via metrics_exporter + llm_model.
    base = _make_passing_llm_input()
    res = evaluate_go_nogo(
        replace(
            base,
            llm_call_counts=None,
            metrics_exporter=exporter,
            llm_model="mock-llm",
        )
    )
    assert res.verdict == "GO"
    assert res.llm_invalid_json_rate == Decimal("0.1")
    assert res.gate_map["G6"].observed["llm_invalid_json_rate"] == Decimal("0.1")
    assert res.gate_map["G6"].observed["llm_total_calls"] == 20

    # Tuple-keyed {(model, outcome): count} mapping also supported.
    rate_tuple, inv_t, total_t, _ = compute_llm_invalid_json_rate(
        {("m1", "ok"): 9, ("m1", "invalid_json"): 1, ("m2", "error"): 5},
        model="m1",
    )
    assert rate_tuple == Decimal("0.1")
    assert inv_t == 1
    assert total_t == 10

    # Zero total calls returns None safely.
    rate_zero, inv_z, total_z, _ = compute_llm_invalid_json_rate(
        {"ok": 0, "invalid_json": 0}
    )
    assert rate_zero is None
    assert inv_z == 0
    assert total_z == 0

    # METRICS.md v1 numerator is invalid_json + out_of_mandate.
    rate_oom, inv_oom, total_oom, _ = compute_llm_invalid_json_rate(
        {"ok": 8, "invalid_json": 1, "out_of_mandate": 1}
    )
    assert inv_oom == 2
    assert total_oom == 10
    assert rate_oom == Decimal("0.2")

    res_oom = evaluate_go_nogo(
        replace(
            base,
            llm_call_counts={"ok": 8, "invalid_json": 1, "out_of_mandate": 1},
            metrics_exporter=None,
            llm_model=None,
        )
    )
    assert res_oom.verdict == "GO"
    assert res_oom.llm_invalid_json_rate == Decimal("0.2")
    assert res_oom.gate_map["G6"].observed["llm_invalid_json_count"] == 2


# ---------------------------------------------------------------------------
# 8. T14 invalid-run exclusion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "missing_key",
    ("thresholds_version", "git_commit", "data_snapshot_hash", "model_cutoff_date"),
)
def test_t14_missing_provenance_marks_run_invalid_and_forces_no_go(
    missing_key: str,
) -> None:
    base = _make_passing_llm_input()
    assert isinstance(base.mlflow_params, dict)
    broken = {k: v for k, v in base.mlflow_params.items() if k != missing_key}

    res = evaluate_go_nogo(replace(base, mlflow_params=broken))
    assert res.verdict == "NO_GO"
    assert res.passed is False
    assert res.valid is False
    assert res.run_status == "invalid"
    assert "T14" in res.failing_gates
    assert f"missing_provenance:{missing_key}" in res.provenance.reason_codes


def test_t14_rejects_wrong_thresholds_version_secrets_and_none_params() -> None:
    base = _make_passing_llm_input()
    assert isinstance(base.mlflow_params, dict)

    bad_version = dict(base.mlflow_params)
    bad_version["thresholds_version"] = "v2"
    res_v2 = evaluate_go_nogo(replace(base, mlflow_params=bad_version))
    assert res_v2.verdict == "NO_GO"
    assert res_v2.valid is False
    assert "T14" in res_v2.failing_gates

    with_secret = dict(base.mlflow_params)
    with_secret["api_key"] = "sk-should-never-log"
    res_secret = evaluate_go_nogo(replace(base, mlflow_params=with_secret))
    assert res_secret.verdict == "NO_GO"
    assert res_secret.valid is False
    assert "T14" in res_secret.failing_gates

    res_none = evaluate_go_nogo(replace(base, mlflow_params=None))
    assert res_none.verdict == "NO_GO"
    assert res_none.valid is False
    assert res_none.run_status == "invalid"


def _mlflow_params_obj(*, is_llm: bool, model_cutoff_date: date | None) -> MlflowParams:
    raw = _make_mlflow_params(is_llm=is_llm)
    return MlflowParams(
        strategy_id=raw["strategy_id"],
        strategy_version=raw["strategy_version"],
        git_commit=raw["git_commit"],
        data_snapshot_hash=raw["data_snapshot_hash"],
        model_name=raw["model_name"],
        model_version=raw["model_version"],
        prompt_hash=raw["prompt_hash"],
        cost_model_version=raw["cost_model_version"],
        thresholds_version=raw["thresholds_version"],
        window_start=date.fromisoformat(raw["window_start"]),
        window_end=date.fromisoformat(raw["window_end"]),
        seed=int(raw["seed"]),
        model_cutoff_date=model_cutoff_date,
        is_llm=is_llm,
    )


def test_t14_rejects_mlflow_params_is_llm_mismatch() -> None:
    non_llm = _make_passing_non_llm_input()
    llm_params = _mlflow_params_obj(is_llm=True, model_cutoff_date=date(2025, 1, 1))
    res_non_llm = evaluate_go_nogo(replace(non_llm, mlflow_params=llm_params))
    assert res_non_llm.verdict == "NO_GO"
    assert res_non_llm.valid is False
    assert res_non_llm.run_status == "invalid"
    assert "T14" in res_non_llm.failing_gates
    assert "is_llm_mismatch" in res_non_llm.provenance.reason_codes

    llm = _make_passing_llm_input()
    non_llm_params = _mlflow_params_obj(
        is_llm=False, model_cutoff_date=date(2025, 1, 1)
    )
    res_llm = evaluate_go_nogo(replace(llm, mlflow_params=non_llm_params))
    assert res_llm.verdict == "NO_GO"
    assert res_llm.valid is False
    assert res_llm.run_status == "invalid"
    assert "T14" in res_llm.failing_gates
    assert "is_llm_mismatch" in res_llm.provenance.reason_codes


@pytest.mark.parametrize(
    "llm_fields",
    (
        {"model_cutoff_date": "2025-01-01"},
        {"post_cutoff_months": "12", "post_cutoff_trades": "100"},
        {
            "llm_signal_agreement": "0.90",
            "stability_reruns": "5",
            "stability_decisions": "50",
        },
    ),
)
def test_t14_rejects_mapping_llm_keys_when_is_llm_false(
    llm_fields: dict[str, str],
) -> None:
    non_llm = _make_passing_non_llm_input()
    assert isinstance(non_llm.mlflow_params, dict)
    mapping = {**non_llm.mlflow_params, **llm_fields}

    res = evaluate_go_nogo(replace(non_llm, mlflow_params=mapping))
    assert res.verdict == "NO_GO"
    assert res.valid is False
    assert res.run_status == "invalid"
    assert "T14" in res.failing_gates
    assert "is_llm_mismatch" in res.provenance.reason_codes
    assert res.gate_map["G5"].reason == "not_applicable_non_llm"
    assert res.gate_map["G6"].reason == "not_applicable_non_llm"


# ---------------------------------------------------------------------------
# 9. Prometheus fail-closed composition, atomic output, and symlink refusal
# ---------------------------------------------------------------------------


def test_publish_go_nogo_reports_writes_atomic_json_and_md_when_prom_healthy(
    tmp_path: Path,
) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("TrialRegistryRowsBelowMax", "1m")])
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    evaluation = evaluate_go_nogo(_make_passing_llm_input())
    assert evaluation.verdict == "GO"

    code = run_go_nogo_gate_report(
        out_dir,
        evaluation=evaluation,
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9090"},
        rules_dir=rules,
        client=_prom_client(alerts=[], rule_names=["TrialRegistryRowsBelowMax"]),
        clock=_clock,
    )
    assert code == 0

    json_path = out_dir / "go_nogo.json"
    md_path = out_dir / "go_nogo.md"
    assert json_path.is_file()
    assert md_path.is_file()
    assert list(out_dir.glob(".*.tmp")) == []

    payload = json.loads(json_path.read_text(encoding="ascii"))
    assert payload["verdict"] == "GO"
    assert payload["run_status"] == "valid"
    assert payload["thresholds_version"] == "v1"
    assert payload["generated_at"] == _GENERATED_AT
    assert payload["prometheus"] == {"checked": True, "passed": True, "reason": "ok"}
    assert len(payload["gates"]) == 6

    md_text = md_path.read_text(encoding="utf-8")
    assert "# Go/No-Go Gate Report: GO" in md_text
    assert "`G1`" in md_text and "`G6`" in md_text
    assert "LLM Invalid JSON Rate" in md_text
    assert md_text == render_go_nogo_markdown(payload)


def test_publish_no_go_evaluation_writes_no_go_and_exits_nonzero(
    tmp_path: Path,
) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    failing_input = replace(_make_passing_llm_input(), risk_invariants_passed=False)
    evaluation = evaluate_go_nogo(failing_input)
    assert evaluation.verdict == "NO_GO"

    code = run_go_nogo_gate_report(
        out_dir,
        evaluation=evaluation,
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9090"},
        rules_dir=rules,
        client=_prom_client(alerts=[], rule_names=["AlertA"]),
        clock=_clock,
    )
    assert code == 1
    payload = json.loads((out_dir / "go_nogo.json").read_text(encoding="ascii"))
    assert payload["verdict"] == "NO_GO"
    assert "G4" in payload["failing_gates"]


@pytest.mark.parametrize("mode", ("unreachable", "critical_firing", "critical_pending"))
def test_prometheus_failure_removes_stale_reports_and_refuses(
    tmp_path: Path, mode: str
) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    stale_json = out_dir / "go_nogo.json"
    stale_md = out_dir / "go_nogo.md"
    stale_json.write_text(
        '{"verdict":"GO","thresholds_version":"v1"}\n', encoding="utf-8"
    )
    stale_md.write_text("# Go/No-Go Gate Report: GO\n", encoding="utf-8")

    evaluation = evaluate_go_nogo(_make_passing_llm_input())
    assert evaluation.verdict == "GO"

    if mode == "unreachable":
        client = _prom_client(
            alerts=[], rule_names=["AlertA"], fail_with=OSError("connection refused")
        )
    elif mode == "critical_firing":
        client = _prom_client(
            alerts=[
                {
                    "labels": {"alertname": "HALT", "severity": "critical"},
                    "state": "firing",
                }
            ],
            rule_names=["AlertA"],
        )
    else:
        client = _prom_client(
            alerts=[
                {
                    "labels": {"alertname": "HALT", "severity": "critical"},
                    "state": "pending",
                }
            ],
            rule_names=["AlertA"],
        )

    code = run_go_nogo_gate_report(
        out_dir,
        evaluation=evaluation,
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9090"},
        rules_dir=rules,
        client=client,
        clock=_clock,
    )
    assert code == 1
    assert not stale_json.exists()
    assert not stale_md.exists()

    # Also verify direct evaluate_go_nogo(..., prometheus_passed=False) forces NO_GO.
    res_prom_fail = evaluate_go_nogo(
        _make_passing_llm_input(),
        prometheus_passed=False,
        prometheus_reason=mode,
    )
    assert res_prom_fail.verdict == "NO_GO"
    assert res_prom_fail.failing_gates == ("PROMETHEUS",)


def test_atomic_writers_refuse_symlinks_and_leave_targets_intact(
    tmp_path: Path,
) -> None:
    real_json = tmp_path / "real.json"
    real_md = tmp_path / "real.md"
    real_json.write_text("KEEP_JSON\n", encoding="utf-8")
    real_md.write_text("KEEP_MD\n", encoding="utf-8")

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    link_json = out_dir / "go_nogo.json"
    link_md = out_dir / "go_nogo.md"
    link_json.symlink_to(real_json)
    link_md.symlink_to(real_md)

    with pytest.raises(GateReportError, match="symlink"):
        write_go_nogo_json_atomic(link_json, {"thresholds_version": "v1"})
    with pytest.raises(GateReportError, match="symlink"):
        write_go_nogo_markdown_atomic(link_md, "# Report\n")

    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    evaluation = evaluate_go_nogo(_make_passing_llm_input())
    with pytest.raises(GateReportError, match="symlink"):
        publish_go_nogo_reports(
            out_dir,
            evaluation=evaluation,
            url="http://127.0.0.1:9090",
            timeout=1.0,
            rules_dir=rules,
            client=_prom_client(alerts=[], rule_names=["AlertA"]),
            clock=_clock,
        )

    assert link_json.is_symlink()
    assert link_md.is_symlink()
    assert real_json.read_text(encoding="utf-8") == "KEEP_JSON\n"
    assert real_md.read_text(encoding="utf-8") == "KEEP_MD\n"

    with pytest.raises(ValueError, match="must differ"):
        publish_go_nogo_reports(
            out_dir,
            evaluation=evaluation,
            url="http://127.0.0.1:9090",
            timeout=1.0,
            rules_dir=rules,
            client=_prom_client(alerts=[], rule_names=["AlertA"]),
            clock=_clock,
            json_filename="go_nogo.json",
            markdown_filename="go_nogo.json",
        )

    # Symlinked output_dir is also refused.
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(out_dir, target_is_directory=True)
    with pytest.raises(GateReportError, match="symlink"):
        publish_go_nogo_reports(
            link_dir,
            evaluation=evaluation,
            url="http://127.0.0.1:9090",
            timeout=1.0,
            rules_dir=rules,
            client=_prom_client(alerts=[], rule_names=["AlertA"]),
            clock=_clock,
        )


def test_atomic_write_failure_leaves_no_temp_or_partial_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    evaluation = evaluate_go_nogo(_make_passing_llm_input())
    calls = {"fsync": 0}
    real_fsync = os.fsync

    def fail_on_second_file(fd: int) -> None:
        calls["fsync"] += 1
        # 1st fsync=go_nogo.json, 2nd=parent dir, 3rd=go_nogo.md -> fail.
        if calls["fsync"] == 3:
            raise OSError("simulated markdown fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_on_second_file)
    with pytest.raises(GateReportError, match="report write failed"):
        publish_go_nogo_reports(
            out_dir,
            evaluation=evaluation,
            url="http://127.0.0.1:9090",
            timeout=1.0,
            rules_dir=rules,
            client=_prom_client(alerts=[], rule_names=["AlertA"]),
            clock=_clock,
        )
    assert not (out_dir / "go_nogo.json").exists()
    assert not (out_dir / "go_nogo.md").exists()
    assert list(out_dir.glob(".*.tmp")) == []


# ---------------------------------------------------------------------------
# 10. End-to-end integration with EvalRunResult (offline)
# ---------------------------------------------------------------------------


def test_build_go_nogo_input_from_eval_result_end_to_end(tmp_path: Path) -> None:
    bars = generate_offline_eval_bars(session_count=90)
    registry = InMemoryTrialRegistry()
    config = EvalRunnerConfig(
        strategy_id="llm-e2e-test",
        experiment_id="exp-e2e",
        model_cutoff_date="2024-06-01",
        is_llm=True,
        walk_forward_config=WalkForwardConfig(
            mode="rolling",
            train_bars=30,
            test_bars=15,
            step_bars=15,
            embargo_bars=5,
            max_horizon_bars=5,
        ),
        random_seeds=(1, 2),
    )
    eval_result = run_evaluation(
        bars,
        config=config,
        journal_path=tmp_path / "journal.jsonl",
        registry=registry,
    )
    go_input = build_go_nogo_input_from_eval_result(
        eval_result,
        trial_registry_rows=registry.trials,
        verify_trial_chain=True,
    )
    res = evaluate_go_nogo(go_input)
    # Short smoke run (< 100 trades / < 12 months / no stability) fails closed.
    assert res.valid is True
    assert res.run_status == "valid"
    assert res.verdict == "NO_GO"
    assert res.thresholds_version == "v1"
    assert "G5" in res.failing_gates
    assert "G6" in res.failing_gates
    assert res.gate_map["G4"].observed["conservation_verified"] is True
