"""T14 MLflow whitelist tests for P3-4 cutoff & stability parameters and metrics."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.eval.cutoff import evaluate_cutoff_guard
from jev_trading_lab.eval.mlflow_params import (
    ALL_MLFLOW_PARAM_KEYS,
    CUTOFF_PARAM_KEYS,
    EVAL_MLFLOW_METRIC_KEYS,
    MLFLOW_METRIC_KEYS,
    MLFLOW_PARAM_KEYS,
    OPTIONAL_EVAL_PARAM_KEYS,
    STABILITY_PARAM_KEYS,
    MlflowParams,
    build_eval_mlflow_metrics,
    build_eval_mlflow_params,
    validate_logged_metrics,
    validate_logged_params,
    validate_mlflow_param_mapping,
)
from jev_trading_lab.eval.stability import StabilityConfig, run_stability_check
from jev_trading_lab.ledger import ClosedTrade
from jev_trading_lab.llm.client import (
    LLMRequest,
    LLMSignalClient,
    OfflineMockTransport,
    TransportResponse,
)

_EXPECTED_NEW_FIELDS = frozenset(
    {
        "model_cutoff_date",
        "post_cutoff_months",
        "post_cutoff_trades",
        "llm_signal_agreement",
        "stability_reruns",
        "stability_decisions",
    }
)


def _base_mapping(**overrides: object) -> dict[str, object]:
    raw: dict[str, object] = {
        "strategy_id": "llm-swing",
        "strategy_version": "1",
        "git_commit": "c5bd523",
        "data_snapshot_hash": "snap-2026",
        "model_name": "mock-llm",
        "model_version": "v1",
        "prompt_hash": "prompt-sha",
        "cost_model_version": "cost-v1",
        "thresholds_version": "v1",
        "window_start": "2025-01-02",
        "window_end": "2026-02-01",
        "seed": 42,
    }
    raw.update(overrides)
    return raw


def test_whitelist_key_sets_contain_all_six_eval_fields() -> None:
    assert OPTIONAL_EVAL_PARAM_KEYS == _EXPECTED_NEW_FIELDS
    assert CUTOFF_PARAM_KEYS == frozenset(
        {"model_cutoff_date", "post_cutoff_months", "post_cutoff_trades"}
    )
    assert STABILITY_PARAM_KEYS == frozenset(
        {"llm_signal_agreement", "stability_reruns", "stability_decisions"}
    )
    assert ALL_MLFLOW_PARAM_KEYS == MLFLOW_PARAM_KEYS | _EXPECTED_NEW_FIELDS
    assert EVAL_MLFLOW_METRIC_KEYS == (_EXPECTED_NEW_FIELDS - {"model_cutoff_date"})
    assert EVAL_MLFLOW_METRIC_KEYS <= MLFLOW_METRIC_KEYS


def test_all_six_new_params_round_trip_and_validate() -> None:
    raw = _base_mapping(
        model_cutoff_date="2025-01-01T00:00:00Z",
        post_cutoff_months=13,
        post_cutoff_trades=115,
        llm_signal_agreement=Decimal("0.92"),
        stability_reruns=5,
        stability_decisions=50,
    )
    parsed = validate_mlflow_param_mapping(raw, is_llm=True)
    exported = parsed.to_mlflow_params()

    assert set(exported.keys()) == ALL_MLFLOW_PARAM_KEYS
    assert exported["model_cutoff_date"] == "2025-01-01T00:00:00Z"
    assert exported["post_cutoff_months"] == "13"
    assert exported["post_cutoff_trades"] == "115"
    assert exported["llm_signal_agreement"] == "0.92"
    assert exported["stability_reruns"] == "5"
    assert exported["stability_decisions"] == "50"
    assert validate_logged_params(exported, is_llm=True) == exported

    # Pure calendar date form also accepted and round-trips cleanly.
    raw_date = _base_mapping(model_cutoff_date=date(2025, 1, 1))
    parsed_date = validate_mlflow_param_mapping(raw_date, is_llm=True)
    exported_date = parsed_date.to_mlflow_params()
    assert exported_date["model_cutoff_date"] == "2025-01-01"
    assert validate_logged_params(exported_date, is_llm=True) == exported_date


def test_llm_runs_require_model_cutoff_date_everywhere() -> None:
    raw_no_cutoff = _base_mapping()

    # Non-LLM succeeds without model_cutoff_date
    baseline = validate_mlflow_param_mapping(raw_no_cutoff, is_llm=False)
    assert set(baseline.to_mlflow_params().keys()) == MLFLOW_PARAM_KEYS

    # LLM fails closed without model_cutoff_date in all three entry points
    with pytest.raises(ValueError, match="model_cutoff_date"):
        validate_mlflow_param_mapping(raw_no_cutoff, is_llm=True)

    with pytest.raises(ValueError, match="model_cutoff_date"):
        validate_logged_params(baseline.to_mlflow_params(), is_llm=True)

    with pytest.raises(ValueError, match="model_cutoff_date"):
        MlflowParams(
            strategy_id="llm-swing",
            strategy_version="1",
            git_commit="c5bd523",
            data_snapshot_hash="snap",
            model_name="mock-llm",
            model_version="v1",
            prompt_hash="prompt",
            cost_model_version="cost-v1",
            thresholds_version="v1",
            window_start=date(2025, 1, 2),
            window_end=date(2026, 2, 1),
            seed=42,
            is_llm=True,
        )


@pytest.mark.parametrize(
    "overrides",
    (
        {"model_cutoff_date": datetime(2025, 1, 1, 0, 0)},  # naive datetime
        {
            "model_cutoff_date": datetime(
                2025, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=2))
            )
        },
        {"model_cutoff_date": "2025-01-01T00:00:00"},  # naive ISO string
        {"model_cutoff_date": "2025-01-01T00:00:00+02:00"},
        {"model_cutoff_date": None},
        {"model_cutoff_date": True},
        {"post_cutoff_months": True},
        {"post_cutoff_months": -1},
        {"post_cutoff_months": 12.5},
        {"post_cutoff_trades": False},
        {"post_cutoff_trades": -1},
        {"llm_signal_agreement": True},
        {"llm_signal_agreement": -0.01},
        {"llm_signal_agreement": 1.01},
        {"llm_signal_agreement": math.nan},
        {"llm_signal_agreement": math.inf},
        {"stability_reruns": True},
        {"stability_reruns": 1},
        {"stability_decisions": False},
        {"stability_decisions": -1},
    ),
)
def test_invalid_cutoff_and_stability_param_values_rejected(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        validate_mlflow_param_mapping(_base_mapping(**overrides))


def test_unknown_and_secret_keys_rejected_strict_t14() -> None:
    raw = _base_mapping(model_cutoff_date="2025-01-01")
    with pytest.raises(ValueError, match="whitelist"):
        validate_mlflow_param_mapping({**raw, "extra_eval_flag": "1"}, is_llm=True)
    with pytest.raises(ValueError, match="secret"):
        validate_mlflow_param_mapping({**raw, "openai_api_key": "x"}, is_llm=True)

    exported = validate_mlflow_param_mapping(raw, is_llm=True).to_mlflow_params()
    with pytest.raises(ValueError, match="whitelist"):
        validate_logged_params({**exported, "unlisted_key": "val"}, is_llm=True)
    with pytest.raises(ValueError, match="secret"):
        validate_logged_params({**exported, "db_password": "val"}, is_llm=True)

    # Malformed logged strings for optional eval keys also fail closed
    for key, bad_val in (
        ("model_cutoff_date", "2025-01-01T12:00:00"),
        ("post_cutoff_months", "-1"),
        ("post_cutoff_trades", "12.5"),
        ("stability_reruns", "1"),
        ("stability_decisions", "abc"),
        ("llm_signal_agreement", "1.5"),
        ("llm_signal_agreement", "NaN"),
    ):
        with pytest.raises(ValueError):
            validate_logged_params({**exported, key: bad_val}, is_llm=True)


def test_validate_logged_metrics_whitelists_eval_metrics_and_rejects_unknowns() -> None:
    good = validate_logged_metrics(
        {
            "post_cutoff_months": 12,
            "post_cutoff_trades": 100,
            "llm_signal_agreement": Decimal("0.85"),
            "stability_reruns": 5,
            "stability_decisions": 50,
            "sharpe": 1.25,
        }
    )
    assert good == {
        "llm_signal_agreement": 0.85,
        "post_cutoff_months": 12.0,
        "post_cutoff_trades": 100.0,
        "sharpe": 1.25,
        "stability_decisions": 50.0,
        "stability_reruns": 5.0,
    }

    with pytest.raises(ValueError, match="whitelist"):
        validate_logged_metrics({"unlisted_metric": 1.0})
    with pytest.raises(ValueError, match="secret"):
        validate_logged_metrics({"api_token": 1.0})

    for bad_metrics in (
        {"llm_signal_agreement": True},
        {"llm_signal_agreement": 1.5},
        {"llm_signal_agreement": -0.1},
        {"llm_signal_agreement": math.nan},
        {"post_cutoff_months": 12.5},
        {"post_cutoff_months": -1},
        {"post_cutoff_trades": True},
        {"stability_reruns": 1},
        {"stability_decisions": -1},
    ):
        with pytest.raises(ValueError):
            validate_logged_metrics(bad_metrics)


def test_eval_mlflow_builders_bridge_cutoff_and_stability_reports() -> None:
    cutoff = datetime(2025, 1, 1, tzinfo=UTC)
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = datetime(2026, 2, 2, tzinfo=UTC)
    trades = tuple(
        ClosedTrade(
            trade_id=f"t-{idx}",
            instrument_id="SPY",
            entry_ts=datetime_to_utc_us(start + timedelta(days=idx * 2)),
            exit_ts=datetime_to_utc_us(start + timedelta(days=idx * 2, hours=4)),
            qty_units=1_000_000,
            entry_cost_micros=100_000_000,
            entry_gross_cost_micros=100_000_000,
            exit_proceeds_micros=100_050_000,
            fees_micros=1_000,
            realized_pnl_micros=49_000,
            gross_realized_pnl_micros=50_000,
            bars_held=1,
            exit_reason="signal",
        )
        for idx in range(100)
    )
    cutoff_result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=start,
        window_end=end,
        trades=trades,
        model_cutoff_date=cutoff,
    )
    assert cutoff_result.passed is True

    asof = datetime_to_utc_us(start)
    reqs = tuple(
        LLMRequest(
            model="mock-llm",
            model_version="v1",
            prompt="Emit signal",
            input_payload={"symbol": "SPY", "i": idx},
            asof_ts_us=asof + idx * 1_000_000,
        )
        for idx in range(50)
    )
    client = LLMSignalClient(
        transport=OfflineMockTransport(
            responder=lambda req: TransportResponse(
                raw_output=json.dumps(
                    {
                        "symbol": "SPY",
                        "side": "BUY",
                        "asof_ts_us": req.asof_ts_us,
                        "strategy_id": "llm-swing",
                        "signal_id": f"s-{req.cache_key[:8]}",
                        "target_notional_micros": 10_000_000,
                    }
                )
            ),
            is_free=True,
        )
    )
    stability_report = run_stability_check(
        client,
        reqs,
        config=StabilityConfig(),
        billing_ts_us=asof,
    )
    assert stability_report.passed is True

    base = validate_mlflow_param_mapping(_base_mapping(), is_llm=False)
    enriched = build_eval_mlflow_params(
        base,
        cutoff_result=cutoff_result,
        stability_report=stability_report,
    )
    logged_params = validate_logged_params(enriched.to_mlflow_params(), is_llm=True)
    assert logged_params["model_cutoff_date"] == "2025-01-01T00:00:00Z"
    assert logged_params["post_cutoff_months"] == "13"
    assert logged_params["post_cutoff_trades"] == "100"
    assert logged_params["llm_signal_agreement"] == "1"
    assert logged_params["stability_reruns"] == "5"
    assert logged_params["stability_decisions"] == "50"

    logged_metrics = build_eval_mlflow_metrics(
        cutoff_result=cutoff_result,
        stability_report=stability_report,
    )
    assert logged_metrics == {
        "llm_signal_agreement": 1.0,
        "post_cutoff_months": 13.0,
        "post_cutoff_trades": 100.0,
        "stability_decisions": 50.0,
        "stability_reruns": 5.0,
    }


def test_build_eval_mlflow_params_rejects_is_llm_false_override() -> None:
    cutoff = datetime(2025, 1, 1, tzinfo=UTC)
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = datetime(2026, 2, 2, tzinfo=UTC)
    llm_cutoff_result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=start,
        window_end=end,
        trades=(),
        model_cutoff_date=cutoff,
    )
    base_non_llm = validate_mlflow_param_mapping(_base_mapping(), is_llm=False)

    # Cannot downgrade cutoff_result.is_llm=True with explicit is_llm=False.
    with pytest.raises(ValueError, match="is_llm=False"):
        build_eval_mlflow_params(
            base_non_llm,
            cutoff_result=llm_cutoff_result,
            is_llm=False,
        )

    # Cannot downgrade base.is_llm=True with explicit is_llm=False.
    base_llm = validate_mlflow_param_mapping(
        _base_mapping(model_cutoff_date="2025-01-01"),
        is_llm=True,
    )
    baseline_cutoff_result = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2022, 1, 3, tzinfo=UTC),
        window_end=datetime(2024, 1, 3, tzinfo=UTC),
        trades=(),
    )
    with pytest.raises(ValueError, match="is_llm=False"):
        build_eval_mlflow_params(
            base_llm,
            cutoff_result=baseline_cutoff_result,
            is_llm=False,
        )

    # Tightening non-LLM base + non-LLM cutoff_result with is_llm=True enforces
    # model_cutoff_date fail-closed.
    with pytest.raises(ValueError, match="model_cutoff_date"):
        build_eval_mlflow_params(
            base_non_llm,
            cutoff_result=baseline_cutoff_result,
            is_llm=True,
        )

    # Default (is_llm=None) preserves effective_is_llm=True from cutoff_result.
    enriched = build_eval_mlflow_params(
        base_non_llm,
        cutoff_result=llm_cutoff_result,
    )
    assert enriched.is_llm is True
    assert enriched.model_cutoff_date == cutoff
