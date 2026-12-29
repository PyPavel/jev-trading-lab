"""P1 exporter names, histogram buckets, and MLflow parity."""

from __future__ import annotations

import logging
import re
import socket
import subprocess
import sys
import urllib.request
from datetime import date
from pathlib import Path

import pytest

from jev_trading_lab.exporter import (
    BUDGETS,
    COLLECTOR_REASONS,
    LLM_LATENCY_BUCKETS,
    LLM_OUTCOMES,
    P1_METRIC_NAMES,
    QUOTE_AGE_BUCKETS,
    QUOTE_REJECTION_REASONS,
    VENUES,
    MetricsExporter,
    main,
    refresh_registry,
    refresh_seconds,
    require_trader_app,
    serve,
)
from jev_trading_lab.mlflow_params import MlflowParams
from tests.support.mlflow_logging import log_shared_metrics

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
    exporter.refresh_trial_registry_rows(lambda _sql: "1")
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


def _shared_cost_names() -> tuple[str, str]:
    text = _YAML.read_text()
    match = re.search(
        r"MLflow ([a-z0-9_]+) <-> Prometheus (trader_[a-z0-9_]+)",
        text,
    )
    assert match is not None
    mlflow_name, prometheus_name = match.group(1), match.group(2)
    assert f"{{name: {mlflow_name}," in text
    runtime_name = prometheus_name.removeprefix("trader_")
    assert f"{{name: {runtime_name}," in text
    return mlflow_name, prometheus_name


def _sample_lines(text: str, metric: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if line.startswith(f"{metric}{{") or line.startswith(f"{metric} ")
    ]


def _scrape(port: int) -> str:
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/metrics", timeout=3
    ) as response:
        assert response.status == 200
        body = response.read().decode()
    return body


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return int(port)


@pytest.mark.integration
def test_mlflow_and_prometheus_share_the_usd_boundary(tmp_path: Path) -> None:
    mlflow_name, prometheus_name = _shared_cost_names()
    tracking = (tmp_path / "mlruns").resolve().as_uri()
    params = MlflowParams(
        strategy_id="swing",
        strategy_version="1",
        git_commit="abc",
        data_snapshot_hash="snap",
        model_name="jev",
        model_version="1",
        prompt_hash="prompt",
        cost_model_version="cost-1",
        thresholds_version="v1",
        window_start=date(2026, 1, 1),
        window_end=date(2026, 6, 1),
        seed=7,
    )
    run_id = log_shared_metrics(
        params, llm_cost_micros=1_234_567, tracking_uri=tracking
    )
    from mlflow.tracking import MlflowClient

    recorded = MlflowClient(tracking_uri=tracking).get_run(run_id)
    assert recorded.data.metrics[mlflow_name] == 1.234567
    assert recorded.data.params["model_name"] == "jev"
    exporter = MetricsExporter()
    exporter.add_llm_cost_micros("jev", "live", 1_234_567)
    port = _free_port()
    serve(exporter, host="127.0.0.1", port=port)
    body = _scrape(port)
    sample = re.search(
        rf'^{re.escape(prometheus_name)}\{{budget="live",model="jev"\}} (\S+)$',
        body,
        re.M,
    )
    assert sample is not None
    assert float(sample.group(1)) == 1.234567
    assert float(sample.group(1)) == recorded.data.metrics[mlflow_name]
    workflow = Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml"
    ci = workflow.read_text()
    assert "uv run pytest -q" in ci
    assert "not integration" not in ci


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
    assert "trader_trial_registry_rows 4.0" in text
    with pytest.raises(ValueError, match="venue"):
        exporter.observe_quote_age("crypto", 1)


