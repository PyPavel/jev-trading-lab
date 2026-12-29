"""Tests for P3-5 eval runner, append-only decision journal, CLI, and ADR-2."""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_trading_lab.cli import app
from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.eval.baselines import (
    BuyAndHoldConfig,
    SeededRandomConfig,
    SimpleMomentumConfig,
)
from jev_trading_lab.eval.cutoff import CutoffGuardConfig
from jev_trading_lab.eval.mlflow_params import (
    validate_logged_metrics,
    validate_logged_params,
)
from jev_trading_lab.eval.pit_gateway import (
    UniverseMember,
    make_raw_bar,
)
from jev_trading_lab.eval.runner import (
    DECISION_JOURNAL_SCHEMA_VERSION,
    DecisionJournalRecord,
    DecisionJournalWriter,
    EvalRunnerConfig,
    InMemoryTrialRegistry,
    JournalCorruptionError,
    JournalReplayMismatchError,
    JournalSecurityError,
    _build_portfolio_risk_state,
    generate_offline_eval_bars,
    iter_decision_journal,
    read_decision_journal,
    replay_decision_journal,
    run_evaluation,
)
from jev_trading_lab.eval.stability import StabilityConfig
from jev_trading_lab.eval.walk_forward import WalkForwardConfig
from jev_trading_lab.ledger import (
    MICRO,
    CostModel,
    ExecutionConfig,
    LedgerSnapshot,
    MarketBar,
    Order,
    PortfolioLedger,
    Position,
)
from jev_trading_lab.llm.budget import BudgetConfig, LLMBudgetEnforcer
from jev_trading_lab.llm.cache import ReplayCache
from jev_trading_lab.llm.client import (
    LLMRequest,
    LLMSignalClient,
    OfflineMockTransport,
    TransportResponse,
)
from jev_trading_lab.risk.contracts import (
    QuoteSnapshot,
    RiskStatus,
    Signal,
    SignalSide,
)
from jev_trading_lab.risk.layer import DeterministicRiskLayer, RiskConfig
from jev_trading_lab.trial_registry import (
    DSR_KINDS,
    verify_event_chain,
    verify_trial_chain,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src" / "jev_trading_lab"


def _make_mock_transport(
    *,
    cost_micros: int = 50_000,
) -> OfflineMockTransport:
    """Deterministic offline mock transport emitting valid LLM signals."""

    def _handler(request: LLMRequest) -> TransportResponse:
        raw_symbol = request.input_payload.get("symbol")
        symbol = raw_symbol if isinstance(raw_symbol, str) else "SPY"
        raw_strategy = request.input_payload.get("strategy_id")
        strategy_id = raw_strategy if isinstance(raw_strategy, str) else "offline-mock"

        # Derive deterministic action strictly from canonical input_hash (no clock).
        bucket = int(request.input_hash[:2], 16) % 4
        payload: dict[str, object] = {
            "asof_ts_us": request.asof_ts_us,
            "rationale": f"deterministic offline signal for {symbol}",
            "signal_id": f"mock-{request.cache_key[:16]}",
            "strategy_id": strategy_id,
            "symbol": symbol,
        }
        if bucket == 0:
            payload["side"] = "BUY"
            payload["confidence_bps"] = 8000
            payload["target_weight_bps"] = 1000
            payload["stop_loss_bps"] = 300
            payload["horizon_bars"] = 3
        elif bucket == 1:
            payload["side"] = "SELL"
            payload["confidence_bps"] = 7500
            payload["target_weight_bps"] = 1000
        else:
            payload["side"] = "HOLD"
            payload["confidence_bps"] = 5500

        return TransportResponse(
            raw_output=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            cost_micros=cost_micros,
            latency_seconds=0.0,
        )

    return OfflineMockTransport(responder=_handler, is_free=(cost_micros == 0))


class _RecordingMlflowLogger:
    """In-memory MLflow sink recording every validated param/metric bundle."""

    def __init__(self, *, server_run_prefix: str | None = None) -> None:
        self.runs: list[tuple[str, dict[str, object], dict[str, float], bool]] = []
        self._server_run_prefix = server_run_prefix
        self._started_count = 0

    def start_run(
        self,
        *,
        experiment_id: str,
        trial_id: int | None = None,
        is_llm: bool = False,
        run_id: str | None = None,
    ) -> str:
        if run_id is not None:
            return run_id
        self._started_count += 1
        prefix = self._server_run_prefix or f"started-{experiment_id}"
        return f"{prefix}-{self._started_count}"

    def __call__(
        self,
        *,
        experiment_id: str,
        params: Mapping[str, object],
        metrics: Mapping[str, float],
        trial_id: int | None = None,
        is_llm: bool = False,
        run_id: str | None = None,
    ) -> str:
        resolved_id = (
            run_id
            if run_id is not None
            else f"recorded-{experiment_id}-{len(self.runs)}"
        )
        self.runs.append((resolved_id, dict(params), dict(metrics), is_llm))
        return resolved_id


def _make_config(
    *,
    is_llm: bool = True,
    model_cutoff_date: str | None = "2024-06-01",
    stability_config: StabilityConfig | None = None,
    estimated_cost_micros: int = 0,
    trial_key: str = "trial-p3-5-e2e",
) -> EvalRunnerConfig:
    return EvalRunnerConfig(
        strategy_id="llm-swing-test",
        strategy_version="1.0",
        experiment_id="exp-p3-5-test",
        git_commit="3c4a05e2",
        data_snapshot_hash="snap-p3-5-test",
        model_name="offline-mock-llm" if is_llm else "non-llm-signal",
        model_version="v1-offline",
        thresholds_version="v1",
        is_llm=is_llm,
        model_cutoff_date=model_cutoff_date,
        candidate_budget="live",
        estimated_cost_micros=estimated_cost_micros,
        seed=17,
        initial_cash_micros=100_000 * MICRO,
        walk_forward_config=WalkForwardConfig(
            mode="rolling",
            train_bars=20,
            test_bars=12,
            step_bars=12,
            embargo_bars=3,
            max_horizon_bars=3,
        ),
        cost_model=CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=0,
            slippage_bps_ppm=0,
        ),
        execution_config=ExecutionConfig(),
        risk_config=RiskConfig(),
        cutoff_config=CutoffGuardConfig(),
        stability_config=stability_config,
        buy_and_hold_config=BuyAndHoldConfig(),
        momentum_config=SimpleMomentumConfig(
            lookback_bars=10,
            skip_bars=1,
            rebalance_every_bars=5,
        ),
        random_config=SeededRandomConfig(),
        random_seeds=(100, 101, 102),
        symbols=("AAPL", "MSFT", "SPY"),
        trial_key=trial_key,
    )


def _make_llm_client(
    tmp_path: Path,
    *,
    cost_micros: int = 50_000,
    billing_ts_us: int,
    cache_subdir: str = "cache",
) -> LLMSignalClient:
    transport = _make_mock_transport(cost_micros=cost_micros)
    cache_dir = tmp_path / cache_subdir
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = ReplayCache(cache_dir=cache_dir)
    budget = LLMBudgetEnforcer(BudgetConfig(monthly_cap_micros=1_000_000_000))
    return LLMSignalClient(
        transport=transport,
        cache=cache,
        budget_enforcer=budget,
        billing_clock=lambda: billing_ts_us,
    )


