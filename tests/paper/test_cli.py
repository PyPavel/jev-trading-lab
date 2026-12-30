"""Paper CLI halt/resume/status and live-LLM fail-closed default."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from jev_trading_lab.cli import app


def test_paper_help_lists_run_halt_resume_status() -> None:
    result = CliRunner().invoke(app, ["paper", "--help"])
    assert result.exit_code == 0
    for name in ("run", "halt", "resume", "status"):
        assert name in result.output


def test_paper_halt_resume_status_use_halt_file(
    tmp_path: Path, monkeypatch: object
) -> None:
    halt_file = tmp_path / "PAPER_HALT"
    monkeypatch.setenv("JEV_PAPER_HALT_FILE", str(halt_file))  # type: ignore[attr-defined]
    monkeypatch.delenv("TRADER_PG_DSN", raising=False)  # type: ignore[attr-defined]
    runner = CliRunner()
    halted = runner.invoke(app, ["paper", "halt", "--reason", "operator"])
    assert halted.exit_code == 0
    assert halt_file.is_file()
    status = runner.invoke(app, ["paper", "status"])
    assert status.exit_code == 0
    assert '"halted":true' in status.output.replace(" ", "")
    resumed = runner.invoke(app, ["paper", "resume", "--reason", "clear"])
    assert resumed.exit_code == 0
    assert halt_file.exists() is False


def test_paper_run_refuses_live_llm_by_default() -> None:
    result = CliRunner().invoke(
        app,
        ["paper", "run", "--live-llm", "--mlflow-run-id", "run-1", "--cycles", "1"],
    )
    assert result.exit_code == 1
    assert "live LLM" in result.output
