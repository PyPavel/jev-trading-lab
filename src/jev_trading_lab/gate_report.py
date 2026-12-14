"""Fail-closed gate report from the Prometheus alerts API.

A report is written only after ``/api/v1/alerts`` returns a usable snapshot
with no firing alert labeled ``severity="critical"``. Prometheus being
unreachable, non-2xx, timed out, or structurally unusable exits non-zero
and leaves the report path untouched. ``thresholds_version`` is the frozen
v1 value from METRICS.md.
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import math
import os
import re
import secrets
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

THRESHOLDS_VERSION = "v1"
_DEFAULT_TIMEOUT_SECONDS = 5.0
_MAX_TIMEOUT_SECONDS = 30.0
_MAX_BODY_BYTES = 1_048_576
_ALERTS_PATH = "/api/v1/alerts"
_ALERT_STATES = frozenset({"firing", "pending", "inactive"})
_ENV_URL = "TRADER_PROMETHEUS_URL"
_ENV_TIMEOUT = "TRADER_PROMETHEUS_TIMEOUT_SECONDS"
_CONFIG_KEYS = frozenset({"prometheus_url", "prometheus_timeout_seconds"})
_TIMEOUT_TEXT = re.compile(r"[0-9]+(\.[0-9]+)?")
_LOG = logging.getLogger(__name__)

AlertsFetcher = Callable[[str, float], tuple[int, bytes]]


class GateReportError(Exception):
    """The report was not published."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def alerts_endpoint(raw: str) -> str:
    """Return the alerts URL, or refuse a URL this generator will not call."""
    if type(raw) is not str or raw == "" or raw != raw.strip():
        raise GateReportError("prometheus url is invalid")
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as error:
        raise GateReportError("prometheus url is invalid") from error
    if (
        parts.scheme not in {"http", "https"}
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or not parts.hostname
    ):
        raise GateReportError("prometheus url is invalid")
    if parts.path in {"", "/"}:
        path = _ALERTS_PATH
    elif parts.path.rstrip("/") == _ALERTS_PATH:
        path = _ALERTS_PATH
    else:
        raise GateReportError("prometheus url is invalid")
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    port_text = "" if port is None else f":{port}"
    return f"{parts.scheme}://{host}{port_text}{path}"


def resolve_request(
    environ: Mapping[str, str],
    config: Mapping[str, object] | None = None,
) -> tuple[str, float]:
    """Resolve the alerts URL and a bounded timeout from config, else env."""
    if config is not None and not set(config).issubset(_CONFIG_KEYS):
        raise GateReportError("config has an unexpected schema")
    if config is not None and "prometheus_url" in config:
        configured = config["prometheus_url"]
        if type(configured) is not str or configured == "":
            raise GateReportError("prometheus url is invalid")
        raw_url = configured
    else:
        raw_url = environ.get(_ENV_URL, "")
        if type(raw_url) is not str:
            raise GateReportError("prometheus url is invalid")
        if raw_url == "":
            raise GateReportError("prometheus url is missing")
    if config is not None and "prometheus_timeout_seconds" in config:
        timeout = _timeout_number(config["prometheus_timeout_seconds"])
    else:
        timeout = _timeout_text(
            environ.get(_ENV_TIMEOUT, str(int(_DEFAULT_TIMEOUT_SECONDS)))
        )
    return alerts_endpoint(raw_url), timeout


def run(
    output: Path,
    *,
    url: str,
    timeout: float,
    client: AlertsFetcher | None = None,
) -> None:
    """Fetch alerts and atomically write the report, or raise without writing."""
    endpoint = alerts_endpoint(url)
    bounded = _bounded_timeout(timeout)
    fetcher = _default_fetch if client is None else client
    try:
        status, body = fetcher(endpoint, bounded)
    except GateReportError:
        raise
    except TimeoutError as error:
        raise GateReportError("prometheus timed out") from error
    except OSError as error:
        raise GateReportError("prometheus is unreachable") from error
    if type(status) is not int:
        raise GateReportError("prometheus returned a non-integer status")
    if status < 200 or status >= 300:
        raise GateReportError(f"prometheus returned HTTP {status}")
    if type(body) is not bytes:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    if len(body) > _MAX_BODY_BYTES:
        raise GateReportError("prometheus alerts response is too large")
    report = _report(_parse_alerts(body))
    try:
        write_report_atomic(Path(output), report)
    except GateReportError:
        raise
    except OSError as error:
        raise GateReportError("report write failed") from error


