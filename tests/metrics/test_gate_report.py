"""Gate-report generator fails closed on critical alerts and Prometheus errors."""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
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
            _alert("TraderTargetDown", "warning", "pending"),
            _alert("TrialRegistryRowsBelowMax", "critical", "inactive"),
        ]
    )


_FIXED_NOW = datetime(2026, 12, 14, 23, 59, 1, tzinfo=UTC)
_GENERATED_AT = "2026-12-14T23:59:01Z"


def _clock() -> datetime:
    return _FIXED_NOW


def _expected_clear_report() -> dict[str, object]:
    return {
        "alerts": {
            "counts": {"firing": 1, "inactive": 1, "pending": 1},
            "firing": [{"alertname": "DiskSpace", "severity": "warning"}],
            "inactive": [
                {"alertname": "TrialRegistryRowsBelowMax", "severity": "critical"}
            ],
            "pending": [{"alertname": "TraderTargetDown", "severity": "warning"}],
        },
        "generated_at": _GENERATED_AT,
        "thresholds_version": "v1",
    }


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _rules_yaml(alerts: list[tuple[str, str]]) -> str:
    lines = ["groups:", "  - name: fixture", "    rules:"]
    for name, duration in alerts:
        lines.extend(
            [
                f"      - alert: {name}",
                "        expr: up == 1",
                f"        for: {duration}",
            ]
        )
    return "\n".join(lines) + "\n"


