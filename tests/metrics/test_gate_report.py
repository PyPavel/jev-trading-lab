"""Gate-report generator fails closed on critical alerts and Prometheus errors."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from jev_trading_lab.gate_report import (
    THRESHOLDS_VERSION,
    GateReportError,
    main,
    run,
    write_report_atomic,
)
from jev_trading_lab.mlflow_params import MlflowParams


def _alert(name: str, severity: str, state: str) -> dict[str, object]:
    return {
        "labels": {
            "alertname": name,
            "severity": severity,
            "detail": "label-must-not-leak",
        },
        "annotations": {"summary": "ANNOTATION_SHOULD_NOT_LEAK"},
        "state": state,
        "generatorURL": "http://prometheus.internal/not-for-the-report",
        "value": "1",
    }


def _body(alerts: list[dict[str, object]]) -> bytes:
    return json.dumps({"status": "success", "data": {"alerts": alerts}}).encode()


def _ok_body() -> bytes:
    return _body(
        [
            _alert("DiskSpace", "warning", "firing"),
            _alert("TraderTargetDown", "critical", "pending"),
            _alert("TrialRegistryRowsBelowMax", "critical", "inactive"),
        ]
    )


def _expected_clear_report() -> dict[str, object]:
    return {
        "alerts": {
            "counts": {"firing": 1, "inactive": 1, "pending": 1},
            "firing": [{"alertname": "DiskSpace", "severity": "warning"}],
            "inactive": [
                {"alertname": "TrialRegistryRowsBelowMax", "severity": "critical"}
            ],
            "pending": [{"alertname": "TraderTargetDown", "severity": "critical"}],
        },
        "thresholds_version": "v1",
    }


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def _prometheus(status: int, body: bytes, delay: float = 0) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            if delay:
                time.sleep(delay)
            payload = body if self.path == "/api/v1/alerts" else b"missing"
            code = status if self.path == "/api/v1/alerts" else 404
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    class QuietServer(ThreadingHTTPServer):
        def handle_error(self, request: object, client_address: object) -> None:
            return

    server = QuietServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _assert_unpublished(path: Path) -> None:
    assert not path.exists()
    assert list(path.parent.iterdir()) == []


def test_thresholds_version_constant_is_v1() -> None:
    assert THRESHOLDS_VERSION == "v1"


def test_warning_and_pending_write_report_without_secrets(tmp_path: Path) -> None:
    target = tmp_path / "gate-report.json"
    with _prometheus(200, _ok_body()) as url:
        run(target, url=url, timeout=2.0)

    raw = target.read_bytes()
    text = raw.decode("ascii")
    assert json.loads(text) == _expected_clear_report()
    assert raw.endswith(b"\n")
    assert "label-must-not-leak" not in text
    assert "ANNOTATION_SHOULD_NOT_LEAK" not in text
    assert "not-for-the-report" not in text
    assert url not in text
    assert '"thresholds_version":"v1"' in text


def test_critical_firing_refuses_and_writes_no_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "gate-report.json"
    target.write_text("STALE\n", encoding="utf-8")
    body = _body([_alert("TrialRegistryRowsBelowMax", "critical", "firing")])
    with _prometheus(200, body) as url:
        caplog.set_level(logging.ERROR)
        code = main(
            ["--output", str(target)],
            environ={"TRADER_PROMETHEUS_URL": url},
        )

    assert code == 1
    assert target.read_text(encoding="utf-8") == "STALE\n"
    assert "firing alert with severity critical" in caplog.text
    assert url not in caplog.text


def test_unreachable_prometheus_refuses(tmp_path: Path) -> None:
    target = tmp_path / "gate-report.json"
    url = f"http://127.0.0.1:{_closed_port()}"
    with pytest.raises(GateReportError, match="prometheus is unreachable"):
        run(target, url=url, timeout=2.0)
    _assert_unpublished(target)


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    (
        (500, b"nope", "prometheus returned HTTP 500"),
        (200, b"{", "prometheus returned malformed JSON"),
        (200, b'{"status":"success","data":{}}', "unexpected schema"),
        (
            200,
            b'{"status":"success","data":{"alerts":[{"state":"firing"}]}}',
            "unexpected schema",
        ),
        (200, b'{"status":"error","error":"down"}', "prometheus status is not success"),
    ),
)
def test_bad_prometheus_response_refuses(
    tmp_path: Path, status: int, body: bytes, reason: str
) -> None:
    target = tmp_path / "gate-report.json"
    with _prometheus(status, body) as url:
        with pytest.raises(GateReportError, match=reason):
            run(target, url=url, timeout=2.0)
    _assert_unpublished(target)


def test_timeout_refuses_and_writes_no_file(tmp_path: Path) -> None:
    target = tmp_path / "gate-report.json"
    with _prometheus(200, _ok_body(), delay=2.0) as url:
        started = time.monotonic()
        with pytest.raises(GateReportError, match="prometheus timed out"):
            run(target, url=url, timeout=0.2)
        elapsed = time.monotonic() - started
    assert elapsed < 1.5
    _assert_unpublished(target)


def test_fsync_failure_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "gate-report.json"

    def fail_fsync(fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="fsync failed"):
        write_report_atomic(target, _expected_clear_report())
    _assert_unpublished(target)


def test_run_maps_write_failure_to_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "gate-report.json"
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("x")))

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        assert url.endswith("/api/v1/alerts")
        assert timeout == 1.0
        return 200, _ok_body()

    with pytest.raises(GateReportError, match="report write failed"):
        run(target, url="http://127.0.0.1:9", timeout=1.0, client=client)
    _assert_unpublished(target)


def test_invalid_url_does_not_fetch_or_log_secret(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "gate-report.json"
    called = False

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        nonlocal called
        called = True
        return 200, _ok_body()

    marker = "do-not-log"
    raw_url = "http://" + "user" + ":" + marker + "@127.0.0.1/api/v1/alerts"
    caplog.set_level(logging.ERROR)
    code = main(
        ["--output", str(target)],
        environ={"TRADER_PROMETHEUS_URL": raw_url},
        client=client,
    )
    assert code == 1
    assert called is False
    assert "prometheus url is invalid" in caplog.text
    assert marker not in caplog.text
    _assert_unpublished(target)


def test_config_url_overrides_env(tmp_path: Path) -> None:
    target = tmp_path / "gate-report.json"
    config = tmp_path / "gate-config.json"
    seen: dict[str, object] = {}

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        seen["url"] = url
        seen["timeout"] = timeout
        return 200, _ok_body()

    with _prometheus(200, _ok_body()) as url:
        config.write_text(
            json.dumps(
                {"prometheus_url": url, "prometheus_timeout_seconds": 4},
            ),
            encoding="utf-8",
        )
        code = main(
            ["--output", str(target), "--config", str(config)],
            environ={
                "TRADER_PROMETHEUS_URL": "http://ignored.example/api/v1/alerts",
                "TRADER_PROMETHEUS_TIMEOUT_SECONDS": "9",
            },
            client=client,
        )
    assert code == 0
    assert seen["url"] == f"{url}/api/v1/alerts"
    assert seen["timeout"] == 4.0
    assert "ignored.example" not in target.read_text(encoding="ascii")


def test_missing_url_refuses(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    target = tmp_path / "gate-report.json"
    caplog.set_level(logging.ERROR)
    code = main(["--output", str(target)], environ={})
    assert code == 1
    assert "prometheus url is missing" in caplog.text
    _assert_unpublished(target)


def test_unbounded_timeout_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "gate-report.json"
    called = False

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        nonlocal called
        called = True
        return 200, _ok_body()

    with pytest.raises(GateReportError, match="prometheus timeout is invalid"):
        run(target, url="http://127.0.0.1:9", timeout=31, client=client)
    assert called is False
    _assert_unpublished(target)


def test_module_entrypoint_refuses_critical(tmp_path: Path) -> None:
    target = tmp_path / "gate-report.json"
    body = _body([_alert("TraderTargetDown", "critical", "firing")])
    with _prometheus(200, body) as url:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "jev_trading_lab.gate_report",
                "--output",
                str(target),
            ],
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "TRADER_PROMETHEUS_URL": url,
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
    assert result.returncode != 0
    assert "firing alert with severity critical" in result.stderr
    assert url not in result.stderr
    _assert_unpublished(target)


def test_mlflow_params_thresholds_version_matches_gate_report() -> None:
    from datetime import date

    params = MlflowParams(
        strategy_id="swing",
        strategy_version="1",
        git_commit="abc",
        data_snapshot_hash="snap",
        model_name="jev",
        model_version="1",
        prompt_hash="prompt",
        cost_model_version="cost-1",
        thresholds_version=THRESHOLDS_VERSION,
        window_start=date(2026, 1, 1),
        window_end=date(2026, 6, 1),
        seed=7,
    )
    assert params.to_mlflow_params()["thresholds_version"] == "v1"