# ---------------------------------------------------------------------------
# 1. E2E Integration Test: PIT -> LLM (offline mock) -> Risk -> Ledger
#    + all 3 baselines + trial_registry (Q2) + MLflow whitelist (T14)
#    + Cutoff (R7/G5/C1) + Stability (G6/C7)
# ---------------------------------------------------------------------------


def test_e2e_runner_pipeline_baselines_registry_mlflow_and_determinism(
    tmp_path: Path,
) -> None:
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "MSFT", "SPY"),
        session_count=85,
        start_after_date=date(2024, 6, 3),
    )
    billing_ts = bars[-1].available_ts
    universe = tuple(
        UniverseMember(
            instrument_id=sym,
            listed_ts=bars[0].bar_ts_open,
            delisted_ts=None,
        )
        for sym in ("AAPL", "MSFT", "SPY")
    )

    stability_cfg = StabilityConfig(
        reruns=5,
        min_decisions=50,
        agreement_threshold=0.80,
        seed=17,
    )

    registry_a = InMemoryTrialRegistry(
        output_path=tmp_path / "run_a" / "trial_registry.jsonl"
    )
    mlflow_a = _RecordingMlflowLogger()
    config_a = _make_config(
        is_llm=True,
        model_cutoff_date="2024-06-01",
        stability_config=stability_cfg,
        estimated_cost_micros=25_000,
    )
    client_a = _make_llm_client(
        tmp_path / "run_a", cost_micros=25_000, billing_ts_us=billing_ts
    )

    result_a = run_evaluation(
        bars,
        config=config_a,
        journal_path=tmp_path / "run_a" / "decision_journal.jsonl",
        llm_client=client_a,
        universe=universe,
        registry=registry_a,
        mlflow_logger=mlflow_a,
    )

    # Independent second run with identical inputs must be 100% deterministic.
    registry_b = InMemoryTrialRegistry()
    mlflow_b = _RecordingMlflowLogger()
    config_b = _make_config(
        is_llm=True,
        model_cutoff_date="2024-06-01",
        stability_config=stability_cfg,
        estimated_cost_micros=25_000,
    )
    client_b = _make_llm_client(
        tmp_path / "run_b", cost_micros=25_000, billing_ts_us=billing_ts
    )
    result_b = run_evaluation(
        bars,
        config=config_b,
        journal_path=tmp_path / "run_b" / "decision_journal.jsonl",
        llm_client=client_b,
        universe=universe,
        registry=registry_b,
        mlflow_logger=mlflow_b,
    )

    cand_a = result_a.candidate
    cand_b = result_b.candidate

    # Walk-forward folds & deterministic candidate ledger state
    assert len(cand_a.walk_forward.folds) >= 2
    assert (
        cand_a.walk_forward.combined_summary.equity_micros
        == cand_b.walk_forward.combined_summary.equity_micros
    )
    assert result_a.events_hash == result_b.events_hash
    assert result_a.state_hash == result_b.state_hash
    assert result_a.journal_entries == result_b.journal_entries > 0
    assert result_a.journal_last_hash == result_b.journal_last_hash
    assert cand_a.live_llm_cost_micros == cand_b.live_llm_cost_micros > 0
    assert cand_a.research_llm_cost_micros == cand_b.research_llm_cost_micros > 0

    # All 3 baselines executed on identical snapshot, folds, and cost model
    baselines_a = {
        "buy_and_hold": result_a.buy_and_hold,
        "simple_momentum": result_a.simple_momentum,
        "seeded_random": result_a.seeded_random,
    }
    baselines_b = {
        "buy_and_hold": result_b.buy_and_hold,
        "simple_momentum": result_b.simple_momentum,
        "seeded_random": result_b.seeded_random,
    }
    for name, b_a in baselines_a.items():
        b_b = baselines_b[name]
        assert b_a.name == name
        assert b_a.trial_key == b_b.trial_key
        assert b_a.walk_forward is not None and b_b.walk_forward is not None
        assert b_a.walk_forward.events_hash == b_b.walk_forward.events_hash
        assert b_a.walk_forward.state_hash == b_b.walk_forward.state_hash
        # Whitelisted MLflow params & metrics for every baseline (is_llm=False)
        validate_logged_params(b_a.mlflow_params, is_llm=False)
        validate_logged_metrics(b_a.mlflow_metrics)
        assert "model_cutoff_date" not in b_a.mlflow_params

    assert result_a.seeded_random.random_suite is not None
    assert len(result_a.seeded_random.random_suite.runs) == 3

    # Cutoff & Stability integration
    assert cand_a.cutoff_result is not None
    assert cand_a.cutoff_result.is_llm is True
    assert cand_a.stability_report is not None
    assert cand_a.stability_report.agreement == Decimal(1)
    assert cand_a.stability_report.passed is True
    assert cand_a.stability_report.reruns == 5

    # Candidate MLflow params & metrics validated with explicit is_llm=True
    validate_logged_params(cand_a.mlflow_params, is_llm=True)
    validate_logged_metrics(cand_a.mlflow_metrics)
    assert cand_a.mlflow_params["model_cutoff_date"] == "2024-06-01T00:00:00Z"
    assert cand_a.mlflow_params["stability_reruns"] == "5"
    assert "llm_signal_agreement" in cand_a.mlflow_metrics
    assert cand_a.mlflow_metrics["llm_signal_agreement"] == pytest.approx(1.0)
    assert cand_a.walk_forward.combined_summary.closed_trades > 0

    # Logger received candidate (is_llm=True) + 3 baselines (is_llm=False)
    assert len(mlflow_a.runs) == 4
    logged_ids = [run_id for run_id, _, _, _ in mlflow_a.runs]
    assert cand_a.mlflow_run_id in logged_ids
    is_llm_flags = [flag for _, _, _, flag in mlflow_a.runs]
    assert sorted(is_llm_flags) == [False, False, False, True]
    # Every journal entry shares the exact same mlflow_run_id as the result & logger
    journal_records_a = read_decision_journal(result_a.journal_path)
    assert len(journal_records_a) == result_a.journal_entries > 0
    assert {rec.mlflow_run_id for rec in journal_records_a} == {cand_a.mlflow_run_id}

    # Trial Registry Q2 checks
    assert len(registry_a.trials) > 0
    assert len(registry_a.events) > 0
    verify_trial_chain(registry_a.trials)
    verify_event_chain(registry_a.events)
    registry_a.verify_chains()

    candidate_rows = [row for row in registry_a.trials if row["role"] == "candidate"]
    baseline_rows = [row for row in registry_a.trials if row["role"] == "baseline"]
    assert len(candidate_rows) == len(cand_a.walk_forward.folds)
    assert len(baseline_rows) >= 3
    # Candidate folds share one trial_key and count once in DSR (Q2)
    assert {row["trial_key"] for row in candidate_rows} == {config_a.trial_key}
    assert {row["kind"] for row in candidate_rows} == {"llm_eval"}
    assert all(row["kind"] in DSR_KINDS for row in registry_a.trials)
    assert {row["kind"] for row in baseline_rows} == {"backtest"}
    assert registry_a.dsr_trial_count() == 1
    assert (tmp_path / "run_a" / "trial_registry.jsonl").is_file()