def test_trial_registry_rows_sequence_reports_the_raw_count() -> None:
    counts = iter(["2", "5", "3"])

    def query(sql: str) -> str:
        assert sql.startswith("SELECT count(*)")
        return next(counts)

    exporter = MetricsExporter()
    port = _free_port()
    serve(exporter, host="127.0.0.1", port=port)
    seen: list[float] = []
    for _ in range(3):
        exporter.refresh_trial_registry_rows(query)
        body = _scrape(port)
        match = re.search(r"^trader_trial_registry_rows (\S+)$", body, re.M)
        assert match is not None
        seen.append(float(match.group(1)))
    assert seen == [2.0, 5.0, 3.0]


def test_trial_registry_rows_reports_a_raw_drop_and_counts_it() -> None:
    counts = iter(["4", "3"])

    def query(sql: str) -> str:
        assert sql.startswith("SELECT count(*)")
        return next(counts)

    exporter = MetricsExporter()
    port = _free_port()
    serve(exporter, host="127.0.0.1", port=port)
    exporter.refresh_trial_registry_rows(query)
    first = _scrape(port)
    exporter.refresh_trial_registry_rows(query)
    second = _scrape(port)
    assert re.search(r"^trader_trial_registry_rows 4\.0$", first, re.M)
    assert re.search(r"^trader_trial_registry_rows 3\.0$", second, re.M)
    assert re.search(r"^trader_trial_registry_rows_decrease_total 1\.0$", second, re.M)


def test_rejected_labels_and_quote_ages_do_not_change_series() -> None:
    text = _YAML.read_text()
    reasons = set(
        re.search(r"collector_errors_total.*\(([^)]+)\)", text).group(1).split(", ")  # type: ignore[union-attr]
    )
    budgets = set(re.search(r"budget in \{([^}]+)\}", text).group(1).split(", "))  # type: ignore[union-attr]
    assert reasons == COLLECTOR_REASONS
    assert budgets == BUDGETS
    exporter = MetricsExporter()
    exporter.observe_quote_age("stocks", 7)
    before_hist = exporter.render()
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="quote age"):
            exporter.observe_quote_age("stocks", bad)
    after_hist = exporter.render()
    assert _sample_lines(before_hist, "trader_quote_age_seconds_sum") == _sample_lines(
        after_hist, "trader_quote_age_seconds_sum"
    )
    assert _sample_lines(
        before_hist, "trader_quote_age_seconds_count"
    ) == _sample_lines(after_hist, "trader_quote_age_seconds_count")
    before_cost = _sample_lines(after_hist, "trader_llm_cost_usd_total")
    with pytest.raises(ValueError, match="budget"):
        exporter.add_llm_cost_micros("jev", "Live", 1_000_000)
    rendered = exporter.render()
    assert _sample_lines(rendered, "trader_llm_cost_usd_total") == before_cost
    assert 'budget="Live"' not in rendered
    before_errors = _sample_lines(rendered, "trader_collector_errors_total")
    with pytest.raises(ValueError, match="reason"):
        exporter.add_collector_error("kalshi", "Live")
    rendered = exporter.render()
    assert _sample_lines(rendered, "trader_collector_errors_total") == before_errors
    assert 'reason="Live"' not in rendered


def test_quote_rejections_total_accepts_every_dictionary_reason_and_venue() -> None:
    assert len(QUOTE_REJECTION_REASONS) == 12
    exporter = MetricsExporter()
    for venue in sorted(VENUES):
        for reason in sorted(QUOTE_REJECTION_REASONS):
            exporter.add_quote_rejection(venue, reason)
            assert (
                exporter.registry.get_sample_value(
                    "trader_quote_rejections_total",
                    {"venue": venue, "reason": reason},
                )
                == 1.0
            )
    rendered = exporter.render()
    for venue in sorted(VENUES):
        for reason in sorted(QUOTE_REJECTION_REASONS):
            assert (
                f'trader_quote_rejections_total{{reason="{reason}",venue="{venue}"}} '
                "1.0"
            ) in rendered
    exporter.add_quote_rejection("stocks", "stale")
    assert (
        exporter.registry.get_sample_value(
            "trader_quote_rejections_total",
            {"venue": "stocks", "reason": "stale"},
        )
        == 2.0
    )