def _write_rules(directory: Path, alerts: list[tuple[str, str]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "fixture.yml").write_text(_rules_yaml(alerts), encoding="utf-8")


def _rules_response(
    names: list[str],
    *,
    health: str = "ok",
    evaluated: str = _GENERATED_AT,
    interval: int = 15,
    duration: float | None = 60.0,
    durations: dict[str, object] | None = None,
) -> bytes:
    rules = []
    for name in names:
        rule: dict[str, object] = {
            "name": name,
            "type": "alerting",
            "health": health,
            "lastEvaluation": evaluated,
            "query": "up == 1",
            "state": "inactive",
        }
        if durations is not None:
            if name in durations and durations[name] is not None:
                rule["duration"] = durations[name]
        elif duration is not None:
            rule["duration"] = duration
        rules.append(rule)
    payload = {
        "status": "success",
        "data": {"groups": [{"name": "fixture", "interval": interval, "rules": rules}]},
    }
    return json.dumps(payload).encode()


def _runtime_response(start_time: str | None) -> bytes:
    data: dict[str, object] = {}
    if start_time is not None:
        data["startTime"] = start_time
    return json.dumps({"status": "success", "data": data}).encode()


def _ready_routes(
    alerts: bytes,
    names: list[str],
    *,
    health: str = "ok",
    evaluated: str = _GENERATED_AT,
    interval: int = 15,
    start_time: str | None = "2026-12-14T22:59:01Z",
    duration: float | None = 60.0,
    durations: dict[str, object] | None = None,
) -> dict[str, tuple[int, bytes]]:
    return {
        "/api/v1/alerts": (200, alerts),
        "/api/v1/rules": (
            200,
            _rules_response(
                names,
                health=health,
                evaluated=evaluated,
                interval=interval,
                duration=duration,
                durations=durations,
            ),
        ),
        "/api/v1/status/runtimeinfo": (200, _runtime_response(start_time)),
    }


@contextmanager
def _prometheus(
    status: int,
    body: bytes,
    delay: float = 0,
    routes: dict[str, tuple[int, bytes]] | None = None,
) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            if delay:
                time.sleep(delay)
            if routes is not None:
                chosen = routes.get(self.path)
                if chosen is None:
                    code, payload = 404, b"missing"
                else:
                    code, payload = chosen
            else:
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
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    routes = _ready_routes(_ok_body(), ["AlertA"])
    with _prometheus(200, b"", routes=routes) as url:
        run(target, url=url, timeout=2.0, clock=_clock, rules_dir=rules)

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

    assert code != 0
    assert not target.exists()
    assert "removed stale gate report" in caplog.text
    assert "firing alert with severity critical" in caplog.text
    assert url not in caplog.text


@pytest.mark.parametrize("mode", ("unreachable", "http-500", "timeout", "malformed"))
def test_refusal_removes_preexisting_report(tmp_path: Path, mode: str) -> None:
    target = tmp_path / "gate.json"
    target.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
    if mode == "unreachable":
        url = f"http://127.0.0.1:{_closed_port()}"
        code = main(
            ["--output", str(target)],
            environ={"TRADER_PROMETHEUS_URL": url},
        )
    elif mode == "timeout":
        with _prometheus(200, _ok_body(), delay=2.0) as url:
            code = main(
                ["--output", str(target)],
                environ={
                    "TRADER_PROMETHEUS_URL": url,
                    "TRADER_PROMETHEUS_TIMEOUT_SECONDS": "0.2",
                },
            )
    else:
        status = 500 if mode == "http-500" else 200
        body = b"nope" if mode == "http-500" else b"{"
        with _prometheus(status, body) as url:
            code = main(
                ["--output", str(target)],
                environ={"TRADER_PROMETHEUS_URL": url},
            )
    assert code != 0
    assert not target.exists()


def test_symlink_output_is_not_followed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "real-report.json"
    target.write_text("KEEP\n", encoding="utf-8")
    link = tmp_path / "gate.json"
    link.symlink_to(target)
    body = _body([_alert("HALT", "critical", "firing")])
    with _prometheus(200, body) as url:
        caplog.set_level(logging.ERROR)
        code = main(
            ["--output", str(link)],
            environ={"TRADER_PROMETHEUS_URL": url},
        )
    assert code != 0
    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "KEEP\n"
    assert "symlink" in caplog.text
    assert url not in caplog.text


def test_generated_at_matches_injected_clock(tmp_path: Path) -> None:
    target = tmp_path / "gate.json"
    when = datetime(2026, 12, 14, 23, 59, 1, tzinfo=UTC)

    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])

    def clock() -> datetime:
        return when

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        if url.endswith("/api/v1/alerts"):
            return 200, _ok_body()
        if url.endswith("/api/v1/rules"):
            return 200, _rules_response(["AlertA"])
        if url.endswith("/api/v1/status/runtimeinfo"):
            return 200, _runtime_response("2026-12-14T22:59:01Z")
        raise AssertionError(url)

    run(
        target,
        url="http://127.0.0.1:9",
        timeout=1.0,
        client=client,
        clock=clock,
        rules_dir=rules,
    )
    report = json.loads(target.read_text(encoding="ascii"))
    generated_at = report["generated_at"]
    assert generated_at == "2026-12-14T23:59:01Z"
    parsed = datetime.strptime(generated_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert parsed == when
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 0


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
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("x")))

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        assert timeout == 1.0
        if url.endswith("/api/v1/alerts"):
            return 200, _ok_body()
        if url.endswith("/api/v1/rules"):
            return 200, _rules_response(["AlertA"])
        if url.endswith("/api/v1/status/runtimeinfo"):
            return 200, _runtime_response("2026-12-14T22:59:01Z")
        raise AssertionError(url)

    with pytest.raises(GateReportError, match="report write failed"):
        run(
            target,
            url="http://127.0.0.1:9",
            timeout=1.0,
            client=client,
            clock=_clock,
            rules_dir=rules,
        )
    assert not target.exists()
    assert list(target.parent.glob(".gate-report.json.*.tmp")) == []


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

    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        if url.endswith("/api/v1/alerts"):
            seen["url"] = url
            seen["timeout"] = timeout
            return 200, _ok_body()
        if url.endswith("/api/v1/rules"):
            return 200, _rules_response(["AlertA"])
        if url.endswith("/api/v1/status/runtimeinfo"):
            return 200, _runtime_response("2026-12-14T22:59:01Z")
        raise AssertionError(url)

    with _prometheus(200, _ok_body()) as url:
        config.write_text(
            json.dumps(
                {"prometheus_url": url, "prometheus_timeout_seconds": 4},
            ),
            encoding="utf-8",
        )
        code = main(
            [
                "--output",
                str(target),
                "--config",
                str(config),
                "--rules-dir",
                str(rules),
            ],
            clock=_clock,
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


def _preexisting(tmp_path: Path) -> Path:
    target = tmp_path / "gate.json"
    target.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
    return target


def test_repo_rules_are_read_from_the_rules_directory() -> None:
    from jev_trading_lab.gate_report import default_rules_dir, load_expected_rules

    directory = default_rules_dir()
    loaded = load_expected_rules(directory)
    scanned: set[str] = set()
    for path in directory.glob("*.yml"):
        scanned.update(
            re.findall(
                r"(?m)^\s*- alert: (\S+)\s*$",
                path.read_text(encoding="utf-8"),
            )
        )
    assert set(loaded) == scanned
    assert scanned


def test_missing_rules_directory_refuses(tmp_path: Path) -> None:
    target = _preexisting(tmp_path)
    called = False

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        nonlocal called
        called = True
        return 200, _body([])

    code = main(
        ["--output", str(target), "--rules-dir", str(tmp_path / "missing-rules")],
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9"},
        client=client,
    )
    assert code != 0
    assert called is False
    assert not target.exists()


@pytest.mark.parametrize(
    "contents",
    (
        None,
        "groups: []\n",
        "groups: [\n",
    ),
)
def test_empty_or_unparseable_rules_refuse(
    tmp_path: Path, contents: str | None
) -> None:
    rules = tmp_path / "rules"
    rules.mkdir()
    if contents is not None:
        (rules / "fixture.yml").write_text(contents, encoding="utf-8")
    target = _preexisting(tmp_path)
    called = False

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        nonlocal called
        called = True
        return 200, _body([])

    code = main(
        ["--output", str(target), "--rules-dir", str(rules)],
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9"},
        client=client,
    )
    assert code != 0
    assert called is False
    assert not target.exists()


def test_missing_alertname_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m"), ("AlertB", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA"])
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_rule_health_not_ok_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA"], health="err")
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_stale_last_evaluation_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(
        _body([]),
        ["AlertA"],
        evaluated="2026-12-14T23:58:31Z",
        interval=10,
    )
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_same_timestamp_is_fresh_when_group_interval_is_longer(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = tmp_path / "gate.json"
    routes = _ready_routes(
        _body([]),
        ["AlertA"],
        evaluated="2026-12-14T23:58:31Z",
        interval=60,
    )
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code == 0
    assert target.exists()


def test_pending_critical_removes_preexisting_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([_alert("HALT", "critical", "pending")]), ["AlertA"])
    with _prometheus(200, b"", routes=routes) as url:
        caplog.set_level(logging.ERROR)
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()
    assert "pending alert with severity critical" in caplog.text
    assert url not in caplog.text


