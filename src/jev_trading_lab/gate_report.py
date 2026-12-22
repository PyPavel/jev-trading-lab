"""Fail-closed gate report from the Prometheus alerts API.

A report is written only after ``/api/v1/alerts`` returns a usable snapshot
with no firing alert labeled ``severity="critical"``. Prometheus being
unreachable, non-2xx, timed out, or structurally unusable exits non-zero
and deletes a regular file already at the output path, so a previous pass
cannot be read as the current result. A symlink is not followed and its
target is left in place. Expected alert names are read from the Prometheus
rule files (``--rules-dir``, else the repo ``deploy/prometheus/rules``).
A missing directory or zero alert rules refuses. ``/api/v1/rules`` must
contain exactly the expected alert names, each with health ``ok``, a
numeric ``duration``, and a ``lastEvaluation`` no older than twice that
group's ``interval`` and not later than now plus that interval. A firing
or pending alert with ``severity="critical"`` refuses.
``/api/v1/status/runtimeinfo`` ``startTime`` must be at least as old as
the longest loaded ``duration``. Any other exception also deletes a
regular report file.
``thresholds_version`` is the frozen v1 value from METRICS.md.
``generated_at`` is UTC with a ``Z`` suffix.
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
import stat
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from jev_trading_lab.eval.go_nogo import GoNoGoResult

THRESHOLDS_VERSION = "v1"
_DEFAULT_TIMEOUT_SECONDS = 5.0
_MAX_TIMEOUT_SECONDS = 30.0
_MAX_BODY_BYTES = 1_048_576
_ALERTS_PATH = "/api/v1/alerts"
_RULES_PATH = "/api/v1/rules"
_RUNTIME_PATH = "/api/v1/status/runtimeinfo"
_API_PATHS = frozenset({_ALERTS_PATH, _RULES_PATH, _RUNTIME_PATH})
_ALERT_STATES = frozenset({"firing", "pending", "inactive"})
_ENV_URL = "TRADER_PROMETHEUS_URL"
_ENV_TIMEOUT = "TRADER_PROMETHEUS_TIMEOUT_SECONDS"
_CONFIG_KEYS = frozenset({"prometheus_url", "prometheus_timeout_seconds", "rules_dir"})
_RULE_LINE = re.compile(
    r"^(?P<indent> *)(?:- )?(?P<key>[A-Za-z_][A-Za-z0-9_]*):(?P<value>.*)$"
)
_BLOCK_SCALAR = re.compile(r"^[|>][+-]?$")
_ALERT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TIMEOUT_TEXT = re.compile(r"[0-9]+(\.[0-9]+)?")
_LOG = logging.getLogger(__name__)

AlertsFetcher = Callable[[str, float], tuple[int, bytes]]


class GateReportError(Exception):
    """The report was not published."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def default_rules_dir() -> Path:
    """Repo rule directory, the same tree Prometheus mounts read-only."""
    return Path(__file__).resolve().parents[2] / "deploy" / "prometheus" / "rules"


def alerts_endpoint(raw: str) -> str:
    """Return the alerts URL, or refuse a URL this generator will not call."""
    return _api_url(raw, _ALERTS_PATH)


def _api_url(raw: str, api_path: str) -> str:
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
    normalized = parts.path.rstrip("/")
    if parts.path not in {"", "/"} and normalized not in _API_PATHS:
        raise GateReportError("prometheus url is invalid")
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    port_text = "" if port is None else f":{port}"
    return f"{parts.scheme}://{host}{port_text}{api_path}"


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


def check_prometheus_gate(
    *,
    url: str,
    timeout: float,
    client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    rules_dir: Path | None = None,
) -> tuple[dict[str, list[dict[str, str]]], str]:
    """Verify Prometheus alerts, rules, and uptime fail-closed.

    Returns ``(grouped_alerts, generated_at_utc)`` or raises ``GateReportError``.
    """
    bounded = _bounded_timeout(timeout)
    alerts_url = _api_url(url, _ALERTS_PATH)
    directory = default_rules_dir() if rules_dir is None else rules_dir
    expected = load_expected_rules(directory)
    now = _clock_now(clock)
    fetcher = _default_fetch if client is None else client
    grouped = _parse_alerts(_read_payload(alerts_url, bounded, fetcher))
    longest_for = _check_rules(
        _read_payload(_api_url(url, _RULES_PATH), bounded, fetcher),
        expected,
        now,
    )
    _check_runtime(
        _read_payload(_api_url(url, _RUNTIME_PATH), bounded, fetcher),
        longest_for,
        now,
    )
    return grouped, _format_utc(now)