def write_report_atomic(path: Path, report: Mapping[str, object]) -> None:
    """Write ``report`` via a temp file, fsync, and rename. Failures leave no temp."""
    if path.is_symlink():
        raise GateReportError("report path is a symlink")
    parent = path.parent
    if not parent.is_dir():
        raise GateReportError("report directory is missing")
    payload = (
        json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("ascii")
    temporary = parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
        0o600,
    )
    try:
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("report write made no progress")
            view = view[written:]
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)
        raise
    os.close(descriptor)
    try:
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def main(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    client: AlertsFetcher | None = None,
) -> int:
    """CLI entry: ``python -m jev_trading_lab.gate_report --output PATH``."""
    parser = argparse.ArgumentParser(
        prog="gate-report",
        description="Write a gate report when no critical Prometheus alert is firing.",
    )
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(levelname)s %(message)s",
            stream=sys.stderr,
        )
    env = os.environ if environ is None else environ
    try:
        config = _read_config(args.config) if args.config is not None else None
        url, timeout = resolve_request(env, config)
        run(args.output, url=url, timeout=timeout, client=client)
    except GateReportError as error:
        _LOG.error("gate report refused: %s", error.reason)
        return 1
    return 0


def _read_config(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise GateReportError("config is unreadable") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise GateReportError("config is malformed") from error
    if type(data) is not dict:
        raise GateReportError("config has an unexpected schema")
    return data


def _timeout_text(raw: object) -> float:
    if type(raw) is not str or _TIMEOUT_TEXT.fullmatch(raw) is None:
        raise GateReportError("prometheus timeout is invalid")
    return _bounded_timeout(float(raw))


def _timeout_number(raw: object) -> float:
    if type(raw) is int:
        return _bounded_timeout(float(raw))
    if type(raw) is float:
        return _bounded_timeout(raw)
    raise GateReportError("prometheus timeout is invalid")


def _bounded_timeout(value: float) -> float:
    if not math.isfinite(value) or value <= 0 or value > _MAX_TIMEOUT_SECONDS:
        raise GateReportError("prometheus timeout is invalid")
    return value


def _default_fetch(url: str, timeout: float) -> tuple[int, bytes]:
    parts = urlsplit(url)
    host = parts.hostname
    if host is None or parts.scheme not in {"http", "https"}:
        raise GateReportError("prometheus url is invalid")
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    if parts.scheme == "https":
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=timeout
        )
    else:
        connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request(
            "GET",
            parts.path or _ALERTS_PATH,
            headers={
                "Accept": "application/json",
                "User-Agent": "jev-trading-lab/0.1",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        status = response.status
        if status < 200 or status >= 300:
            response.read(65536)
            return status, b""
        body = response.read(_MAX_BODY_BYTES + 1)
    except TimeoutError as error:
        raise GateReportError("prometheus timed out") from error
    except http.client.IncompleteRead as error:
        raise GateReportError("prometheus returned a truncated response") from error
    except (OSError, http.client.HTTPException) as error:
        raise GateReportError("prometheus is unreachable") from error
    finally:
        connection.close()
    if len(body) > _MAX_BODY_BYTES:
        raise GateReportError("prometheus alerts response is too large")
    return status, body


def _parse_alerts(body: bytes) -> dict[str, list[dict[str, str]]]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise GateReportError("prometheus returned malformed JSON") from error
    if type(payload) is not dict:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    status = payload.get("status")
    if type(status) is not str:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    if status != "success":
        raise GateReportError("prometheus status is not success")
    data = payload.get("data")
    if type(data) is not dict or "alerts" not in data:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    alerts = data["alerts"]
    if type(alerts) is not list:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    grouped: dict[str, list[dict[str, str]]] = {
        "firing": [],
        "pending": [],
        "inactive": [],
    }
    critical = False
    for alert in alerts:
        summary = _alert_summary(alert)
        if summary["state"] == "firing" and summary["severity"] == "critical":
            critical = True
        grouped[summary["state"]].append(
            {"alertname": summary["alertname"], "severity": summary["severity"]}
        )
    if critical:
        raise GateReportError("firing alert with severity critical")
    for items in grouped.values():
        items.sort(key=lambda item: (item["alertname"], item["severity"]))
    return grouped


def _alert_summary(alert: object) -> dict[str, str]:
    if type(alert) is not dict:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    state = alert.get("state")
    labels = alert.get("labels")
    if type(state) is not str or state not in _ALERT_STATES or type(labels) is not dict:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    for key, value in labels.items():
        if type(key) is not str or type(value) is not str:
            raise GateReportError("prometheus alerts response has an unexpected schema")
    alertname = labels.get("alertname", "")
    severity = labels.get("severity", "")
    if type(alertname) is not str or type(severity) is not str:
        raise GateReportError("prometheus alerts response has an unexpected schema")
    return {"state": state, "alertname": alertname, "severity": severity}


def _report(grouped: Mapping[str, list[dict[str, str]]]) -> dict[str, object]:
    if THRESHOLDS_VERSION != "v1":
        raise GateReportError("thresholds_version is not v1")
    return {
        "thresholds_version": THRESHOLDS_VERSION,
        "alerts": {
            "counts": {
                "firing": len(grouped["firing"]),
                "pending": len(grouped["pending"]),
                "inactive": len(grouped["inactive"]),
            },
            "firing": grouped["firing"],
            "pending": grouped["pending"],
            "inactive": grouped["inactive"],
        },
    }


if __name__ == "__main__":
    raise SystemExit(main())
