"""Optional kalshi collect CLI fails closed without demo keys."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_trading_lab.cli import app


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
    assert "KALSHI_DEMO_KEY_ID" in combined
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
    combined = result.output + result.stderr
    assert "series-ticker" in combined or "event-ticker" in combined
    assert str(tmp_path) not in combined


def test_kalshi_collect_cli_error_is_fixed_and_omits_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "kid")
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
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


def test_cli_help_lists_kalshi_collect() -> None:
    result = CliRunner().invoke(app, ["kalshi", "collect", "--help"])
    assert result.exit_code == 0
    assert "series-ticker" in result.output
    assert "event-ticker" in result.output