def test_non_llm_candidate_explicit_is_llm_false_and_backtest_kind(
    tmp_path: Path,
) -> None:
    """Passing is_llm=False sets kind='backtest' and omits model_cutoff_date."""
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "SPY"),
        session_count=55,
        start_after_date=date(2024, 6, 3),
    )
    registry = InMemoryTrialRegistry()
    config = _make_config(
        is_llm=False,
        model_cutoff_date=None,
        stability_config=None,
        trial_key="trial-non-llm-backtest",
    )
    client = _make_llm_client(
        tmp_path, cost_micros=0, billing_ts_us=bars[-1].available_ts
    )

    result = run_evaluation(
        bars,
        config=config,
        journal_path=tmp_path / "decision_journal.jsonl",
        llm_client=client,
        registry=registry,
    )

    cand = result.candidate
    validate_logged_params(cand.mlflow_params, is_llm=False)
    validate_logged_metrics(cand.mlflow_metrics)
    assert "model_cutoff_date" not in cand.mlflow_params
    assert cand.cutoff_result.is_llm is False
    candidate_rows = [row for row in registry.trials if row["role"] == "candidate"]
    assert {row["kind"] for row in candidate_rows} == {"backtest"}
    assert registry.dsr_trial_count() == 1


# ---------------------------------------------------------------------------
# 2. Live LLM Cost Deduction Test (Q4 / C6)
# ---------------------------------------------------------------------------


def test_live_llm_cost_reduces_equity_and_net_return_while_research_does_not(
    tmp_path: Path,
) -> None:
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "MSFT", "SPY"),
        session_count=85,
        start_after_date=date(2024, 6, 3),
    )
    billing_ts = bars[-1].available_ts

    # Run 1: zero live LLM cost, no research stability reruns.
    res_zero = run_evaluation(
        bars,
        config=_make_config(stability_config=None, trial_key="trial-q4-zero"),
        journal_path=tmp_path / "zero" / "journal.jsonl",
        llm_client=_make_llm_client(
            tmp_path / "zero", cost_micros=0, billing_ts_us=billing_ts
        ),
    )

    # Run 2: positive live LLM cost (500_000 micros = $0.50/call), no stability.
    res_paid = run_evaluation(
        bars,
        config=_make_config(
            stability_config=None,
            estimated_cost_micros=500_000,
            trial_key="trial-q4-paid",
        ),
        journal_path=tmp_path / "paid" / "journal.jsonl",
        llm_client=_make_llm_client(
            tmp_path / "paid", cost_micros=500_000, billing_ts_us=billing_ts
        ),
    )

    # Run 3: identical live LLM cost + G6 stability reruns billed to budget="research".
    res_research = run_evaluation(
        bars,
        config=_make_config(
            stability_config=StabilityConfig(
                reruns=5,
                min_decisions=50,
                agreement_threshold=0.80,
                seed=17,
            ),
            estimated_cost_micros=500_000,
            trial_key="trial-q4-research",
        ),
        journal_path=tmp_path / "research" / "journal.jsonl",
        llm_client=_make_llm_client(
            tmp_path / "research", cost_micros=500_000, billing_ts_us=billing_ts
        ),
    )

    zero_cand = res_zero.candidate
    paid_cand = res_paid.candidate
    research_cand = res_research.candidate

    # Q4: budget="live" cost strictly reduces equity & net_return
    assert zero_cand.live_llm_cost_micros == 0
    assert paid_cand.live_llm_cost_micros > 0
    assert paid_cand.research_llm_cost_micros == 0

    assert (
        paid_cand.walk_forward.combined_summary.equity_micros
        < zero_cand.walk_forward.combined_summary.equity_micros
    )
    assert (
        paid_cand.walk_forward.combined_metrics.net_return
        < zero_cand.walk_forward.combined_metrics.net_return
    )
    assert (
        paid_cand.walk_forward.combined_summary.llm_cost_total_micros
        == paid_cand.live_llm_cost_micros
    )

    # Exact int-micros ledger conservation on every fold of paid run
    for fold in paid_cand.walk_forward.folds:
        assert fold.backtest.summary.llm_cost_total_micros > 0

    # Q4 / C6: budget="research" (G6 stability) NEVER reduces equity/net_return/hashes
    assert research_cand.research_llm_cost_micros > 0
    assert research_cand.live_llm_cost_micros == paid_cand.live_llm_cost_micros
    assert (
        research_cand.walk_forward.combined_summary.equity_micros
        == paid_cand.walk_forward.combined_summary.equity_micros
    )
    assert research_cand.walk_forward.combined_metrics.net_return == pytest.approx(
        paid_cand.walk_forward.combined_metrics.net_return
    )
    assert res_research.events_hash == res_paid.events_hash
    assert res_research.state_hash == res_paid.state_hash


# ---------------------------------------------------------------------------
# 3. Append-Only Decision Journal & 100% Deterministic Replay Test (T7)
#    + > 10_000 Entries Regression Test (no 10k cap)
# ---------------------------------------------------------------------------


def test_decision_journal_fields_and_100_percent_replay_t7(tmp_path: Path) -> None:
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "MSFT", "SPY"),
        session_count=55,
        start_after_date=date(2024, 6, 3),
    )
    config = _make_config(
        stability_config=None,
        estimated_cost_micros=75_000,
        trial_key="trial-t7-replay",
    )
    client = _make_llm_client(
        tmp_path, cost_micros=75_000, billing_ts_us=bars[-1].available_ts
    )

    result = run_evaluation(
        bars,
        config=config,
        journal_path=tmp_path / "decision_journal.jsonl",
        llm_client=client,
    )
    cand = result.candidate
    records = read_decision_journal(result.journal_path)
    assert len(records) == result.journal_entries > 0

    # Inspect canonical fields on every record
    for idx, rec in enumerate(records):
        assert rec.schema_version == DECISION_JOURNAL_SCHEMA_VERSION
        assert rec.entry_seq == idx
        assert len(rec.input_hash) == 64
        assert len(rec.prompt_hash) == 64
        assert rec.model == "offline-mock-llm"
        assert rec.mlflow_run_id == cand.mlflow_run_id
        assert rec.budget == "live"
        assert rec.asof_ts_us > 0
        assert isinstance(rec.raw_output, str)
        assert len(rec.record_hash) == 64

    # Replay into fresh PortfolioLedgers and verify 100% byte-identical hashes
    replay = replay_decision_journal(
        result.journal_path,
        bars,
        initial_cash_micros=config.initial_cash_micros,
        cost_model=config.cost_model,
        execution_config=config.execution_config,
        walk_forward_config=config.walk_forward_config,
        strategy_id=config.strategy_id,
        role="candidate",
        expected_events_hash=result.events_hash,
        expected_state_hash=result.state_hash,
    )
    assert replay.verified is True
    assert replay.entries_replayed == result.journal_entries
    assert replay.events_hash == result.events_hash
    assert replay.state_hash == result.state_hash
    assert (
        replay.combined_summary.equity_micros
        == cand.walk_forward.combined_summary.equity_micros
    )
    assert replay.live_llm_cost_micros == cand.live_llm_cost_micros

    # Wrong expected state_hash must fail closed with JournalReplayMismatchError
    with pytest.raises(JournalReplayMismatchError):
        replay_decision_journal(
            result.journal_path,
            bars,
            initial_cash_micros=config.initial_cash_micros,
            cost_model=config.cost_model,
            execution_config=config.execution_config,
            walk_forward_config=config.walk_forward_config,
            strategy_id=config.strategy_id,
            role="candidate",
            expected_state_hash="0" * 64,
        )