def test_quote_rejections_total_rejects_unknown_venue_and_reason_without_series() -> (
    None
):
    exporter = MetricsExporter()
    assert _sample_lines(exporter.render(), "trader_quote_rejections_total") == []

    for bad_reason in ("missing_regular_market_price", "Stale", "unknown", ""):
        with pytest.raises(ValueError, match="reason"):
            exporter.add_quote_rejection("stocks", bad_reason)
        assert _sample_lines(exporter.render(), "trader_quote_rejections_total") == []

    for bad_venue in ("crypto", "Stocks", ""):
        with pytest.raises(ValueError, match="venue"):
            exporter.add_quote_rejection(bad_venue, "stale")
        assert _sample_lines(exporter.render(), "trader_quote_rejections_total") == []

    exporter.add_quote_rejection("stocks", "stale")
    before = _sample_lines(exporter.render(), "trader_quote_rejections_total")
    with pytest.raises(ValueError, match="reason"):
        exporter.add_quote_rejection("stocks", "missing_regular_market_price")
    with pytest.raises(ValueError, match="venue"):
        exporter.add_quote_rejection("crypto", "stale")
    after = exporter.render()
    assert _sample_lines(after, "trader_quote_rejections_total") == before
    assert 'reason="missing_regular_market_price"' not in after
    assert 'venue="crypto"' not in after


def test_non_ascii_digits_are_rejected_for_port_and_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = MetricsExporter()
    for raw in ("٨٠", "８０", "٣"):
        monkeypatch.setenv("TRADER_METRICS_PORT", raw)
        with pytest.raises(ValueError, match="TRADER_METRICS_PORT"):
            serve(exporter)

        def query(sql: str, value: str = raw) -> str:
            assert sql.startswith("SELECT count(*)")
            return value

        with pytest.raises(ValueError, match="trial registry count"):
            exporter.refresh_trial_registry_rows(query)


def _rows_sample(text: str) -> str | None:
    match = re.search(r"^trader_trial_registry_rows(?:\{[^}]*\})? (\S+)$", text, re.M)
    if match is None:
        return None
    return match.group(1)


def test_registry_failure_drops_the_series_until_the_next_success() -> None:
    answers: list[object] = [
        "4",
        RuntimeError("postgresql://trader_app:secret@db/trader"),
        "3",
    ]

    def query(sql: str) -> str:
        assert sql.startswith("SELECT count(*)")
        item = answers.pop(0)
        if isinstance(item, Exception):
            raise item
        assert type(item) is str
        return item

    exporter = MetricsExporter()
    exporter.refresh_trial_registry_rows(query)
    success = exporter.render()
    assert _rows_sample(success) == "4.0"
    assert "trader_trial_registry_rows_decrease_total 0.0" in success
    refresh_registry(exporter, query)
    failed = exporter.render()
    assert _rows_sample(failed) is None
    assert "trader_trial_registry_rows_decrease_total 0.0" in failed
    assert "secret" not in failed
    exporter.refresh_trial_registry_rows(query)
    recovered = exporter.render()
    assert _rows_sample(recovered) == "3.0"
    assert "trader_trial_registry_rows_decrease_total 1.0" in recovered


def test_refresh_interval_bounds() -> None:
    assert refresh_seconds("5") == 5
    assert refresh_seconds("15") == 15
    assert refresh_seconds("300") == 300
    for raw in ("4", "301", "١٥", "abc"):
        with pytest.raises(ValueError, match="TRADER_METRICS_REFRESH_SECONDS"):
            refresh_seconds(raw)


def _password_env(password: str) -> dict[str, str]:
    return {
        "TRADER_APP_PASSWORD": password,
        "TRADER_PG_HOST": "postgres",
        "TRADER_PG_PORT": "5432",
        "TRADER_PG_DATABASE": "trader",
        "TRADER_METRICS_PORT": "9108",
        "TRADER_METRICS_REFRESH_SECONDS": "15",
    }