def run(
    output: Path,
    *,
    url: str,
    timeout: float,
    client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    rules_dir: Path | None = None,
) -> None:
    """Fetch alerts and atomically write the report, or raise without writing."""
    grouped, generated_at = check_prometheus_gate(
        url=url,
        timeout=timeout,
        client=client,
        clock=clock,
        rules_dir=rules_dir,
    )
    try:
        write_report_atomic(Path(output), _report(grouped, generated_at))
    except GateReportError:
        raise
    except OSError as error:
        raise GateReportError("report write failed") from error


def load_expected_rules(directory: Path) -> set[str]:
    """Alert names from the rules directory. Missing or empty directories refuse."""
    if not directory.is_dir():
        raise GateReportError("rules directory is missing")
    try:
        paths = sorted(
            path
            for path in directory.iterdir()
            if path.suffix in {".yml", ".yaml"} and path.is_file()
        )
    except OSError as error:
        raise GateReportError("rules directory is unreadable") from error
    expected: set[str] = set()
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise GateReportError("rules directory is unreadable") from error
        expected.update(_parse_rule_yaml(text))
    if not expected:
        raise GateReportError("rules directory has no alert rules")
    return expected


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    """Write ``payload`` atomically with O_NOFOLLOW checks, fsync, and os.replace."""
    target = Path(path)
    if target.is_symlink():
        raise GateReportError("report path is a symlink")
    parent = target.parent
    if parent.is_symlink():
        raise GateReportError("report directory is a symlink")
    if not parent.is_dir():
        raise GateReportError("report directory is missing")
    try:
        existing_meta = target.lstat()
    except FileNotFoundError:
        existing_meta = None
    if existing_meta is not None:
        if stat.S_ISLNK(existing_meta.st_mode):
            raise GateReportError("report path is a symlink")
        if not stat.S_ISREG(existing_meta.st_mode):
            raise GateReportError("report path is not a regular file")

    temporary = parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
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
        if target.is_symlink():
            raise GateReportError("report path is a symlink")
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    directory = os.open(
        parent,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_report_atomic(path: Path, report: Mapping[str, object]) -> None:
    """Write ``report`` via a temp file, fsync, and rename. Failures leave no temp."""
    payload = (
        json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("ascii")
    _write_bytes_atomic(Path(path), payload)


def write_go_nogo_json_atomic(path: Path, report: Mapping[str, object]) -> None:
    """Atomically write ``go_nogo.json`` enforcing ``thresholds_version="v1"``."""
    if report.get("thresholds_version") != THRESHOLDS_VERSION:
        raise GateReportError("thresholds_version is not v1")
    write_report_atomic(Path(path), report)


def write_go_nogo_markdown_atomic(path: Path, markdown: str) -> None:
    """Atomically write ``go_nogo.md`` using O_NOFOLLOW, fsync, and os.replace."""
    if type(markdown) is not str or markdown.strip() == "":
        raise GateReportError("markdown report content is invalid")
    normalized = markdown if markdown.endswith("\n") else f"{markdown}\n"
    _write_bytes_atomic(Path(path), normalized.encode("utf-8"))


def _validate_report_filename(name: str, *, label: str) -> str:
    if (
        type(name) is not str
        or name.strip() == ""
        or name != name.strip()
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
        or "\x00" in name
    ):
        raise GateReportError(f"{label} filename is invalid")
    return name


def render_go_nogo_markdown(report: Mapping[str, object]) -> str:
    """Render a deterministic human-readable ``go_nogo.md`` summary."""
    verdict = report.get("verdict", "NO_GO")
    run_status = report.get("run_status", "invalid")
    thresholds_version = report.get("thresholds_version", THRESHOLDS_VERSION)
    generated_at = report.get("generated_at", "")
    experiment_id = report.get("experiment_id", "")
    strategy_id = report.get("strategy_id", "")
    is_llm = report.get("is_llm", False)
    invalid_json_rate = report.get("llm_invalid_json_rate")

    lines: list[str] = [
        f"# Go/No-Go Gate Report: {verdict}",
        "",
        f"- **Verdict:** `{verdict}`",
        f"- **Run Status (T14):** `{run_status}`",
        f"- **Thresholds Version:** `{thresholds_version}`",
        f"- **Experiment ID:** `{experiment_id}`",
        f"- **Strategy ID:** `{strategy_id}`",
        f"- **LLM Candidate:** `{is_llm}`",
    ]
    if generated_at:
        lines.append(f"- **Generated At (UTC):** `{generated_at}`")
    if (
        isinstance(invalid_json_rate, (int, float))
        and not isinstance(invalid_json_rate, bool)
        and math.isfinite(float(invalid_json_rate))
    ):
        lines.append(f"- **LLM Invalid JSON Rate:** `{float(invalid_json_rate):.6f}`")

    prometheus = report.get("prometheus")
    if isinstance(prometheus, Mapping):
        lines.append(
            f"- **Prometheus Gate:** checked=`{prometheus.get('checked')}`, "
            f"passed=`{prometheus.get('passed')}`"
        )

    alerts = report.get("alerts")
    if isinstance(alerts, Mapping):
        counts = alerts.get("counts")
        if isinstance(counts, Mapping):
            lines.append(
                f"- **Alert Counts:** firing=`{counts.get('firing', 0)}`, "
                f"pending=`{counts.get('pending', 0)}`, "
                f"inactive=`{counts.get('inactive', 0)}`"
            )

    provenance = report.get("provenance")
    if isinstance(provenance, Mapping):
        lines.extend(
            [
                "",
                "## T14 Provenance",
                "",
                f"- **Valid:** `{provenance.get('valid')}`",
                f"- **Reason:** `{provenance.get('reason')}`",
            ]
        )

    lines.extend(
        [
            "",
            "## Gate Summary (G1-G6)",
            "",
            "| Gate | Applicable | Passed | Reason |",
            "| --- | --- | --- | --- |",
        ]
    )
    gates = report.get("gates")
    if isinstance(gates, list):
        for gate in gates:
            if not isinstance(gate, Mapping):
                continue
            lines.append(
                f"| `{gate.get('gate')}` | `{gate.get('applicable', True)}` | "
                f"`{gate.get('passed')}` | `{gate.get('reason')}` |"
            )

    failing_reasons = report.get("failing_reasons")
    if isinstance(failing_reasons, list) and failing_reasons:
        lines.extend(["", "## Failing Gates", ""])
        for item in failing_reasons:
            lines.append(f"- `{item}`")

    lines.append("")
    return "\n".join(lines)


def publish_go_nogo_reports(
    output_dir: Path,
    *,
    evaluation: GoNoGoResult,
    url: str,
    timeout: float,
    client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    rules_dir: Path | None = None,
    json_filename: str = "go_nogo.json",
    markdown_filename: str = "go_nogo.md",
) -> tuple[Path, Path, dict[str, object]]:
    """Compose Prometheus fail-closed gate with Go/No-Go report atomic writers.

    If Prometheus fails (critical/pending alert, unhealthy/stale rules, low
    uptime, or unreachable), removes any stale regular ``go_nogo.json`` and
    ``go_nogo.md`` without following symlinks and raises ``GateReportError``
    without writing a ``GO`` report.
    """
    from jev_trading_lab.eval.go_nogo import GoNoGoResult

    if not isinstance(evaluation, GoNoGoResult):
        raise GateReportError("evaluation must be a GoNoGoResult")

    json_name = _validate_report_filename(json_filename, label="json")
    md_name = _validate_report_filename(markdown_filename, label="markdown")
    if json_name == md_name:
        raise ValueError("json_filename and markdown_filename must differ")
    directory = Path(output_dir)
    if directory.is_symlink():
        raise GateReportError("report directory is a symlink")

    json_path = directory / json_name
    md_path = directory / md_name
    if json_path.is_symlink() or md_path.is_symlink():
        raise GateReportError("report path is a symlink")

    try:
        grouped, generated_at = check_prometheus_gate(
            url=url,
            timeout=timeout,
            client=client,
            clock=clock,
            rules_dir=rules_dir,
        )
    except GateReportError:
        _discard_stale_report(json_path)
        _discard_stale_report(md_path)
        raise
    except Exception as error:
        _discard_stale_report(json_path)
        _discard_stale_report(md_path)
        raise GateReportError("prometheus gate check failed") from error

    alerts_section: dict[str, object] = {
        "counts": {
            "firing": len(grouped["firing"]),
            "pending": len(grouped["pending"]),
            "inactive": len(grouped["inactive"]),
        },
        "firing": grouped["firing"],
        "pending": grouped["pending"],
        "inactive": grouped["inactive"],
    }
    report = evaluation.to_report_dict(
        generated_at=generated_at,
        prometheus_alerts=alerts_section,
    )
    if not evaluation.prometheus_checked:
        report["prometheus"] = {
            "checked": True,
            "passed": True,
            "reason": "ok",
        }
    markdown = render_go_nogo_markdown(report)

    try:
        write_go_nogo_json_atomic(json_path, report)
        write_go_nogo_markdown_atomic(md_path, markdown)
    except GateReportError:
        _discard_stale_report(json_path)
        _discard_stale_report(md_path)
        raise
    except OSError as error:
        _discard_stale_report(json_path)
        _discard_stale_report(md_path)
        raise GateReportError("report write failed") from error

    return json_path, md_path, report


def run_go_nogo_gate_report(
    output_dir: Path,
    *,
    evaluation: GoNoGoResult,
    environ: Mapping[str, str] | None = None,
    config: Mapping[str, object] | None = None,
    rules_dir: Path | None = None,
    client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    json_filename: str = "go_nogo.json",
    markdown_filename: str = "go_nogo.md",
) -> int:
    """Resolve Prometheus config/env, publish Go/No-Go reports, and return exit code.

    Returns ``0`` iff Prometheus passed AND verdict is ``GO``; returns ``1``
    otherwise (removing any stale reports when Prometheus or writing fails).
    """
    env = os.environ if environ is None else environ
    directory = Path(output_dir)
    if directory.is_symlink():
        _LOG.error("go/no-go gate report refused: report directory is a symlink")
        return 1
    try:
        safe_json = _validate_report_filename(json_filename, label="json")
        safe_md = _validate_report_filename(markdown_filename, label="markdown")
    except GateReportError as error:
        _LOG.error("go/no-go gate report refused: %s", error.reason)
        return 1
    json_path = directory / safe_json
    md_path = directory / safe_md
    try:
        url, timeout = resolve_request(env, config)
        resolved_rules = _rules_dir(rules_dir, config)
        _, _, report = publish_go_nogo_reports(
            directory,
            evaluation=evaluation,
            url=url,
            timeout=timeout,
            client=client,
            clock=clock,
            rules_dir=resolved_rules,
            json_filename=safe_json,
            markdown_filename=safe_md,
        )
    except GateReportError as error:
        _discard_stale_report(json_path)
        _discard_stale_report(md_path)
        _LOG.error("go/no-go gate report refused: %s", error.reason)
        return 1
    except Exception:
        _discard_stale_report(json_path)
        _discard_stale_report(md_path)
        _LOG.exception("go/no-go gate report refused: unexpected error")
        return 1
    return 0 if report.get("verdict") == "GO" else 1


def main(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
) -> int:
    """CLI entry: ``python -m jev_trading_lab.gate_report --output PATH``."""
    parser = argparse.ArgumentParser(
        prog="gate-report",
        description="Write a gate report when no critical Prometheus alert is firing.",
    )
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--rules-dir",
        type=Path,
        help="Prometheus rule directory. Defaults to deploy/prometheus/rules.",
    )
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
        run(
            args.output,
            url=url,
            timeout=timeout,
            client=client,
            clock=clock,
            rules_dir=_rules_dir(args.rules_dir, config),
        )
    except GateReportError as error:
        _discard_stale_report(args.output)
        _LOG.error("gate report refused: %s", error.reason)
        return 1
    except Exception:
        _discard_stale_report(args.output)
        _LOG.exception("gate report refused: unexpected error")
        return 1
    return 0


def _discard_stale_report(path: Path) -> None:
    """Drop a previous report. Never follow a symlink or delete its target."""
    if path.is_symlink():
        _LOG.error("gate report refused: report path is a symlink")
        return
    existed = path.exists()
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _LOG.error("gate report refused: could not remove stale report")
        return
    if existed:
        _LOG.error("removed stale gate report")


def _rules_dir(cli: Path | None, config: Mapping[str, object] | None) -> Path | None:
    if cli is not None:
        return cli
    if config is None or "rules_dir" not in config:
        return None
    raw = config["rules_dir"]
    if type(raw) is not str or raw.strip() == "":
        raise GateReportError("rules directory is invalid")
    return Path(raw)


def _clock_now(clock: Callable[[], datetime] | None) -> datetime:
    moment = datetime.now(UTC) if clock is None else clock()
    if not isinstance(moment, datetime):
        raise GateReportError("generated_at clock must be UTC")
    offset = moment.utcoffset()
    if moment.tzinfo is None or offset != timedelta(0):
        raise GateReportError("generated_at clock must be UTC")
    return moment


def _format_utc(moment: datetime) -> str:
    text = moment.isoformat()
    if not text.endswith("+00:00"):
        raise GateReportError("generated_at clock must be UTC")
    return text[:-6] + "Z"


def _read_payload(url: str, timeout: float, fetcher: AlertsFetcher) -> bytes:
    try:
        status, body = fetcher(url, timeout)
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
    return body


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
    critical_firing = False
    critical_pending = False
    for alert in alerts:
        summary = _alert_summary(alert)
        if summary["severity"] == "critical" and summary["state"] == "firing":
            critical_firing = True
        elif summary["severity"] == "critical" and summary["state"] == "pending":
            critical_pending = True
        grouped[summary["state"]].append(
            {"alertname": summary["alertname"], "severity": summary["severity"]}
        )
    if critical_firing:
        raise GateReportError("firing alert with severity critical")
    if critical_pending:
        raise GateReportError("pending alert with severity critical")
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


def _parse_rule_yaml(text: str) -> set[str]:
    if "\t" in text:
        raise GateReportError("rules file is unparseable")
    names: set[str] = set()
    current: str | None = None
    in_rule = False
    waiting_for_rules = False
    rules_indent: int | None = None
    block_indent: int | None = None

    def flush() -> None:
        nonlocal current, in_rule
        if current is not None:
            names.add(current)
        current = None
        in_rule = False

    for raw in text.splitlines():
        if block_indent is not None:
            if raw.strip() == "":
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            if indent > block_indent:
                continue
            block_indent = None
        if raw.strip() == "" or raw.lstrip(" ").startswith("#"):
            continue
        dash = re.match(r"^(?P<indent> *)- (?P<rest>\S.*)$", raw)
        if dash is not None:
            indent = len(dash.group("indent"))
            at_rule_list = waiting_for_rules or (
                rules_indent is not None and indent == rules_indent
            )
            if at_rule_list:
                if rules_indent is None:
                    rules_indent = indent
                    waiting_for_rules = False
                if indent == rules_indent:
                    flush()
                    in_rule = True
                    raw = f"{dash.group('indent')}{dash.group('rest')}"
        match = _RULE_LINE.match(raw)
        if match is None:
            raise GateReportError("rules file is unparseable")
        key = match.group("key")
        stripped = match.group("value").strip()
        indent = len(match.group("indent"))
        if stripped.startswith(("[", "{")) and not _balanced_flow(stripped):
            raise GateReportError("rules file is unparseable")
        if _BLOCK_SCALAR.fullmatch(stripped):
            block_indent = indent
            continue
        if key == "rules" and not in_rule:
            waiting_for_rules = True
            rules_indent = None
            continue
        if in_rule and key == "alert":
            if _ALERT_NAME.fullmatch(stripped) is None:
                raise GateReportError("rules file is unparseable")
            current = stripped
    flush()
    return names


def _balanced_flow(value: str) -> bool:
    stack: list[str] = []
    closing = {"]": "[", "}": "{"}
    for char in value:
        if char in "[{":
            stack.append(char)
        elif char in "]}":
            if not stack or stack.pop() != closing[char]:
                return False
    return not stack


def _parse_timestamp(value: object) -> datetime:
    if type(value) is not str:
        raise ValueError
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    dot = text.find(".")
    if dot != -1:
        end = dot + 1
        while end < len(text) and text[end].isdigit():
            end += 1
        frac = text[dot + 1 : end][:6]
        text = f"{text[:dot]}{('.' + frac) if frac else ''}{text[end:]}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(UTC)


def _json_object(body: bytes, schema_reason: str) -> dict[str, object]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise GateReportError("prometheus returned malformed JSON") from error
    if type(payload) is not dict:
        raise GateReportError(schema_reason)
    return payload


def _check_rules(body: bytes, expected: set[str], now: datetime) -> float:
    reason = "prometheus rules response has an unexpected schema"
    payload = _json_object(body, reason)
    status = payload.get("status")
    if type(status) is not str:
        raise GateReportError(reason)
    if status != "success":
        raise GateReportError("prometheus status is not success")
    data = payload.get("data")
    groups = data.get("groups") if type(data) is dict else None
    if type(groups) is not list:
        raise GateReportError(reason)
    seen: set[str] = set()
    durations: list[float] = []
    for group in groups:
        if type(group) is not dict:
            raise GateReportError(reason)
        interval = group.get("interval")
        if type(interval) is int:
            seconds = float(interval)
        elif type(interval) is float:
            seconds = interval
        else:
            raise GateReportError(reason)
        if not math.isfinite(seconds) or seconds < 0:
            raise GateReportError(reason)
        rules = group.get("rules")
        if type(rules) is not list:
            raise GateReportError(reason)
        stale_after = timedelta(seconds=seconds * 2)
        future_after = timedelta(seconds=seconds)
        for rule in rules:
            if type(rule) is not dict:
                raise GateReportError(reason)
            if rule.get("type") != "alerting":
                continue
            name = rule.get("name")
            if type(name) is not str:
                raise GateReportError(reason)
            seen.add(name)
            if name not in expected:
                continue
            if rule.get("health") != "ok":
                raise GateReportError("prometheus rule health is not ok")
            if "lastEvaluation" not in rule or rule["lastEvaluation"] is None:
                raise GateReportError("prometheus rule lastEvaluation is missing")
            try:
                evaluated = _parse_timestamp(rule["lastEvaluation"])
            except ValueError as error:
                raise GateReportError(
                    "prometheus rule lastEvaluation is unparseable"
                ) from error
            if evaluated > now + future_after:
                raise GateReportError("prometheus rule evaluation is in the future")
            if now - evaluated > stale_after:
                raise GateReportError("prometheus rule evaluation is stale")
            durations.append(_rule_duration(rule))
    if expected - seen:
        raise GateReportError("prometheus rules response is missing an expected alert")
    if seen - expected:
        raise GateReportError("prometheus rules response has an unexpected alert")
    if not durations:
        raise GateReportError("prometheus rule duration is missing")
    return max(durations)


def _rule_duration(rule: Mapping[str, object]) -> float:
    if "duration" not in rule or rule["duration"] is None:
        raise GateReportError("prometheus rule duration is missing")
    raw = rule["duration"]
    if type(raw) is int:
        seconds = float(raw)
    elif type(raw) is float:
        seconds = raw
    else:
        raise GateReportError("prometheus rule duration is not a number")
    if not math.isfinite(seconds) or seconds < 0:
        raise GateReportError("prometheus rule duration is not a number")
    return seconds


def _check_runtime(body: bytes, longest_for: float, now: datetime) -> None:
    reason = "prometheus runtime response has an unexpected schema"
    payload = _json_object(body, reason)
    status = payload.get("status")
    if type(status) is not str:
        raise GateReportError(reason)
    if status != "success":
        raise GateReportError("prometheus status is not success")
    data = payload.get("data")
    if type(data) is not dict or "startTime" not in data or data["startTime"] is None:
        raise GateReportError("prometheus runtime startTime is missing")
    try:
        started = _parse_timestamp(data["startTime"])
    except ValueError as error:
        raise GateReportError("prometheus runtime startTime is unparseable") from error
    if now - started < timedelta(seconds=longest_for):
        raise GateReportError("prometheus uptime is below the longest rule for")


def _report(
    grouped: Mapping[str, list[dict[str, str]]], generated_at: str
) -> dict[str, object]:
    if THRESHOLDS_VERSION != "v1":
        raise GateReportError("thresholds_version is not v1")
    if not generated_at.endswith("Z"):
        raise GateReportError("generated_at clock must be UTC")
    return {
        "thresholds_version": THRESHOLDS_VERSION,
        "generated_at": generated_at,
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