def test_decision_journal_tamper_and_symlink_rejected(tmp_path: Path) -> None:
    journal_path = tmp_path / "tamper.jsonl"
    with DecisionJournalWriter(journal_path, must_be_empty=True) as writer:
        writer.append(
            fold_id=0,
            asof_ts_us=datetime_to_utc_us(datetime(2025, 1, 2, 21, 0, tzinfo=UTC)),
            symbol="SPY",
            strategy_id="tamper-test",
            model="offline-mock-llm",
            model_version="v1",
            prompt_hash="b" * 64,
            input_hash="a" * 64,
            cache_key="c" * 64,
            cache_hit=False,
            budget="live",
            llm_outcome="ok",
            llm_cost_micros=100,
            llm_cost_detail="entry_seq=0",
            raw_output="{}",
            mlflow_run_id="run-tamper-test",
        )

    # Corrupt a byte in the JSONL file and verify fail-closed detection.
    raw = journal_path.read_text(encoding="utf-8")
    tampered = raw.replace('"llm_cost_micros":100', '"llm_cost_micros":101')
    journal_path.write_text(tampered, encoding="utf-8")
    with pytest.raises(JournalCorruptionError):
        read_decision_journal(journal_path)

    # Symlink target must be rejected fail-closed.
    target = tmp_path / "real.jsonl"
    target.write_text("", encoding="utf-8")
    symlink_path = tmp_path / "link.jsonl"
    symlink_path.symlink_to(target)
    with pytest.raises(JournalSecurityError):
        DecisionJournalWriter(symlink_path)
    with pytest.raises(JournalSecurityError):
        list(iter_decision_journal(symlink_path))


def test_decision_journal_over_10k_entries_no_cap_and_exact_replay(
    tmp_path: Path,
) -> None:
    """Fast regression test proving > 10,000 journal entries write and replay."""
    total_entries = 10_005
    journal_path = tmp_path / "over_10k_journal.jsonl"
    initial_cash = 100_000 * MICRO
    cost_model = CostModel(
        cost_model_version="v1",
        half_spread_bps_ppm=0,
        slippage_bps_ppm=0,
    )
    exec_cfg = ExecutionConfig()

    # Build 5 raw market bars so real orders/fills and LLM costs execute alongside
    # > 10,000 journal entries.
    t0 = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    bars: list[MarketBar] = []
    for day_idx in range(5):
        ts_open = datetime_to_utc_us(t0 + timedelta(days=day_idx))
        ts_close = datetime_to_utc_us(t0 + timedelta(days=day_idx, hours=6, minutes=30))
        price = (100 + day_idx) * MICRO
        bars.append(
            make_raw_bar(
                instrument_id="SPY",
                bar_ts_open=ts_open,
                bar_ts_close=ts_close,
                open_micros=price,
                high_micros=price + MICRO,
                low_micros=price - MICRO,
                close_micros=price + 500_000,
                volume_units=10_000 * MICRO,
            )
        )

    # Run reference PortfolioLedger directly to obtain ground-truth T7 hashes.
    ref_ledger = PortfolioLedger(
        initial_cash_micros=initial_cash,
        cost_model=cost_model,
        execution_config=exec_cfg,
    )
    buy_order = Order(
        client_order_id="over10k-buy-1",
        signal_id="sig-1",
        instrument_id="SPY",
        side="BUY",
        qty_units=10 * MICRO,
        order_type="MKT_NEXT_OPEN",
        created_asof_ts=bars[0].available_ts,
        earliest_fill_bar_ts=bars[1].bar_ts_open,
    )
    sell_order = Order(
        client_order_id="over10k-sell-1",
        signal_id="sig-2",
        instrument_id="SPY",
        side="SELL",
        qty_units=10 * MICRO,
        order_type="MKT_NEXT_OPEN",
        created_asof_ts=bars[2].available_ts,
        earliest_fill_bar_ts=bars[3].bar_ts_open,
    )

    ref_ledger.on_bar(bars[0], asof_ts=bars[0].available_ts)
    ref_ledger.record_llm_cost(
        1_250,
        bars[0].available_ts,
        model="offline-mock-llm",
        detail="fold=0;entry_seq=0",
    )
    ref_ledger.submit_order(buy_order)

    res_buy = ref_ledger.on_bar(bars[1], asof_ts=bars[1].available_ts)
    fill_buy = res_buy.fills
    assert len(fill_buy) == 1

    ref_ledger.on_bar(bars[2], asof_ts=bars[2].available_ts)
    ref_ledger.record_llm_cost(
        750,
        bars[2].available_ts,
        model="offline-mock-llm",
        detail="fold=0;entry_seq=10003",
    )
    ref_ledger.submit_order(sell_order)

    res_sell = ref_ledger.on_bar(bars[3], asof_ts=bars[3].available_ts)
    fill_sell = res_sell.fills
    assert len(fill_sell) == 1

    ref_ledger.on_bar(bars[4], asof_ts=bars[4].available_ts)

    expected_events_hash = ref_ledger.events_hash()
    expected_state_hash = ref_ledger.state_hash()

    # Stream 10,005 canonical hash-chained entries to disk (verifying no 10k cap).
    buy_order_canonical = buy_order.to_canonical()
    buy_fill_canonical = fill_buy[0].to_canonical()
    sell_order_canonical = sell_order.to_canonical()
    sell_fill_canonical = fill_sell[0].to_canonical()

    with DecisionJournalWriter(journal_path, must_be_empty=True) as writer:
        for seq in range(total_entries):
            if seq == 0:
                asof = bars[0].available_ts
                llm_cost = 1_250
                order_data = buy_order_canonical
                fill_data = None
                fills_data: tuple[Mapping[str, object], ...] = ()
            elif seq == 1:
                asof = bars[1].available_ts
                llm_cost = 0
                order_data = None
                fill_data = buy_fill_canonical
                fills_data = (buy_fill_canonical,)
            elif seq == total_entries - 2:
                asof = bars[2].available_ts
                llm_cost = 750
                order_data = sell_order_canonical
                fill_data = None
                fills_data = ()
            elif seq == total_entries - 1:
                asof = bars[3].available_ts
                llm_cost = 0
                order_data = None
                fill_data = sell_fill_canonical
                fills_data = (sell_fill_canonical,)
            else:
                asof = bars[1].available_ts
                llm_cost = 0
                order_data = None
                fill_data = None
                fills_data = ()

            writer.append(
                fold_id=0,
                asof_ts_us=asof,
                symbol="SPY",
                strategy_id="over-10k-strategy",
                model="offline-mock-llm",
                model_version="v1",
                prompt_hash="b" * 64,
                input_hash="a" * 64,
                cache_key="c" * 64,
                cache_hit=seq > 0,
                budget="live",
                llm_outcome="ok",
                llm_cost_micros=llm_cost,
                llm_cost_detail=f"fold=0;entry_seq={seq}" if llm_cost > 0 else "",
                raw_output='{"action":"HOLD"}',
                order=order_data,
                fill=fill_data,
                fills=fills_data,
                mlflow_run_id="run-over-10k",
            )
        assert writer.entry_count == total_entries

    # Streaming read must yield all 10,005 records without truncation.
    streamed_count = sum(1 for _ in iter_decision_journal(journal_path))
    assert streamed_count == total_entries

    # Full replay must match ground-truth ledger hashes byte-for-byte.
    replay = replay_decision_journal(
        journal_path,
        bars,
        initial_cash_micros=initial_cash,
        cost_model=cost_model,
        execution_config=exec_cfg,
        walk_forward_config=None,
        strategy_id="over-10k-strategy",
        expected_events_hash=expected_events_hash,
        expected_state_hash=expected_state_hash,
    )
    assert replay.verified is True
    assert replay.entries_replayed == total_entries
    assert replay.events_hash == expected_events_hash
    assert replay.state_hash == expected_state_hash
    assert replay.combined_summary.equity_micros == ref_ledger.snapshot().equity_micros
    assert replay.live_llm_cost_micros == 2_000


