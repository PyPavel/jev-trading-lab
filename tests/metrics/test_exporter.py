"""P1 exporter names, histogram buckets, and MLflow parity."""

from __future__ import annotations

import re
import socket
import urllib.request
from datetime import date
from pathlib import Path

import pytest

from jev_trading_lab.exporter import (
    P1_METRIC_NAMES,
    QUOTE_AGE_BUCKETS,
    MetricsExporter,
    mlflow_metric_values,
    serve,
)
from jev_trading_lab.mlflow_params import MlflowParams

_YAML = Path(__file__).parents[2] / "docs" / "metrics_dictionary.yaml"
_FORBIDDEN = (
    "brier",
    "brier_market",
    "log_loss",
    "resolved_markets",
    "delta_brier",
    "PortfolioLedger",
)


def _yaml_names(phase: int | None = None) -> set[str]:
    names: set[str] = set()
    for line in _YAML.read_text().splitlines():
        match = re.search(r"\{name:\s*([a-z0-9_]+).*phase:\s*(\d+)", line)
        if match is None:
            continue
        if phase is None or int(match.group(2)) == phase:
            names.add(match.group(1))
    return names


def test_every_p1_name_is_exported_and_present_in_the_dictionary() -> None:
    runtime_p1 = set()
    in_runtime = False
    for line in _YAML.read_text().splitlines():
        if line.startswith("runtime:"):
            in_runtime = True
        if in_runtime and "phase: 1" in line:
            match = re.search(r"name:\s*([a-z0-9_]+)", line)
            assert match is not None
            runtime_p1.add(match.group(1))
    assert runtime_p1 == P1_METRIC_NAMES
    assert P1_METRIC_NAMES <= _yaml_names()
    exporter = MetricsExporter()
    text = exporter.render()
    for name in P1_METRIC_NAMES:
        assert f"trader_{name}" in text
    for forbidden in _FORBIDDEN:
        assert forbidden not in text
        assert not hasattr(exporter, forbidden)


def test_histogram_buckets_are_exact() -> None:
    exporter = MetricsExporter()
    exporter.observe_quote_age("stocks", 7)
    text = exporter.render()
    for bound in QUOTE_AGE_BUCKETS:
        label = f'trader_quote_age_seconds_bucket{{le="{bound:.1f}",venue="stocks"}}'
        assert label in text
    assert 'le="+Inf"' in text
    assert tuple(QUOTE_AGE_BUCKETS) == (1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0)


def test_mlflow_and_prometheus_share_the_usd_boundary() -> None:
    exporter = MetricsExporter()
    micros = 2_500_000
    mlflow_metrics = mlflow_metric_values(llm_cost_micros=micros)
    exported = exporter.add_llm_cost_micros("jev", "live", micros)
    assert mlflow_metrics == {"llm_cost_total_usd": 2.5}
    assert exported == mlflow_metrics["llm_cost_total_usd"]
    text = exporter.render()
    assert 'trader_llm_cost_usd_total{budget="live",model="jev"} 2.5' in text
    params = MlflowParams(
        strategy_id="swing",
        strategy_version="1",
        git_commit="abc",
        data_snapshot_hash="snap",
        model_name="jev",
        model_version="1",
        prompt_hash="prompt",
        cost_model_version="cost-1",
        window_start=date(2026, 1, 1),
        window_end=date(2026, 6, 1),
        seed=7,
    ).to_mlflow_params()
    assert params["model_name"] == "jev"
    assert all(type(value) is str for value in params.values())


def test_select_only_row_count_and_other_p1_samples() -> None:
    seen: list[str] = []

    def query(sql: str) -> str:
        seen.append(sql)
        return "4"

    exporter = MetricsExporter()
    exporter.set_halt(True)
    exporter.set_heartbeat(1_700_000_000)
    exporter.add_collector_error("kalshi", "timeout")
    exporter.set_collector_success("kalshi", 1_700_000_100)
    assert exporter.refresh_trial_registry_rows(query) == 4
    assert seen == ["SELECT count(*)::bigint FROM public.trial_registry"]
    text = exporter.render()
    assert "trader_halt_state 1.0" in text
    match = re.search(r"^trader_heartbeat_timestamp_seconds (\S+)$", text, re.M)
    assert match is not None
    assert float(match.group(1)) == 1_700_000_000
    assert 'trader_collector_errors_total{reason="timeout",venue="kalshi"} 1.0' in text
    assert "trader_trial_registry_rows_total 4.0" in text
    with pytest.raises(ValueError, match="venue"):
        exporter.observe_quote_age("crypto", 1)


def test_metrics_http_binds_localhost() -> None:
    exporter = MetricsExporter()
    exporter.set_halt(False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    serve(exporter, host="127.0.0.1", port=port)
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/metrics", timeout=3
    ) as response:
        status = response.status
        body = response.read().decode()
    assert status == 200
    assert "trader_halt_state 0.0" in body