def test_main_wires_a_fake_reader_and_hides_the_dsn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    password = "supersecret"
    dsn = f"postgresql://trader_app:{password}@postgres:5432/trader"
    calls: list[str] = []

    def query(sql: str) -> str:
        calls.append(sql)
        if len(calls) == 1:
            return "2"
        raise RuntimeError(dsn)

    served: list[MetricsExporter] = []

    def fake_serve(exporter: MetricsExporter) -> None:
        served.append(exporter)

    with caplog.at_level(logging.ERROR):
        main(
            environ=_password_env(password),
            query=query,
            serve_metrics=fake_serve,
            sleep=lambda _seconds: None,
            cycles=2,
        )
    assert len(served) == 1
    assert calls[0].startswith("SELECT count(*)")
    body = served[0].render()
    assert _rows_sample(body) is None
    assert "trader_trial_registry_rows_decrease_total" in body
    assert dsn not in caplog.text
    assert password not in caplog.text
    assert dsn not in body
    assert password not in body
    with pytest.raises(ValueError, match="TRADER_METRICS_REFRESH_SECONDS"):
        main(
            environ={
                "TRADER_APP_PASSWORD": password,
                "TRADER_METRICS_REFRESH_SECONDS": "4",
            },
            query=query,
            serve_metrics=fake_serve,
            sleep=lambda _seconds: None,
            cycles=1,
        )


def test_connect_error_and_wrong_role_hide_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    password = "supersecret"
    dsn = f"postgresql://trader_app:{password}@postgres:5432/trader"
    served: list[MetricsExporter] = []

    def fake_serve(exporter: MetricsExporter) -> None:
        served.append(exporter)

    def connect_error(sql: str) -> str:
        raise RuntimeError(f"could not connect to {dsn}")

    with caplog.at_level(logging.ERROR):
        main(
            environ=_password_env(password),
            query=connect_error,
            serve_metrics=fake_serve,
            sleep=lambda _seconds: None,
            cycles=1,
        )
    failed = served[-1].render()
    assert _rows_sample(failed) is None
    assert "trader_trial_registry_rows_decrease_total" in failed
    assert dsn not in caplog.text
    assert password not in caplog.text
    assert dsn not in failed
    assert password not in failed

    def wrong_role() -> None:
        require_trader_app("postgres")

    with pytest.raises(ValueError, match="trader_app") as raised:
        main(
            environ=_password_env(password),
            query=lambda _sql: "1",
            check_role=wrong_role,
            serve_metrics=fake_serve,
            sleep=lambda _seconds: None,
            cycles=1,
        )
    assert password not in str(raised.value)
    assert dsn not in str(raised.value)
    role_body = served[-1].render()
    assert password not in role_body
    assert dsn not in role_body
    assert password not in caplog.text
    assert dsn not in caplog.text