# ---------------------------------------------------------------------------
# 4. Strict int / bool Rejection Tests
# ---------------------------------------------------------------------------


def test_bool_rejected_where_int_expected_in_runner_and_journal() -> None:
    with pytest.raises(TypeError, match="seed"):
        EvalRunnerConfig(
            strategy_id="s",
            model_cutoff_date="2024-06-01",
            seed=True,
        )

    with pytest.raises(TypeError, match="initial_cash_micros"):
        EvalRunnerConfig(
            strategy_id="s",
            model_cutoff_date="2024-06-01",
            initial_cash_micros=True,
        )

    with pytest.raises(TypeError, match="entry_seq"):
        DecisionJournalRecord.create(
            entry_seq=True,
            fold_id=0,
            asof_ts_us=datetime_to_utc_us(datetime(2025, 1, 2, 21, 0, tzinfo=UTC)),
            symbol="SPY",
            strategy_id="s",
            model="m",
            model_version="v1",
            prompt_hash="b" * 64,
            input_hash="a" * 64,
            cache_key="c" * 64,
            cache_hit=False,
            budget="live",
            llm_outcome="ok",
            llm_cost_micros=0,
        )

    with pytest.raises(TypeError, match="llm_cost_micros"):
        DecisionJournalRecord.create(
            entry_seq=0,
            fold_id=0,
            asof_ts_us=datetime_to_utc_us(datetime(2025, 1, 2, 21, 0, tzinfo=UTC)),
            symbol="SPY",
            strategy_id="s",
            model="m",
            model_version="v1",
            prompt_hash="b" * 64,
            input_hash="a" * 64,
            cache_key="c" * 64,
            cache_hit=False,
            budget="live",
            llm_outcome="ok",
            llm_cost_micros=False,
        )


# ---------------------------------------------------------------------------
# 5. CLI `stocks eval` Offline Determinism & Journal Creation Tests
# ---------------------------------------------------------------------------


def test_cli_stocks_eval_offline_deterministic_and_creates_journal(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    out_a = tmp_path / "cli_a"
    out_b = tmp_path / "cli_b"

    args_common = [
        "--train-bars",
        "20",
        "--test-bars",
        "12",
        "--step-bars",
        "12",
        "--embargo-bars",
        "3",
        "--seed",
        "11",
    ]
    res_a = runner.invoke(
        app, ["stocks", "eval", "--output-dir", str(out_a), *args_common]
    )
    assert res_a.exit_code == 0, res_a.output
    payload_a = json.loads(res_a.output)

    res_b = runner.invoke(
        app, ["stocks", "eval", "--output-dir", str(out_b), *args_common]
    )
    assert res_b.exit_code == 0, res_b.output
    payload_b = json.loads(res_b.output)

    assert payload_a["replay_verified"] is True
    assert payload_a["journal_entries"] > 0
    assert payload_a["trial_registry"]["dsr_trial_count"] == 1
    assert set(payload_a["baselines"].keys()) == {
        "buy_and_hold",
        "simple_momentum",
        "seeded_random",
    }
    assert payload_a["candidate"] == payload_b["candidate"]
    assert payload_a["baselines"] == payload_b["baselines"]
    assert payload_a["events_hash"] == payload_b["events_hash"]
    assert payload_a["state_hash"] == payload_b["state_hash"]
    assert payload_a["journal_last_hash"] == payload_b["journal_last_hash"]
    assert payload_a["journal_entries"] == payload_b["journal_entries"]

    journal_file = Path(payload_a["journal_path"])
    registry_file = Path(payload_a["trial_registry"]["path"])
    assert journal_file.is_file()
    assert registry_file.is_file()
    assert len(read_decision_journal(journal_file)) == payload_a["journal_entries"]


def test_cli_stocks_eval_with_custom_fixture_and_stability(tmp_path: Path) -> None:
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "MSFT", "SPY"),
        session_count=85,
        start_after_date=date(2024, 6, 3),
    )
    fixture_path = tmp_path / "bars_fixture.json"
    fixture_payload = {
        "bars": [
            {
                "instrument_id": b.instrument_id,
                "bar_ts_open": b.bar_ts_open,
                "bar_ts_close": b.bar_ts_close,
                "open_micros": b.open_micros,
                "high_micros": b.high_micros,
                "low_micros": b.low_micros,
                "close_micros": b.close_micros,
                "volume_units": b.volume_units,
                "price_adjustment": "raw",
                "adjusted": False,
            }
            for b in bars
        ]
    }
    fixture_path.write_text(json.dumps(fixture_payload), encoding="utf-8")

    out_dir = tmp_path / "cli_fixture_out"
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "stocks",
            "eval",
            "--output-dir",
            str(out_dir),
            "--fixture",
            str(fixture_path),
            "--train-bars",
            "20",
            "--test-bars",
            "12",
            "--step-bars",
            "12",
            "--embargo-bars",
            "3",
            "--run-stability",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["replay_verified"] is True
    assert payload["candidate"]["stability"] is not None
    assert payload["candidate"]["stability"]["passed"] is True

    # Invalid fixture exits cleanly with code 1.
    bad_fixture = tmp_path / "bad.json"
    bad_fixture.write_text("not-valid-json", encoding="utf-8")
    res_bad = runner.invoke(
        app,
        [
            "stocks",
            "eval",
            "--output-dir",
            str(tmp_path / "bad_out"),
            "--fixture",
            str(bad_fixture),
        ],
    )
    assert res_bad.exit_code == 1