def test_missing_start_time_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1h")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA"], start_time=None)
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_uptime_below_longest_for_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    # File `for` is 1m. Uptime is 2 minutes, so a file-based threshold would pass.
    _write_rules(rules, [("AlertA", "1m"), ("AlertB", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(
        _body([]),
        ["AlertA", "AlertB"],
        start_time="2026-12-14T23:57:01Z",
        durations={"AlertA": 60, "AlertB": 3600},
    )
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_api_duration_not_file_for_sets_uptime_threshold(tmp_path: Path) -> None:
    """for: 1m in the file, duration 600 from Prometheus, 5m uptime refuses."""
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(
        _body([]),
        ["AlertA"],
        start_time="2026-12-14T23:54:01Z",
        duration=600,
    )
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code == 1
    assert not target.exists()


def test_healthy_rules_and_enough_uptime_write_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m"), ("AlertB", "5m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA", "AlertB"])
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code == 0
    report = json.loads(target.read_text(encoding="ascii"))
    assert report["thresholds_version"] == "v1"
    assert report["generated_at"] == _GENERATED_AT


def test_dropping_a_rule_changes_the_expected_set(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m"), ("AlertB", "5m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA"])
    with _prometheus(200, b"", routes=routes) as url:
        refused = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
        assert refused != 0
        assert not target.exists()
        _write_rules(rules, [("AlertA", "1m")])
        target.write_text('{"thresholds_version":"v1"}\n', encoding="utf-8")
        accepted = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert accepted == 0
    assert target.exists()


def test_alert_name_is_read_when_expr_comes_first(tmp_path: Path) -> None:
    from jev_trading_lab.gate_report import load_expected_rules

    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "fixture.yml").write_text(
        "\n".join(
            (
                "groups:",
                "  - name: fixture",
                "    rules:",
                "      - alert: First",
                "        expr: up == 1",
                "        for: 1m",
                "      - expr: up == 0",
                "        alert: Second",
                "        for: 5m",
                "",
            )
        ),
        encoding="utf-8",
    )
    assert load_expected_rules(rules) == {"First", "Second"}


def test_extra_prometheus_rule_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA", "AlertExtra"])
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_future_last_evaluation_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(
        _body([]),
        ["AlertA"],
        evaluated="2026-12-14T23:59:20Z",
        interval=15,
    )
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_missing_rule_duration_removes_preexisting_report(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1m")])
    target = _preexisting(tmp_path)
    routes = _ready_routes(_body([]), ["AlertA"], duration=None)
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code != 0
    assert not target.exists()


def test_file_for_does_not_set_the_uptime_threshold(tmp_path: Path) -> None:
    rules = tmp_path / "rules"
    _write_rules(rules, [("AlertA", "1h")])
    target = tmp_path / "gate.json"
    routes = _ready_routes(
        _body([]),
        ["AlertA"],
        start_time="2026-12-14T23:57:01Z",
        duration=30,
    )
    with _prometheus(200, b"", routes=routes) as url:
        code = main(
            ["--output", str(target), "--rules-dir", str(rules)],
            environ={"TRADER_PROMETHEUS_URL": url},
            clock=_clock,
        )
    assert code == 0
    assert target.exists()


def _deep_json() -> bytes:
    return b"[" * 200_000 + b"0" + b"]" * 200_000


def test_client_runtime_error_removes_preexisting_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = _preexisting(tmp_path)

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        raise RuntimeError("boom")

    caplog.set_level(logging.ERROR)
    code = main(
        ["--output", str(target)],
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9"},
        client=client,
    )
    assert code == 1
    assert not target.exists()
    assert "gate report refused: unexpected error" in caplog.text
    assert "127.0.0.1" not in caplog.text


def test_deeply_nested_alerts_remove_preexisting_report(tmp_path: Path) -> None:
    target = _preexisting(tmp_path)
    body = b'{"status":"success","data":{"alerts":' + _deep_json() + b"}}"

    def client(url: str, timeout: float) -> tuple[int, bytes]:
        return 200, body

    code = main(
        ["--output", str(target)],
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9"},
        client=client,
    )
    assert code == 1
    assert not target.exists()


def test_deeply_nested_config_removes_preexisting_report(tmp_path: Path) -> None:
    target = _preexisting(tmp_path)
    config = tmp_path / "gate-config.json"
    config.write_bytes(_deep_json())
    code = main(
        ["--output", str(target), "--config", str(config)],
        environ={"TRADER_PROMETHEUS_URL": "http://127.0.0.1:9"},
    )
    assert code == 1
    assert not target.exists()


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