def test_refresh_role_mismatch_after_startup_db_outage_exits_1() -> None:
    password = "supersecret"
    script = """
from jev_trading_lab.exporter import main, require_trader_app

calls = {"n": 0}

def query(sql: str) -> str:
    calls["n"] += 1
    if calls["n"] == 1:
        raise RuntimeError("could not connect")
    require_trader_app("postgres")
    return "1"

main(
    environ={
        "TRADER_APP_PASSWORD": "supersecret",
        "TRADER_PG_HOST": "postgres",
        "TRADER_PG_PORT": "5432",
        "TRADER_PG_DATABASE": "trader",
        "TRADER_METRICS_PORT": "9108",
        "TRADER_METRICS_REFRESH_SECONDS": "15",
    },
    query=query,
    serve_metrics=lambda _exporter: None,
    sleep=lambda _seconds: None,
    cycles=2,
)
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 1
    assert password not in completed.stdout
    assert password not in completed.stderr


def test_refresh_connection_error_suppresses_series_and_keeps_running() -> None:
    password = "supersecret"
    dsn = f"postgresql://trader_app:{password}@postgres:5432/trader"
    calls: list[str] = []

    def query(sql: str) -> str:
        calls.append(sql)
        if len(calls) == 1:
            return "4"
        raise RuntimeError(f"could not connect to {dsn}")

    served: list[MetricsExporter] = []

    def fake_serve(exporter: MetricsExporter) -> None:
        served.append(exporter)

    main(
        environ=_password_env(password),
        query=query,
        serve_metrics=fake_serve,
        sleep=lambda _seconds: None,
        cycles=2,
    )
    assert len(calls) == 2
    failed = served[-1].render()
    assert _rows_sample(failed) is None
    assert "trader_trial_registry_rows_decrease_total" in failed
    assert dsn not in failed
    assert password not in failed


def test_metrics_port_rejects_values_outside_1_to_65535(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = MetricsExporter()
    for raw in ("0", "65536", "99999", "-1", "abc"):
        monkeypatch.setenv("TRADER_METRICS_PORT", raw)
        with pytest.raises(ValueError, match="TRADER_METRICS_PORT"):
            serve(exporter)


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


def test_llm_calls_and_latency_metrics_accept_valid_inputs_and_reject_invalid() -> None:
    exporter = MetricsExporter()
    assert LLM_OUTCOMES == frozenset(
        {"ok", "error", "rate_limited", "invalid_json", "out_of_mandate"}
    )

    for outcome in sorted(LLM_OUTCOMES):
        exporter.add_llm_call("mock-llm", outcome)
        assert (
            exporter.registry.get_sample_value(
                "trader_llm_calls_total",
                {"model": "mock-llm", "outcome": outcome},
            )
            == 1.0
        )

    exporter.observe_llm_latency("mock-llm", 0.35)
    rendered = exporter.render()
    for bound in LLM_LATENCY_BUCKETS:
        assert (
            f'trader_llm_latency_seconds_bucket{{le="{bound}",model="mock-llm"}}'
            in rendered
        )
    assert 'trader_llm_latency_seconds_count{model="mock-llm"} 1.0' in rendered

    before_calls = _sample_lines(rendered, "trader_llm_calls_total")
    before_latency_count = _sample_lines(rendered, "trader_llm_latency_seconds_count")
    before_latency_sum = _sample_lines(rendered, "trader_llm_latency_seconds_sum")
    before_cost = _sample_lines(rendered, "trader_llm_cost_usd_total")

    # Invalid outcomes and models do not create or mutate series
    for bad_outcome in ("OK", "timeout", "budget_exceeded", "", "unknown"):
        with pytest.raises(ValueError, match="outcome"):
            exporter.add_llm_call("mock-llm", bad_outcome)
    for bad_model in ("", "   ", " mock", "mock\n"):
        with pytest.raises(ValueError, match="model"):
            exporter.add_llm_call(bad_model, "ok")
        with pytest.raises(ValueError, match="model"):
            exporter.observe_llm_latency(bad_model, 0.1)
        with pytest.raises(ValueError, match="model"):
            exporter.add_llm_cost_micros(bad_model, "live", 100)

    # Invalid/negative/NaN/Inf/bool latency does not mutate histogram
    for bad_latency in (
        -0.01,
        -1,
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        False,
    ):
        with pytest.raises(ValueError, match="llm latency"):
            exporter.observe_llm_latency("mock-llm", bad_latency)  # type: ignore[arg-type]

    # Negative cost micros does not mutate cost counter
    with pytest.raises(ValueError, match="llm cost"):
        exporter.add_llm_cost_micros("mock-llm", "live", -1)

    after = exporter.render()
    assert _sample_lines(after, "trader_llm_calls_total") == before_calls
    assert (
        _sample_lines(after, "trader_llm_latency_seconds_count") == before_latency_count
    )
    assert _sample_lines(after, "trader_llm_latency_seconds_sum") == before_latency_sum
    assert _sample_lines(after, "trader_llm_cost_usd_total") == before_cost
    assert 'outcome="timeout"' not in after
    assert 'model=""' not in after