# ---------------------------------------------------------------------------
# 6. Architecture Boundary Guard Tests (ADR-2)
# ---------------------------------------------------------------------------

_FORBIDDEN_BROKER_EXECUTOR_SEGMENTS = frozenset(
    {
        "broker",
        "brokers",
        "executor",
        "executors",
        "execution",
        "alpaca",
        "ibkr",
        "polymarket",
        "swing_live",
        "order_router",
        "live_trader",
        "live_trading",
    }
)

_FORBIDDEN_LLM_EXTRA_MODULES = frozenset(
    {
        "ledger",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "urllib3",
        "openai",
        "anthropic",
        "boto3",
        "socket",
        "http",
    }
)

_FORBIDDEN_CALL_NAMES = frozenset(
    {
        "submit_live_order",
        "place_order",
        "cancel_live_order",
        "execute_order",
        "create_broker",
        "AlpacaBroker",
        "BrokerClient",
        "OrderExecutor",
    }
)


def _iter_python_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.py") if p.is_file())


def _extract_imported_modules(tree: ast.AST) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.append(node.module)
            for alias in node.names:
                if node.module:
                    modules.append(f"{node.module}.{alias.name}")
                else:
                    modules.append(alias.name)
        elif isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in ("import_module", "__import__") and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    modules.append(arg0.value)
    return modules


def _extract_called_names(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.append(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.append(node.func.attr)
    return names


@pytest.mark.parametrize("subpkg", ["llm", "risk", "eval"])
def test_adr2_no_broker_or_executor_imports_or_calls(subpkg: str) -> None:
    pkg_dir = _SRC_ROOT / subpkg
    py_files = _iter_python_files(pkg_dir)
    assert len(py_files) > 0, f"expected python files under {pkg_dir}"

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))

        for mod in _extract_imported_modules(tree):
            segments = {seg.lower() for seg in mod.split(".")}
            bad = segments & _FORBIDDEN_BROKER_EXECUTOR_SEGMENTS
            assert not bad, (
                f"ADR-2 violation in {py_file.relative_to(_REPO_ROOT)}: "
                f"forbidden broker/executor import {mod!r} (matched {sorted(bad)})"
            )

        for called in _extract_called_names(tree):
            assert called not in _FORBIDDEN_CALL_NAMES, (
                f"ADR-2 violation in {py_file.relative_to(_REPO_ROOT)}: "
                f"forbidden broker/executor call {called!r}"
            )


def test_adr2_llm_package_never_imports_ledger_or_network_clients() -> None:
    llm_dir = _SRC_ROOT / "llm"
    py_files = _iter_python_files(llm_dir)
    assert len(py_files) > 0

    for py_file in py_files:
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        for mod in _extract_imported_modules(tree):
            segments = {seg.lower() for seg in mod.split(".")}
            bad = segments & _FORBIDDEN_LLM_EXTRA_MODULES
            assert not bad, (
                f"ADR-2 violation in {py_file.relative_to(_REPO_ROOT)}: "
                f"llm module imports forbidden module {mod!r}"
            )


# ---------------------------------------------------------------------------
# 7. Code Review Regression Tests (Findings 1-4)
# ---------------------------------------------------------------------------


def test_same_bar_12_symbols_10pct_buy_cannot_exceed_100pct_gross_exposure(
    tmp_path: Path,
) -> None:
    """Finding 1a: open_orders notional is included in risk state on same bar."""
    symbols = (
        "SPY",
        "S01",
        "S02",
        "S03",
        "S04",
        "S05",
        "S06",
        "S07",
        "S08",
        "S09",
        "S10",
        "S11",
    )
    bars = generate_offline_eval_bars(
        symbols=symbols,
        session_count=30,
        start_after_date=date(2024, 6, 3),
    )

    def _always_buy_10pct(request: LLMRequest) -> TransportResponse:
        sym = str(request.input_payload["symbol"])
        strategy_id = str(request.input_payload["strategy_id"])
        payload: dict[str, object] = {
            "asof_ts_us": request.asof_ts_us,
            "confidence_bps": 9000,
            "rationale": f"buy 10% {sym}",
            "side": "BUY",
            "signal_id": f"buy10-{request.cache_key[:16]}",
            "strategy_id": strategy_id,
            "symbol": sym,
            "target_weight_bps": 1000,
        }
        return TransportResponse(
            raw_output=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            cost_micros=0,
            latency_seconds=0.0,
        )

    client = LLMSignalClient(
        transport=OfflineMockTransport(responder=_always_buy_10pct, is_free=True),
        billing_clock=lambda: bars[-1].available_ts,
    )
    config = EvalRunnerConfig(
        strategy_id="gross-cap-regression",
        model_cutoff_date="2024-06-01",
        seed=5,
        initial_cash_micros=100_000 * MICRO,
        walk_forward_config=WalkForwardConfig(
            mode="rolling",
            train_bars=15,
            test_bars=6,
            step_bars=6,
            embargo_bars=2,
            max_horizon_bars=2,
        ),
        cost_model=CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=0,
            slippage_bps_ppm=0,
        ),
        risk_config=RiskConfig(
            max_position_bps=1_000,
            max_gross_exposure_bps=10_000,
        ),
        momentum_config=SimpleMomentumConfig(
            lookback_bars=10,
            skip_bars=1,
            rebalance_every_bars=3,
        ),
        symbols=symbols,
    )

    result = run_evaluation(
        bars,
        config=config,
        journal_path=tmp_path / "gross_cap_journal.jsonl",
        llm_client=client,
    )

    records = read_decision_journal(result.journal_path)
    first_fold_ts = min(rec.asof_ts_us for rec in records if rec.fold_id == 0)
    first_bar_records = [
        rec for rec in records if rec.fold_id == 0 and rec.asof_ts_us == first_fold_ts
    ]
    assert len(first_bar_records) == 12

    approved = [rec for rec in first_bar_records if rec.order is not None]
    rejected = [rec for rec in first_bar_records if rec.order is None]
    assert len(approved) == 10
    assert len(rejected) == 2
    for rec in rejected:
        assert rec.risk_verdict is not None
        assert rec.risk_verdict["status"] == "REJECTED"
        reasons = rec.risk_verdict["reasons"]
        assert isinstance(reasons, (list, tuple))
        assert "MAX_GROSS_EXPOSURE" in reasons

    # Verify total approved notional on bar 0 <= 100% of initial equity
    total_approved_notional = sum(
        int(rec.risk_verdict["approved_notional_micros"])  # type: ignore[index,arg-type]
        for rec in approved
        if rec.risk_verdict is not None
    )
    assert total_approved_notional <= config.initial_cash_micros

    # Replay must still verify 100% byte-identical hashes
    replay = replay_decision_journal(
        result.journal_path,
        bars,
        initial_cash_micros=config.initial_cash_micros,
        cost_model=config.cost_model,
        execution_config=config.execution_config,
        walk_forward_config=config.walk_forward_config,
        strategy_id=config.strategy_id,
        expected_events_hash=result.events_hash,
        expected_state_hash=result.state_hash,
    )
    assert replay.verified is True


