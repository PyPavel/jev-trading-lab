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
        app, ["kalshi", "collect", "--output-dir", str(tmp_path)]
    )
    assert result.exit_code != 0
    combined = result.output + result.stderr
    assert "KALSHI_DEMO_KEY_ID" in combined
    assert "BEGIN" not in combined


def test_cli_help_lists_kalshi_collect() -> None:
    result = CliRunner().invoke(app, ["kalshi", "--help"])
    assert result.exit_code == 0
    assert "collect" in result.output.casefold()
