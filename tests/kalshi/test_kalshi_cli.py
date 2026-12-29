"""Optional kalshi collect CLI fails closed without demo keys."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_trading_lab.cli import app
from jev_trading_lab.exporter import MetricsExporter

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return _ANSI.sub("", text)


def test_kalshi_collect_fails_closed_without_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    result = CliRunner().invoke(
        app,
        [
            "kalshi",
            "collect",
            "--output-dir",
            str(tmp_path),
            "--series-ticker",
            "KXTEST",
        ],
    )
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "KALSHI_DEMO_KEY_ID_FILE" in combined
    assert "BEGIN" not in combined
    assert str(tmp_path) not in combined


def test_kalshi_collect_requires_explicit_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    result = CliRunner().invoke(
        app, ["kalshi", "collect", "--output-dir", str(tmp_path)]
    )
    assert result.exit_code != 0
    combined = _plain(result.output + result.stderr)
    assert "series-ticker" in combined or "event-ticker" in combined
    assert str(tmp_path) not in combined


def test_kalshi_collect_cli_error_is_fixed_and_omits_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID_FILE", str(tmp_path / "missing-key-id"))
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    result = CliRunner().invoke(
        app,
        [
            "kalshi",
            "collect",
            "--output-dir",
            str(tmp_path / "secret-output-dir"),
            "--event-ticker",
            "KXTEST-26JAN10",
        ],
    )
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "kalshi collect failed:" in combined
    assert "secret-output-dir" not in combined
    assert str(tmp_path) not in combined


def test_raw_env_alone_exits_without_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed = {"count": 0}

    class ForbiddenClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            constructed["count"] += 1
            raise AssertionError("Kalshi client must not be constructed")

    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "raw-key-id-must-not-leak")
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY", "raw-private-must-not-leak")
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.setattr(
        "jev_trading_lab.kalshi.client.KalshiDemoClient", ForbiddenClient
    )
    result = _invoke_collect(tmp_path)
    assert result.exit_code == 1
    combined = result.output + result.stderr
    assert constructed["count"] == 0
    assert "KALSHI_DEMO_KEY_ID_FILE" in combined
    assert "raw-key-id-must-not-leak" not in combined
    assert "raw-private-must-not-leak" not in combined
    assert str(tmp_path) not in combined


def test_raw_env_alongside_file_vars_names_file_variable(
    tmp_path: Path,
    demo_key_files: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed = {"count": 0}

    class ForbiddenClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            constructed["count"] += 1
            raise AssertionError("Kalshi client must not be constructed")

    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "raw-key-id-must-not-leak")
    monkeypatch.setattr(
        "jev_trading_lab.kalshi.client.KalshiDemoClient", ForbiddenClient
    )
    result = _invoke_collect(tmp_path)
    assert result.exit_code == 1
    combined = result.output + result.stderr
    assert constructed["count"] == 0
    assert "use KALSHI_DEMO_KEY_ID_FILE" in combined
    assert "raw-key-id-must-not-leak" not in combined
    assert str(tmp_path) not in combined
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY", "raw-private-must-not-leak")
    result = _invoke_collect(tmp_path)
    assert result.exit_code == 1
    combined = result.output + result.stderr
    assert constructed["count"] == 0
    assert "use KALSHI_DEMO_PRIVATE_KEY_FILE" in combined
    assert "raw-private-must-not-leak" not in combined


def test_cli_help_lists_kalshi_collect() -> None:
    result = CliRunner().invoke(app, ["kalshi", "collect", "--help"])
    assert result.exit_code == 0
    help_text = _plain(result.output)
    assert "series-ticker" in help_text
    assert "event-ticker" in help_text


def _invoke_collect(output_dir: Path) -> object:
    return CliRunner().invoke(
        app,
        [
            "kalshi",
            "collect",
            "--output-dir",
            str(output_dir),
            "--series-ticker",
            "KXTEST",
        ],
    )


def _seed_metrics(path: Path, *, last_success: int, errors: int) -> str:
    exporter = MetricsExporter()
    exporter.set_collector_success("kalshi", last_success)
    for _ in range(errors):
        exporter.add_collector_error("kalshi", "timeout")
    text = exporter.render()
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return text


def _metric_value(text: str, prefix: str) -> float:
    matches = [line for line in text.splitlines() if line.startswith(prefix)]
    assert matches, prefix
    return float(matches[0].split()[-1])


def test_metrics_file_is_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    result = _invoke_collect(tmp_path)
    assert result.exit_code != 0
    metrics = tmp_path / "kalshi-metrics.prom"
    assert metrics.is_file()
    assert stat.S_IMODE(metrics.stat().st_mode) == 0o600
    assert metrics.stat().st_nlink == 1


def test_metrics_symlink_target_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    foreign = tmp_path / "foreign.txt"
    foreign.write_text("FOREIGN-ORIGINAL\n", encoding="utf-8")
    metrics = tmp_path / "kalshi-metrics.prom"
    metrics.symlink_to(foreign)
    result = _invoke_collect(tmp_path)
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "kalshi collect failed:" in combined
    assert str(tmp_path) not in combined
    assert "foreign.txt" not in combined
    assert foreign.read_text(encoding="utf-8") == "FOREIGN-ORIGINAL\n"
    assert metrics.is_symlink()


def test_metrics_hardlink_target_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    snapshots = tmp_path / "kalshi-snapshots.jsonl"
    original = '{"ticker":"KEEP"}\n'
    snapshots.write_text(original, encoding="utf-8")
    metrics = tmp_path / "kalshi-metrics.prom"
    os.link(snapshots, metrics)
    result = _invoke_collect(tmp_path)
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "kalshi collect failed:" in combined
    assert str(tmp_path) not in combined
    assert snapshots.read_text(encoding="utf-8") == original
    assert metrics.stat().st_nlink == 2


def test_metrics_write_failure_keeps_previous_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    metrics = tmp_path / "kalshi-metrics.prom"
    previous = _seed_metrics(metrics, last_success=1_700_000_100, errors=1)
    real_write = os.write
    real_write_text = Path.write_text

    def boom_write(fd: int, data: bytes) -> int:
        try:
            target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            return real_write(fd, data)
        if target.parent == tmp_path and target.name != "kalshi-snapshots.jsonl":
            real_write(fd, b"PARTIAL")
            raise OSError("simulated write failure")
        return real_write(fd, data)

    def boom_write_text(
        self: Path, data: str, encoding: str | None = None, **kwargs: object
    ) -> int:
        if self.parent == tmp_path and self.name == "kalshi-metrics.prom":
            fd = os.open(self, os.O_WRONLY | os.O_TRUNC)
            os.write(fd, b"PARTIAL")
            os.close(fd)
            raise OSError("simulated write failure")
        return real_write_text(self, data, encoding=encoding, **kwargs)

    monkeypatch.setattr(os, "write", boom_write)
    monkeypatch.setattr(Path, "write_text", boom_write_text)
    result = _invoke_collect(tmp_path)
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "kalshi collect failed:" in combined
    assert str(tmp_path) not in combined
    assert metrics.read_text(encoding="utf-8") == previous
    leftovers = [
        path
        for path in tmp_path.iterdir()
        if path.name not in {"kalshi-metrics.prom"} and path.is_file()
    ]
    assert leftovers == []


def test_failed_run_keeps_last_success_and_accumulates_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    metrics = tmp_path / "kalshi-metrics.prom"
    _seed_metrics(metrics, last_success=1_700_000_100, errors=2)
    result = _invoke_collect(tmp_path)
    assert result.exit_code != 0
    text = metrics.read_text(encoding="utf-8")
    assert (
        _metric_value(
            text, 'trader_collector_last_success_timestamp_seconds{venue="kalshi"}'
        )
        == 1_700_000_100
    )
    assert (
        _metric_value(
            text, 'trader_collector_errors_total{reason="timeout",venue="kalshi"}'
        )
        == 2.0
    )


def test_invalid_existing_metrics_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    metrics = tmp_path / "kalshi-metrics.prom"
    metrics.write_text("not-a-prometheus-file\n", encoding="utf-8")
    metrics.chmod(0o600)
    result = _invoke_collect(tmp_path)
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "kalshi collect failed:" in combined
    assert str(tmp_path) not in combined
    assert metrics.read_text(encoding="utf-8") == "not-a-prometheus-file\n"


def test_successful_run_updates_last_success_and_keeps_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics = tmp_path / "kalshi-metrics.prom"
    _seed_metrics(metrics, last_success=1_700_000_100, errors=1)

    def fake_load() -> object:
        return object()

    class FakeClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            return None

    def fake_collect(
        _client: object,
        *,
        store_path: object,
        write_time: object,
        exporter: MetricsExporter | None = None,
        **_kwargs: object,
    ) -> tuple[()]:
        del store_path
        if exporter is not None:
            exporter.set_collector_success("kalshi", 1_800_000_200)
        return ()

    monkeypatch.setattr("jev_trading_lab.kalshi.client.load_credentials", fake_load)
    monkeypatch.setattr("jev_trading_lab.kalshi.client.KalshiDemoClient", FakeClient)
    monkeypatch.setattr(
        "jev_trading_lab.kalshi.collector.collect_markets", fake_collect
    )
    result = _invoke_collect(tmp_path)
    assert result.exit_code == 0
    text = metrics.read_text(encoding="utf-8")
    assert (
        _metric_value(
            text, 'trader_collector_last_success_timestamp_seconds{venue="kalshi"}'
        )
        == 1_800_000_200
    )
    assert (
        _metric_value(
            text, 'trader_collector_errors_total{reason="timeout",venue="kalshi"}'
        )
        == 1.0
    )
    assert stat.S_IMODE(metrics.stat().st_mode) == 0o600