def test_cross_symbol_llm_response_rejected_out_of_mandate_and_respects_10pct_cap(
    tmp_path: Path,
) -> None:
    """Finding 1b: AAPL/MSFT requests returning BUY 10% SPY are out_of_mandate."""
    symbols = ("AAPL", "MSFT", "SPY")
    bars = generate_offline_eval_bars(
        symbols=symbols,
        session_count=30,
        start_after_date=date(2024, 6, 3),
    )

    def _always_target_spy(request: LLMRequest) -> TransportResponse:
        strategy_id = str(request.input_payload["strategy_id"])
        # Maliciously/erroneously always emit BUY 10% SPY regardless of requested sym.
        payload: dict[str, object] = {
            "asof_ts_us": request.asof_ts_us,
            "confidence_bps": 9000,
            "rationale": "always target SPY",
            "side": "BUY",
            "signal_id": f"spy-hijack-{request.cache_key[:16]}",
            "strategy_id": strategy_id,
            "symbol": "SPY",
            "target_weight_bps": 1000,
        }
        return TransportResponse(
            raw_output=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            cost_micros=0,
            latency_seconds=0.0,
        )

    client = LLMSignalClient(
        transport=OfflineMockTransport(responder=_always_target_spy, is_free=True),
        billing_clock=lambda: bars[-1].available_ts,
    )
    config = EvalRunnerConfig(
        strategy_id="symbol-mandate-regression",
        model_cutoff_date="2024-06-01",
        seed=5,
        initial_cash_micros=100_000 * MICRO,
        walk_forward_config=WalkForwardConfig(
            mode="rolling",
            train_bars=15,
            test_bars=6,
            step_bars=6,
            embargo_bars=2,
            max_horizon_bars=2,
        ),
        cost_model=CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=0,
            slippage_bps_ppm=0,
        ),
        risk_config=RiskConfig(
            max_position_bps=1_000,
            max_gross_exposure_bps=10_000,
        ),
        momentum_config=SimpleMomentumConfig(
            lookback_bars=10,
            skip_bars=1,
            rebalance_every_bars=3,
        ),
        symbols=symbols,
    )

    result = run_evaluation(
        bars,
        config=config,
        journal_path=tmp_path / "symbol_mandate_journal.jsonl",
        llm_client=client,
    )

    records = read_decision_journal(result.journal_path)
    mismatched_records = [rec for rec in records if rec.symbol in ("AAPL", "MSFT")]
    spy_records = [rec for rec in records if rec.symbol == "SPY"]
    assert len(mismatched_records) > 0
    assert len(spy_records) > 0

    for rec in mismatched_records:
        assert rec.llm_outcome == "out_of_mandate"
        assert rec.signal is None
        assert rec.risk_verdict is None
        assert rec.order is None

    # SPY itself can be entered once up to <= 10% and never pushed above 10%
    first_fold_ts = min(rec.asof_ts_us for rec in spy_records if rec.fold_id == 0)
    first_spy = [
        rec
        for rec in spy_records
        if rec.fold_id == 0 and rec.asof_ts_us == first_fold_ts
    ]
    assert len(first_spy) == 1
    assert first_spy[0].order is not None
    assert first_spy[0].order["instrument_id"] == "SPY"

    # Across every fold, SPY never exceeds 10% of equity (subsequent 10% BUYs rejected)
    fold0_spy_orders = [
        rec for rec in spy_records if rec.fold_id == 0 and rec.order is not None
    ]
    assert len(fold0_spy_orders) == 1


def test_cross_fold_latching_halt_and_peak_equity_preserved(tmp_path: Path) -> None:
    """Finding 2: -10% drawdown HALT latched in fold 0 blocks entries in fold 1."""
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "SPY"),
        session_count=55,
        start_after_date=date(2024, 6, 3),
    )

    # Fold 0 first call incurs an 11% live LLM cost (11,000 USD on 100,000 USD equity),
    # driving equity down -11% below peak_equity and triggering latching HALT in fold 0.
    # Subsequent calls in fold 0 and fold 1 cost 0 and emit BUY 10% signals.
    def _drawdown_then_buy(request: LLMRequest) -> TransportResponse:
        sym = str(request.input_payload["symbol"])
        strategy_id = str(request.input_payload["strategy_id"])
        fold_id = int(request.input_payload["fold_id"])  # type: ignore[arg-type]
        cash = int(request.input_payload["cash_micros"])  # type: ignore[arg-type]
        # Charge $11,000 live LLM cost once on the first decision of fold 0
        # so drawdown breaches -10% immediately in fold 0.
        cost = 11_000 * MICRO if (fold_id == 0 and cash == 100_000 * MICRO) else 0
        payload: dict[str, object] = {
            "asof_ts_us": request.asof_ts_us,
            "confidence_bps": 9000,
            "rationale": f"buy attempt fold {fold_id}",
            "side": "BUY",
            "signal_id": f"halt-test-{request.cache_key[:16]}",
            "strategy_id": strategy_id,
            "symbol": sym,
            "target_weight_bps": 1000,
        }
        return TransportResponse(
            raw_output=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            cost_micros=cost,
            latency_seconds=0.0,
        )

    client = LLMSignalClient(
        transport=OfflineMockTransport(responder=_drawdown_then_buy, is_free=False),
        budget_enforcer=LLMBudgetEnforcer(
            BudgetConfig(monthly_cap_micros=50_000 * MICRO)
        ),
        billing_clock=lambda: bars[-1].available_ts,
    )
    config = EvalRunnerConfig(
        strategy_id="cross-fold-halt-regression",
        model_cutoff_date="2024-06-01",
        estimated_cost_micros=1,
        seed=5,
        initial_cash_micros=100_000 * MICRO,
        walk_forward_config=WalkForwardConfig(
            mode="rolling",
            train_bars=20,
            test_bars=10,
            step_bars=10,
            embargo_bars=3,
            max_horizon_bars=3,
        ),
        cost_model=CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=0,
            slippage_bps_ppm=0,
        ),
        risk_config=RiskConfig(
            halt_drawdown_bps=1_000,
        ),
        momentum_config=SimpleMomentumConfig(
            lookback_bars=10,
            skip_bars=1,
            rebalance_every_bars=5,
        ),
        symbols=("AAPL", "SPY"),
    )

    result = run_evaluation(
        bars,
        config=config,
        journal_path=tmp_path / "cross_fold_halt_journal.jsonl",
        llm_client=client,
    )
    assert len(result.candidate.walk_forward.folds) >= 2

    records = read_decision_journal(result.journal_path)
    fold0_records = [rec for rec in records if rec.fold_id == 0]
    fold1_records = [rec for rec in records if rec.fold_id == 1]
    assert len(fold0_records) > 0
    assert len(fold1_records) > 0

    # HALT latched in fold 0 and remained latched throughout fold 1 (zero entries)
    assert any(
        rec.risk_verdict is not None and rec.risk_verdict["status"] == "HALTED"
        for rec in fold0_records
    )
    for rec in fold1_records:
        assert rec.order is None
        assert rec.risk_verdict is not None
        assert rec.risk_verdict["status"] == "HALTED"
        reasons = rec.risk_verdict["reasons"]
        assert isinstance(reasons, (list, tuple))
        assert "HALTED_DRAWDOWN" in reasons


