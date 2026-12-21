"""Unit and real-Postgres integration tests for the P2-1b smoke backtest runner."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from jev_trading_lab.core.ids import canonical_hash
from jev_trading_lab.metrics import METRIC_NAMES
from jev_trading_lab.mlflow_params import MLFLOW_PARAM_KEYS, MlflowParams
from jev_trading_lab.smoke_backtest import (
    PostgresTrialRegistry,
    SmokeBacktestError,
    log_mlflow_smoke_run,
    main,
    resolve_registry_dsn,
    run_deterministic_smoke_backtest,
    run_smoke_backtest,
    validate_tracking_uri,
)
from jev_trading_lab.trial_registry import (
    PsqlSession,
    read_events,
    read_trials,
    verify_event_chain,
    verify_trial_chain,
)

_PG_DSN = os.environ.get("TRADER_PG_DSN")
_MIGRATION_SQL = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
_FIXED_NOW = datetime(2026, 12, 21, 17, 0, 0, tzinfo=UTC)
_GENERATED_AT = "2026-12-21T17:00:00Z"
_RULE_NAME = "TrialRegistryRowsBelowMax"


def _clock() -> datetime:
    return _FIXED_NOW


def _sample_params(**overrides: object) -> MlflowParams:
    fields: dict[str, object] = {
        "strategy_id": "smoke_swing",
        "strategy_version": "1",
        "git_commit": "2aea5c7",
        "data_snapshot_hash": "snap-2026-12-21",
        "model_name": "none",
        "model_version": "0",
        "prompt_hash": "none",
        "cost_model_version": "v1",
        "thresholds_version": "v1",
        "window_start": date(2026, 1, 1),
        "window_end": date(2026, 1, 15),
        "seed": 7,
    }
    fields.update(overrides)
    return MlflowParams(**fields)  # type: ignore[arg-type]


def _sample_mapping(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "strategy_id": "smoke_swing",
        "strategy_version": "1",
        "git_commit": "2aea5c7",
        "data_snapshot_hash": "snap-2026-12-21",
        "model_name": "none",
        "model_version": "0",
        "prompt_hash": "none",
        "cost_model_version": "v1",
        "thresholds_version": "v1",
        "window_start": "2026-01-01",
        "window_end": "2026-01-15",
        "seed": 7,
    }
    fields.update(overrides)
    return fields


class _InMemoryRegistry:
    """Append-only fake trial_registry for unit tests without Postgres."""

    def __init__(self, order_log: list[str] | None = None) -> None:
        self.trials: list[dict[str, object]] = []
        self.events: list[dict[str, object]] = []
        self._order_log = order_log

    def append_trial(self, fields: Mapping[str, object]) -> dict[str, object]:
        if self._order_log is not None:
            self._order_log.append("append_trial")
        row = dict(fields)
        row["trial_id"] = len(self.trials) + 1
        self.trials.append(row)
        return row

    def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
        if self._order_log is not None:
            self._order_log.append(f"append_event:{fields.get('event')}")
        row = dict(fields)
        row["event_id"] = len(self.events) + 1
        self.events.append(row)
        return row


def _write_rules(directory: Path, alert_name: str = _RULE_NAME) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "smoke.yml").write_text(
        "\n".join(
            [
                "groups:",
                "  - name: smoke",
                "    rules:",
                f"      - alert: {alert_name}",
                "        expr: up == 1",
                "        for: 1m",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return directory


def _prom_routes(alerts: list[dict[str, object]]) -> dict[str, tuple[int, bytes]]:
    alerts_body = json.dumps({"status": "success", "data": {"alerts": alerts}}).encode(
        "utf-8"
    )
    rules_body = json.dumps(
        {
            "status": "success",
            "data": {
                "groups": [
                    {
                        "name": "smoke",
                        "interval": 15,
                        "rules": [
                            {
                                "name": _RULE_NAME,
                                "type": "alerting",
                                "health": "ok",
                                "lastEvaluation": _GENERATED_AT,
                                "duration": 60.0,
                                "query": "up == 1",
                                "state": "inactive",
                            }
                        ],
                    }
                ]
            },
        }
    ).encode("utf-8")
    runtime_body = json.dumps(
        {"status": "success", "data": {"startTime": "2026-12-21T16:00:00Z"}}
    ).encode("utf-8")
    return {
        "/api/v1/alerts": (200, alerts_body),
        "/api/v1/rules": (200, rules_body),
        "/api/v1/status/runtimeinfo": (200, runtime_body),
    }


@contextmanager
def _fake_prometheus(
    routes: Mapping[str, tuple[int, bytes]],
) -> Iterator[str]:
    route_table = dict(routes)

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, body = route_table.get(self.path, (404, b"{}"))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _mlflow_runs(
    tracking_uri: str, experiment_name: str = "jev-trading-lab"
) -> list[object]:
    os.environ["MLFLOW_ALLOW_FILE_STORE"] = "true"
    os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"
    from mlflow.tracking import MlflowClient

    client = MlflowClient(tracking_uri=tracking_uri)
    experiment = client.get_experiment_by_name(experiment_name)
    if experiment is None:
        return []
    return list(client.search_runs([experiment.experiment_id]))


def test_smoke_backtest_happy_path_mlflow_registry_and_gate_report(
    tmp_path: Path,
) -> None:
    order: list[str] = []
    registry = _InMemoryRegistry(order_log=order)
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()
    params = _sample_params()

    def tracked_backtest(p: MlflowParams) -> dict[str, float]:
        order.append("backtest")
        return run_deterministic_smoke_backtest(p)

    routes = _prom_routes(
        [
            {
                "state": "inactive",
                "labels": {"alertname": _RULE_NAME, "severity": "critical"},
            }
        ]
    )
    with _fake_prometheus(routes) as prom_url:
        result = run_smoke_backtest(
            params,
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=report_path,
            prometheus_url=prom_url,
            backtest_fn=tracked_backtest,
            clock=_clock,
            rules_dir=rules_dir,
        )

    # Starting row was committed BEFORE backtest ran.
    assert order == [
        "append_trial",
        "backtest",
        "append_event:mlflow_linked",
        "append_event:finished",
    ]
    assert result.trial_id == 1
    assert result.thresholds_version == "v1"
    assert set(result.metrics) <= METRIC_NAMES
    assert result.metrics == run_deterministic_smoke_backtest(params)

    # Exactly one MLflow run with exact whitelist param keys and metrics.
    runs = _mlflow_runs(tracking_uri)
    assert len(runs) == 1
    from mlflow.tracking import MlflowClient

    recorded = MlflowClient(tracking_uri=tracking_uri).get_run(result.mlflow_run_id)
    assert recorded.info.status == "FINISHED"
    assert set(recorded.data.params.keys()) == MLFLOW_PARAM_KEYS
    assert recorded.data.params == params.to_mlflow_params()
    assert recorded.data.params["thresholds_version"] == "v1"
    assert recorded.data.tags["trial_id"] == str(result.trial_id)
    assert recorded.data.metrics == result.metrics

    # Verifiable linkage between trial_registry row, events, and MLflow run_id.
    assert len(registry.trials) == 1
    trial_row = registry.trials[0]
    assert trial_row["params_hash"] == canonical_hash(
        "mlflow_params", recorded.data.params
    )
    assert registry.events[0]["event"] == "mlflow_linked"
    assert registry.events[0]["mlflow_run_id"] == result.mlflow_run_id
    assert registry.events[1]["event"] == "finished"
    assert registry.events[1]["mlflow_run_id"] == result.mlflow_run_id

    # Gate report generated atomically with thresholds_version="v1" and UTC Z.
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["thresholds_version"] == "v1"
    assert report["generated_at"] == _GENERATED_AT
    assert report["alerts"]["counts"] == {"firing": 0, "inactive": 1, "pending": 0}


def test_extra_parameter_rejected_before_mlflow(tmp_path: Path) -> None:
    registry = _InMemoryRegistry()
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()
    report_path = tmp_path / "gate_report.json"

    bad_mapping = _sample_mapping(unexpected_flag="yes")
    with pytest.raises(SmokeBacktestError, match="whitelist"):
        run_smoke_backtest(
            bad_mapping,
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=report_path,
            prometheus_url="http://127.0.0.1:9090",
        )

    with pytest.raises(SmokeBacktestError, match="whitelist"):
        run_smoke_backtest(
            _sample_params(),
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=report_path,
            prometheus_url="http://127.0.0.1:9090",
            extra_params={"custom_param": "abc"},
        )

    assert registry.trials == []
    assert not mlruns.exists()
    assert not report_path.exists()


@pytest.mark.parametrize(
    "secret_key", ("api_key", "password", "token", "secret", "dsn")
)
def test_secret_looking_parameter_key_rejected_before_mlflow(
    secret_key: str, tmp_path: Path
) -> None:
    registry = _InMemoryRegistry()
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()
    secret_val = "fake-secret-" + "value-123"
    bad_mapping = _sample_mapping(**{secret_key: secret_val})

    with pytest.raises(SmokeBacktestError, match="secret") as exc_info:
        run_smoke_backtest(
            bad_mapping,
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=tmp_path / "gate.json",
            prometheus_url="http://127.0.0.1:9090",
        )
    assert secret_val not in str(exc_info.value)
    assert registry.trials == []
    assert not mlruns.exists()


@pytest.mark.parametrize(
    "bad_value",
    (
        "sk-" + "live-placeholder",
        "ghp_" + "a" * 24,
        "postgresql://trader_app:" + "pw" + "@postgres:5432/trader",
        "postgres://user@" + "127.0.0.1:5432/trader",
        "https://user:" + "pw" + "@mlflow.internal/api",
        "host=postgres " + "password=" + "pw",
        "api_key=" + "plain",
    ),
)
def test_secret_and_dsn_values_rejected_before_mlflow(
    bad_value: str, tmp_path: Path
) -> None:
    registry = _InMemoryRegistry()
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()

    with pytest.raises(SmokeBacktestError, match="secret") as exc_info:
        run_smoke_backtest(
            _sample_mapping(prompt_hash=bad_value),
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=tmp_path / "gate.json",
            prometheus_url="http://127.0.0.1:9090",
        )
    assert bad_value not in str(exc_info.value)
    assert registry.trials == []
    assert not mlruns.exists()


@pytest.mark.parametrize(
    "field", ("thresholds_version", "git_commit", "data_snapshot_hash")
)
def test_missing_or_empty_provenance_rejected_t14(field: str, tmp_path: Path) -> None:
    registry = _InMemoryRegistry()
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()

    missing = _sample_mapping()
    del missing[field]
    with pytest.raises(SmokeBacktestError, match=field):
        run_smoke_backtest(
            missing,
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=tmp_path / "gate.json",
            prometheus_url="http://127.0.0.1:9090",
        )

    for empty_val in ("", "   "):
        with pytest.raises(SmokeBacktestError, match=field):
            run_smoke_backtest(
                _sample_mapping(**{field: empty_val}),
                registry=registry,
                tracking_uri=tracking_uri,
                gate_report_output=tmp_path / "gate.json",
                prometheus_url="http://127.0.0.1:9090",
            )

    assert registry.trials == []
    assert not mlruns.exists()


def test_direct_mlflow_logger_rejects_extra_and_secret_params(tmp_path: Path) -> None:
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()
    exported = _sample_params().to_mlflow_params()
    metrics = run_deterministic_smoke_backtest(_sample_params())

    with pytest.raises(SmokeBacktestError, match="whitelist"):
        log_mlflow_smoke_run(
            tracking_uri,
            "jev-trading-lab",
            {**exported, "extra": "nope"},
            metrics,
            1,
        )
    with pytest.raises(SmokeBacktestError, match="secret"):
        log_mlflow_smoke_run(
            tracking_uri,
            "jev-trading-lab",
            {**exported, "api_key": "fake"},
            metrics,
            1,
        )
    assert not mlruns.exists()


def test_failed_backtest_preserves_starting_trial_row(tmp_path: Path) -> None:
    registry = _InMemoryRegistry()
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()
    report_path = tmp_path / "gate_report.json"
    report_path.write_text('{"stale":true}\n', encoding="utf-8")

    def boom(_params: MlflowParams) -> Mapping[str, float]:
        raise RuntimeError("simulated backtest failure")

    with pytest.raises(SmokeBacktestError, match="execution failed") as exc_info:
        run_smoke_backtest(
            _sample_params(),
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=report_path,
            prometheus_url="http://127.0.0.1:9090",
            backtest_fn=boom,
        )

    assert exc_info.value.trial_id == 1
    assert len(registry.trials) == 1
    assert len(registry.events) == 1
    assert registry.events[0]["event"] == "failed"
    assert registry.events[0]["mlflow_run_id"] is None
    assert not mlruns.exists()
    assert not report_path.exists()


def test_failed_mlflow_logging_preserves_starting_trial_row(tmp_path: Path) -> None:
    registry = _InMemoryRegistry()
    report_path = tmp_path / "gate_report.json"
    report_path.write_text('{"stale":true}\n', encoding="utf-8")

    def broken_logger(
        _uri: str,
        _exp: str,
        _params: Mapping[str, str],
        _metrics: Mapping[str, float],
        _trial_id: int,
    ) -> str:
        raise RuntimeError("mlflow unreachable")

    with pytest.raises(SmokeBacktestError, match="mlflow run logging failed") as exc:
        run_smoke_backtest(
            _sample_params(),
            registry=registry,
            tracking_uri=(tmp_path / "mlruns").resolve().as_uri(),
            gate_report_output=report_path,
            prometheus_url="http://127.0.0.1:9090",
            mlflow_logger=broken_logger,
        )

    assert exc.value.trial_id == 1
    assert len(registry.trials) == 1
    assert len(registry.events) == 1
    assert registry.events[0]["event"] == "failed"
    assert not report_path.exists()


@pytest.mark.parametrize("alert_state", ("firing", "pending"))
def test_gate_report_refuses_critical_alert_and_preserves_trial_row(
    alert_state: str, tmp_path: Path
) -> None:
    registry = _InMemoryRegistry()
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    report_path.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()

    routes = _prom_routes(
        [
            {
                "state": alert_state,
                "labels": {"alertname": _RULE_NAME, "severity": "critical"},
            }
        ]
    )
    with _fake_prometheus(routes) as prom_url:
        code = main(
            [
                "--gate-report-output",
                str(report_path),
                "--tracking-uri",
                tracking_uri,
                "--prometheus-url",
                prom_url,
                "--rules-dir",
                str(rules_dir),
                "--git-commit",
                "2aea5c7",
                "--data-snapshot-hash",
                "snap-1",
            ],
            registry=registry,
            clock=_clock,
        )

    assert code == 1
    assert not report_path.exists()
    assert len(registry.trials) == 1
    assert [e["event"] for e in registry.events] == ["mlflow_linked", "failed"]
    run_id = registry.events[0]["mlflow_run_id"]
    assert type(run_id) is str and run_id != ""
    assert registry.events[1]["mlflow_run_id"] == run_id


def test_gate_report_refuses_unreachable_prometheus_and_preserves_trial_row(
    tmp_path: Path,
) -> None:
    registry = _InMemoryRegistry()
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    report_path.write_text('{"stale":true}\n', encoding="utf-8")
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()
    port = _closed_port()

    code = main(
        [
            "--gate-report-output",
            str(report_path),
            "--tracking-uri",
            tracking_uri,
            "--prometheus-url",
            f"http://127.0.0.1:{port}",
            "--prometheus-timeout",
            "1",
            "--rules-dir",
            str(rules_dir),
            "--git-commit",
            "2aea5c7",
            "--data-snapshot-hash",
            "snap-1",
        ],
        registry=registry,
        clock=_clock,
    )

    assert code == 1
    assert not report_path.exists()
    assert len(registry.trials) == 1
    assert [e["event"] for e in registry.events] == ["mlflow_linked", "failed"]


def test_cli_happy_path_and_params_file_rejection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registry = _InMemoryRegistry()
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()
    params_file = tmp_path / "params.json"
    params_file.write_text(json.dumps(_sample_mapping()), encoding="utf-8")

    routes = _prom_routes([])
    with _fake_prometheus(routes) as prom_url:
        code = main(
            [
                "--gate-report-output",
                str(report_path),
                "--params-file",
                str(params_file),
                "--rules-dir",
                str(rules_dir),
            ],
            environ={
                "MLFLOW_TRACKING_URI": tracking_uri,
                "TRADER_PROMETHEUS_URL": prom_url,
            },
            registry=registry,
            clock=_clock,
        )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["trial_id"] == 1
    assert payload["thresholds_version"] == "v1"
    assert report_path.is_file()

    # Missing git_commit in CLI fails closed without polluting MLflow.
    mlruns_bad = tmp_path / "mlruns_bad"
    bad_code = main(
        [
            "--gate-report-output",
            str(tmp_path / "bad_gate.json"),
            "--tracking-uri",
            mlruns_bad.resolve().as_uri(),
            "--prometheus-url",
            "http://127.0.0.1:9090",
            "--data-snapshot-hash",
            "snap-1",
        ],
        registry=_InMemoryRegistry(),
        clock=_clock,
    )
    assert bad_code == 1
    assert not mlruns_bad.exists()


def test_dsn_and_password_never_logged_on_registry_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    password = "secret-" + "pg-pass-xyz"
    port = _closed_port()
    dsn = f"postgresql://trader_app:{password}@127.0.0.1:{port}/trader"
    writer = PostgresTrialRegistry(dsn, connect_timeout=1)
    assert password not in repr(writer)
    assert dsn not in repr(writer)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SmokeBacktestError, match="connection failed") as exc:
            run_smoke_backtest(
                _sample_params(),
                registry=writer,
                tracking_uri=(tmp_path / "mlruns").resolve().as_uri(),
                gate_report_output=tmp_path / "gate.json",
                prometheus_url="http://127.0.0.1:9090",
            )
    assert password not in str(exc.value)
    assert dsn not in str(exc.value)
    assert password not in caplog.text
    assert dsn not in caplog.text


def test_tracking_uri_and_dsn_resolution_and_cli_module_help(
    tmp_path: Path,
) -> None:
    import sys

    with pytest.raises(SmokeBacktestError, match="credentials"):
        validate_tracking_uri("http://user:pw@mlflow.internal:5000")
    with pytest.raises(SmokeBacktestError, match="scheme"):
        validate_tracking_uri("sqlite:///tmp/mlflow.db")

    assert (
        resolve_registry_dsn({"TRADER_PG_DSN": "postgresql://u@127.0.0.1:5432/db"})
        == "postgresql://u@127.0.0.1:5432/db"
    )
    resolved = resolve_registry_dsn(
        {
            "TRADER_APP_PASSWORD": "p@w",
            "TRADER_PG_HOST": "postgres",
            "TRADER_PG_PORT": "5432",
            "TRADER_PG_DATABASE": "trader",
        }
    )
    assert resolved == "postgresql://trader_app:p%40w@postgres:5432/trader"
    with pytest.raises(SmokeBacktestError, match="TRADER_APP_PASSWORD"):
        resolve_registry_dsn({})

    # --params-file with extra key or wrong thresholds_version fails closed.
    bad_file = tmp_path / "bad_params.json"
    bad_file.write_text(
        json.dumps(_sample_mapping(thresholds_version="v2")), encoding="utf-8"
    )
    mlruns = tmp_path / "mlruns_v2"
    code = main(
        [
            "--gate-report-output",
            str(tmp_path / "gate.json"),
            "--params-file",
            str(bad_file),
            "--tracking-uri",
            mlruns.resolve().as_uri(),
            "--prometheus-url",
            "http://127.0.0.1:9090",
        ],
        registry=_InMemoryRegistry(),
        clock=_clock,
    )
    assert code == 1
    assert not mlruns.exists()

    # Symlink target at gate report path is never unlinked on failure.
    target = tmp_path / "real_target.json"
    target.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "gate_link.json"
    link.symlink_to(target)
    with pytest.raises(SmokeBacktestError):
        run_smoke_backtest(
            _sample_params(),
            registry=_InMemoryRegistry(),
            tracking_uri=(tmp_path / "mlruns_sym").resolve().as_uri(),
            gate_report_output=link,
            prometheus_url=f"http://127.0.0.1:{_closed_port()}",
            prometheus_timeout=1.0,
            rules_dir=_write_rules(tmp_path / "rules_sym"),
        )
    assert target.read_text(encoding="utf-8") == "keep\n"

    completed = subprocess.run(
        [sys.executable, "-B", "-m", "jev_trading_lab.smoke_backtest", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0
    assert "--gate-report-output" in completed.stdout


def test_stale_gate_report_removed_on_early_smoke_backtest_error_in_main(
    tmp_path: Path,
) -> None:
    report_path = tmp_path / "gate_report.json"
    rules_dir = _write_rules(tmp_path / "rules")
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()

    # Case 1: T14 validation failure (missing git_commit) in main().
    report_path.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
    code = main(
        [
            "--gate-report-output",
            str(report_path),
            "--tracking-uri",
            tracking_uri,
            "--prometheus-url",
            "http://127.0.0.1:9090",
            "--rules-dir",
            str(rules_dir),
            "--data-snapshot-hash",
            "snap-1",
        ],
        registry=_InMemoryRegistry(),
        clock=_clock,
    )
    assert code == 1
    assert not report_path.exists()

    # Case 2: Missing DB config in main() before run_smoke_backtest().
    report_path.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
    code = main(
        [
            "--gate-report-output",
            str(report_path),
            "--tracking-uri",
            tracking_uri,
            "--prometheus-url",
            "http://127.0.0.1:9090",
            "--rules-dir",
            str(rules_dir),
            "--git-commit",
            "2aea5c7",
            "--data-snapshot-hash",
            "snap-1",
        ],
        environ={},
        clock=_clock,
    )
    assert code == 1
    assert not report_path.exists()

    # Case 3: Symlink target must never be deleted on early SmokeBacktestError.
    target = tmp_path / "symlink_target.json"
    target.write_text("keep\n", encoding="utf-8")
    link = tmp_path / "gate_symlink.json"
    link.symlink_to(target)
    code = main(
        [
            "--gate-report-output",
            str(link),
            "--tracking-uri",
            tracking_uri,
            "--prometheus-url",
            "http://127.0.0.1:9090",
            "--rules-dir",
            str(rules_dir),
            "--git-commit",
            "2aea5c7",
            "--data-snapshot-hash",
            "snap-1",
        ],
        environ={},
        clock=_clock,
    )
    assert code == 1
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_gate_report_removed_when_finished_event_append_fails(tmp_path: Path) -> None:
    class _FailOnFinishedRegistry(_InMemoryRegistry):
        def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
            if fields.get("event") == "finished":
                raise SmokeBacktestError("trial registry write failed")
            return super().append_event(fields)

    registry = _FailOnFinishedRegistry()
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()

    with _fake_prometheus(_prom_routes([])) as prom_url:
        with pytest.raises(
            SmokeBacktestError, match="trial registry write failed"
        ) as exc:
            run_smoke_backtest(
                _sample_params(),
                registry=registry,
                tracking_uri=tracking_uri,
                gate_report_output=report_path,
                prometheus_url=prom_url,
                clock=_clock,
                rules_dir=rules_dir,
            )

    assert exc.value.trial_id == 1
    assert exc.value.mlflow_run_id is not None
    assert not report_path.exists()
    assert len(registry.trials) == 1
    assert [e["event"] for e in registry.events] == ["mlflow_linked"]


def test_invalid_tracking_uri_does_not_leak_cause() -> None:
    secret_pw = "super" + "secret-pw"
    malformed = f"http://user:{secret_pw}@mlflow.internal:notaport"
    with pytest.raises(SmokeBacktestError, match="invalid") as exc:
        validate_tracking_uri(malformed)
    assert exc.value.__cause__ is None
    assert secret_pw not in str(exc.value)


@pytest.mark.parametrize(
    "bad_value",
    (
        "sk-" + "secret-id",
        " Bearer " + "sample-tok",
        "postgresql://trader_app:" + "pw" + "@postgres:5432/trader",
    ),
)
def test_secret_experiment_id_and_trial_key_rejected(
    bad_value: str, tmp_path: Path
) -> None:
    registry = _InMemoryRegistry()
    mlruns = tmp_path / "mlruns"
    tracking_uri = mlruns.resolve().as_uri()
    report_path = tmp_path / "gate_report.json"

    with pytest.raises(SmokeBacktestError, match="experiment_id") as exc_exp:
        run_smoke_backtest(
            _sample_params(),
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=report_path,
            prometheus_url="http://127.0.0.1:9090",
            experiment_id=bad_value,
        )
    assert bad_value not in str(exc_exp.value)

    with pytest.raises(SmokeBacktestError, match="trial_key") as exc_key:
        run_smoke_backtest(
            _sample_params(),
            registry=registry,
            tracking_uri=tracking_uri,
            gate_report_output=report_path,
            prometheus_url="http://127.0.0.1:9090",
            trial_key=bad_value,
        )
    assert bad_value not in str(exc_key.value)

    with pytest.raises(SmokeBacktestError, match="experiment_id"):
        log_mlflow_smoke_run(
            tracking_uri,
            bad_value,
            _sample_params().to_mlflow_params(),
            run_deterministic_smoke_backtest(_sample_params()),
            1,
        )

    assert registry.trials == []
    assert not mlruns.exists()


def test_cli_stdout_stays_clean_json_when_mlflow_prints_to_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    os.environ["MLFLOW_ALLOW_FILE_STORE"] = "true"
    os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"
    from mlflow.tracking import MlflowClient

    original_set_terminated = MlflowClient.set_terminated

    def noisy_set_terminated(
        self: MlflowClient, run_id: str, status: str = "FINISHED"
    ) -> None:
        original_set_terminated(self, run_id, status=status)
        print(f"View run at http://mlflow:5000/#/experiments/1/runs/{run_id}")

    monkeypatch.setattr(MlflowClient, "set_terminated", noisy_set_terminated)

    registry = _InMemoryRegistry()
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()

    with _fake_prometheus(_prom_routes([])) as prom_url:
        code = main(
            [
                "--gate-report-output",
                str(report_path),
                "--tracking-uri",
                tracking_uri,
                "--prometheus-url",
                prom_url,
                "--rules-dir",
                str(rules_dir),
                "--git-commit",
                "2aea5c7",
                "--data-snapshot-hash",
                "snap-stdout-clean",
            ],
            registry=registry,
            clock=_clock,
        )

    assert code == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["trial_id"] == 1
    assert parsed["mlflow_run_id"]
    assert "View run at" not in captured.out
    assert "View run at http://mlflow:5000/#/experiments/1/runs/" in captured.err


# ---------------------------------------------------------------------------
# Real PostgreSQL integration tests (automatically run in CI trial-registry)
# ---------------------------------------------------------------------------


def _pg_target(database: str) -> str:
    assert _PG_DSN is not None
    head, _slash, _database = _PG_DSN.rpartition("/")
    return f"{head}/{database}"


def _pg_psql(database: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", _pg_target(database), "-v", "ON_ERROR_STOP=1", "-tAc", sql],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def pg_smoke_db() -> Iterator[str]:
    if not _PG_DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = "trial_registry_smoke_p2_1b"
    _pg_psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _pg_psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    applied = subprocess.run(
        ["psql", _pg_target(name), "-v", "ON_ERROR_STOP=1", "-f", str(_MIGRATION_SQL)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr
    yield name
    _pg_psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.mark.integration
@pytest.mark.skipif(not _PG_DSN, reason="TRADER_PG_DSN is not set")
def test_real_postgres_smoke_happy_path_and_chain_verification(
    pg_smoke_db: str, tmp_path: Path
) -> None:
    db_dsn = _pg_target(pg_smoke_db)
    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    tracking_uri = (tmp_path / "mlruns").resolve().as_uri()
    params = _sample_params(git_commit="2aea5c7", data_snapshot_hash="snap-pg-ok")

    routes = _prom_routes([])
    with _fake_prometheus(routes) as prom_url:
        code = main(
            [
                "--gate-report-output",
                str(report_path),
                "--tracking-uri",
                tracking_uri,
                "--prometheus-url",
                prom_url,
                "--rules-dir",
                str(rules_dir),
                "--git-commit",
                params.git_commit,
                "--data-snapshot-hash",
                params.data_snapshot_hash,
                "--seed",
                str(params.seed),
            ],
            environ={"TRADER_PG_DSN": db_dsn},
            clock=_clock,
            assume_role="trader_app",
        )

    assert code == 0
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["thresholds_version"] == "v1"
    assert report["generated_at"] == _GENERATED_AT

    session = PsqlSession(db_dsn)
    try:
        session.query("SET ROLE trader_app")
        trials = read_trials(session)
        events = read_events(session)
    finally:
        session.close()

    verify_trial_chain(trials)
    verify_event_chain(events)
    assert len(trials) >= 1
    latest = trials[-1]
    assert latest["thresholds_version"] == "v1"
    assert latest["git_commit"] == "2aea5c7"
    assert latest["data_snapshot_hash"] == "snap-pg-ok"
    assert latest["kind"] == "backtest"

    trial_events = [e for e in events if e["trial_id"] == latest["trial_id"]]
    assert [e["event"] for e in trial_events] == ["mlflow_linked", "finished"]
    run_id = trial_events[0]["mlflow_run_id"]
    assert type(run_id) is str and run_id != ""
    assert trial_events[1]["mlflow_run_id"] == run_id

    runs = _mlflow_runs(tracking_uri)
    assert len(runs) == 1
    from mlflow.tracking import MlflowClient

    recorded = MlflowClient(tracking_uri=tracking_uri).get_run(run_id)
    assert set(recorded.data.params.keys()) == MLFLOW_PARAM_KEYS
    assert recorded.data.tags["trial_id"] == str(latest["trial_id"])
    assert latest["params_hash"] == canonical_hash(
        "mlflow_params", recorded.data.params
    )


@pytest.mark.integration
@pytest.mark.skipif(not _PG_DSN, reason="TRADER_PG_DSN is not set")
def test_real_postgres_failed_backtest_leaves_committed_starting_row(
    pg_smoke_db: str, tmp_path: Path
) -> None:
    db_dsn = _pg_target(pg_smoke_db)
    session = PsqlSession(db_dsn)
    try:
        session.query("SET ROLE trader_app")
        before_count = len(read_trials(session))
    finally:
        session.close()

    def failing_backtest(_params: MlflowParams) -> Mapping[str, float]:
        raise RuntimeError("forced failure after trial start")

    writer = PostgresTrialRegistry(db_dsn, assume_role="trader_app")
    mlruns = tmp_path / "mlruns_fail"
    with pytest.raises(SmokeBacktestError, match="execution failed") as exc:
        run_smoke_backtest(
            _sample_params(data_snapshot_hash="snap-pg-fail"),
            registry=writer,
            tracking_uri=mlruns.resolve().as_uri(),
            gate_report_output=tmp_path / "gate.json",
            prometheus_url="http://127.0.0.1:9090",
            backtest_fn=failing_backtest,
        )

    assert exc.value.trial_id is not None
    assert not mlruns.exists()

    session = PsqlSession(db_dsn)
    try:
        session.query("SET ROLE trader_app")
        trials = read_trials(session)
        events = read_events(session)
    finally:
        session.close()

    verify_trial_chain(trials)
    verify_event_chain(events)
    assert len(trials) == before_count + 1
    assert trials[-1]["trial_id"] == exc.value.trial_id
    trial_events = [e for e in events if e["trial_id"] == exc.value.trial_id]
    assert [e["event"] for e in trial_events] == ["failed"]
    assert trial_events[0]["mlflow_run_id"] is None


@pytest.mark.integration
@pytest.mark.skipif(not _PG_DSN, reason="TRADER_PG_DSN is not set")
def test_real_postgres_critical_alert_refuses_gate_report_and_keeps_trial(
    pg_smoke_db: str, tmp_path: Path
) -> None:
    db_dsn = _pg_target(pg_smoke_db)
    session = PsqlSession(db_dsn)
    try:
        session.query("SET ROLE trader_app")
        before_count = len(read_trials(session))
    finally:
        session.close()

    rules_dir = _write_rules(tmp_path / "rules")
    report_path = tmp_path / "gate_report.json"
    report_path.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
    tracking_uri = (tmp_path / "mlruns_crit").resolve().as_uri()
    routes = _prom_routes(
        [
            {
                "state": "firing",
                "labels": {"alertname": _RULE_NAME, "severity": "critical"},
            }
        ]
    )

    with _fake_prometheus(routes) as prom_url:
        code = main(
            [
                "--gate-report-output",
                str(report_path),
                "--tracking-uri",
                tracking_uri,
                "--prometheus-url",
                prom_url,
                "--rules-dir",
                str(rules_dir),
                "--git-commit",
                "2aea5c7",
                "--data-snapshot-hash",
                "snap-pg-crit",
            ],
            environ={"TRADER_PG_DSN": db_dsn},
            clock=_clock,
            assume_role="trader_app",
        )

    assert code == 1
    assert not report_path.exists()

    session = PsqlSession(db_dsn)
    try:
        session.query("SET ROLE trader_app")
        trials = read_trials(session)
        events = read_events(session)
    finally:
        session.close()

    verify_trial_chain(trials)
    verify_event_chain(events)
    assert len(trials) == before_count + 1
    latest_id = trials[-1]["trial_id"]
    trial_events = [e for e in events if e["trial_id"] == latest_id]
    assert [e["event"] for e in trial_events] == ["mlflow_linked", "failed"]
    assert type(trial_events[0]["mlflow_run_id"]) is str


@pytest.mark.integration
@pytest.mark.skipif(not _PG_DSN, reason="TRADER_PG_DSN is not set")
def test_real_postgres_writer_requires_trader_app_role(
    pg_smoke_db: str, tmp_path: Path
) -> None:
    db_dsn = _pg_target(pg_smoke_db)
    writer = PostgresTrialRegistry(db_dsn)
    with pytest.raises(SmokeBacktestError, match="trader_app"):
        run_smoke_backtest(
            _sample_params(data_snapshot_hash="snap-wrong-role"),
            registry=writer,
            tracking_uri=(tmp_path / "mlruns").resolve().as_uri(),
            gate_report_output=tmp_path / "gate.json",
            prometheus_url="http://127.0.0.1:9090",
        )