def test_cli_stocks_eval_rerun_same_output_dir_does_not_mutate_trial_registry(
    tmp_path: Path,
) -> None:
    """Finding 3: re-running stocks eval into an existing dir fails cleanly."""
    runner = CliRunner()
    out_dir = tmp_path / "rerun_guard"
    args = [
        "stocks",
        "eval",
        "--output-dir",
        str(out_dir),
        "--train-bars",
        "20",
        "--test-bars",
        "12",
        "--step-bars",
        "12",
        "--embargo-bars",
        "3",
        "--seed",
        "7",
    ]

    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    registry_path = out_dir / "trial_registry.jsonl"
    journal_path = out_dir / "decision_journal.jsonl"
    assert registry_path.is_file()
    assert journal_path.is_file()
    original_registry_bytes = registry_path.read_bytes()
    original_journal_bytes = journal_path.read_bytes()

    # Re-run into the exact same directory: must fail cleanly with zero mutations.
    second = runner.invoke(app, args)
    assert second.exit_code == 1
    assert registry_path.read_bytes() == original_registry_bytes
    assert journal_path.read_bytes() == original_journal_bytes

    # Even if journal is removed while trial_registry remains, re-run must fail
    # before writing to trial_registry or creating a new journal.
    journal_path.unlink()
    third = runner.invoke(app, args)
    assert third.exit_code == 1
    assert registry_path.read_bytes() == original_registry_bytes
    assert not journal_path.exists()

    # Conversely, if trial_registry is removed while journal remains, re-run must
    # fail before creating a partial trial_registry.
    journal_path.write_bytes(original_journal_bytes)
    registry_path.unlink()
    fourth = runner.invoke(app, args)
    assert fourth.exit_code == 1
    assert not registry_path.exists()
    assert journal_path.read_bytes() == original_journal_bytes


def test_mlflow_run_id_consistent_between_journal_logger_and_result(
    tmp_path: Path,
) -> None:
    """Finding 4: mlflow_run_id is identical across journal, logger, events, result."""
    bars = generate_offline_eval_bars(
        symbols=("AAPL", "SPY"),
        session_count=55,
        start_after_date=date(2024, 6, 3),
    )

    # Case A: logger provides server-assigned run_id via start_run() before loop.
    logger_a = _RecordingMlflowLogger(server_run_prefix="mlflow-srv-run")
    registry_a = InMemoryTrialRegistry()
    config_a = _make_config(
        stability_config=None,
        estimated_cost_micros=0,
        trial_key="trial-runid-consistent",
    )
    res_a = run_evaluation(
        bars,
        config=config_a,
        journal_path=tmp_path / "run_a_journal.jsonl",
        llm_client=_make_llm_client(
            tmp_path / "run_a", cost_micros=0, billing_ts_us=bars[-1].available_ts
        ),
        registry=registry_a,
        mlflow_logger=logger_a,
    )

    expected_run_id = "mlflow-srv-run-1"
    assert res_a.candidate.mlflow_run_id == expected_run_id
    journal_a = read_decision_journal(res_a.journal_path)
    assert len(journal_a) > 0
    assert {rec.mlflow_run_id for rec in journal_a} == {expected_run_id}
    cand_logged = [run_id for run_id, _, _, is_llm in logger_a.runs if is_llm]
    assert cand_logged == [expected_run_id]
    cand_trial_ids = set(res_a.candidate.trial_ids)
    cand_linked_events = [
        ev
        for ev in registry_a.events
        if ev["trial_id"] in cand_trial_ids
        and ev["event"] in ("mlflow_linked", "finished")
    ]
    assert len(cand_linked_events) > 0
    assert {ev["mlflow_run_id"] for ev in cand_linked_events} == {expected_run_id}

    # Case B: logger returning a different run_id than journaled must fail closed.
    def _mismatched_logger(
        *,
        experiment_id: str,
        params: Mapping[str, str],
        metrics: Mapping[str, float],
        trial_id: int | None,
        is_llm: bool,
        run_id: str | None = None,
    ) -> str:
        if is_llm:
            return "drifted-different-run-id"
        return run_id or "baseline-run"

    with pytest.raises(ValueError, match="different run_id"):
        run_evaluation(
            bars,
            config=config_a,
            journal_path=tmp_path / "run_b_journal.jsonl",
            llm_client=_make_llm_client(
                tmp_path / "run_b", cost_micros=0, billing_ts_us=bars[-1].available_ts
            ),
            mlflow_logger=_mismatched_logger,
        )


def _long_ledger_snapshot() -> LedgerSnapshot:
    held_qty = 80 * MICRO
    mark_px = 100 * MICRO
    notional = 8_000 * MICRO
    cash = 92_000 * MICRO
    return LedgerSnapshot(
        asof_ts=1_760_000_000_000_000,
        event_seq=1,
        initial_cash_micros=100_000 * MICRO,
        cash_micros=cash,
        positions_value_micros=notional,
        equity_micros=100_000 * MICRO,
        realized_pnl_micros=0,
        unrealized_pnl_micros=0,
        gross_realized_pnl_micros=0,
        gross_unrealized_pnl_micros=0,
        fees_total_micros=0,
        slippage_total_micros=0,
        llm_cost_total_micros=0,
        positions=(
            Position(
                instrument_id="AAPL",
                qty_units=held_qty,
                cost_basis_micros=notional,
                gross_cost_basis_micros=notional,
            ),
        ),
        open_orders=(),
        last_mark_micros={"AAPL": mark_px},
    )


def test_runner_partial_quantity_sell_approved_oversell_rejected() -> None:
    snapshot = _long_ledger_snapshot()
    state = _build_portfolio_risk_state(
        snapshot,
        peak_equity_micros=snapshot.equity_micros,
        day_start_equity_micros=snapshot.equity_micros,
    )
    assert state.positions_quantity_micros["AAPL"] == 80 * MICRO
    quote = QuoteSnapshot(
        symbol="AAPL",
        price_micros=100 * MICRO,
        quote_ts_us=1_760_000_000_000_000,
        source="pit_bar",
    )
    partial = DeterministicRiskLayer().evaluate(
        Signal(
            symbol="AAPL",
            side=SignalSide.SELL,
            asof_ts_us=1_760_000_000_000_000,
            strategy_id="strat-1",
            signal_id="runner-partial-qty",
            quantity_micros=40 * MICRO,
        ),
        state,
        quote,
        now_ts_us=1_760_000_000_000_000,
    )
    assert partial.status is RiskStatus.APPROVED
    oversell = DeterministicRiskLayer().evaluate(
        Signal(
            symbol="AAPL",
            side=SignalSide.SELL,
            asof_ts_us=1_760_000_000_000_000,
            strategy_id="strat-1",
            signal_id="runner-oversell-qty",
            quantity_micros=80 * MICRO + 1,
        ),
        state,
        quote,
        now_ts_us=1_760_000_000_000_000,
    )
    assert oversell.status is RiskStatus.REJECTED
    assert oversell.approved is False
