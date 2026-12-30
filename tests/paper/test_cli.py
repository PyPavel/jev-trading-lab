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
    noop = runner.invoke(app, ["paper", "resume", "--reason", "again"])
    assert noop.exit_code == 0
    assert "no active HALT" in noop.output


def test_paper_run_rejects_password_env_fallback(
    tmp_path: Path, monkeypatch: object
) -> None:
    monkeypatch.delenv("TRADER_PG_DSN", raising=False)  # type: ignore[attr-defined]
    monkeypatch.delenv("TRADER_APP_PASSWORD_FILE", raising=False)  # type: ignore[attr-defined]
    monkeypatch.setenv("TRADER_APP_PASSWORD", "from-env")  # type: ignore[attr-defined]
    missing = tmp_path / "missing-password"
    monkeypatch.setenv("TRADER_APP_PASSWORD_FILE", str(missing))  # type: ignore[attr-defined]
    result = CliRunner().invoke(
        app,
        ["paper", "run", "--mlflow-run-id", "run-1", "--cycles", "1"],
    )
    assert result.exit_code == 1
    combined = f"{result.output}{result.stderr}{result.exception}"
    assert "secret file" in combined


def test_paper_status_and_resume_see_postgres_halt(
    tmp_path: Path, monkeypatch: object
) -> None:
    import os
    import subprocess

    dsn = os.environ.get("TRADER_PG_DSN")
    if not dsn:
        from pytest import skip

        skip("TRADER_PG_DSN is not set")
    name = "paper_cli_dsn"
    head, _slash, _db = dsn.rpartition("/")
    target = f"{head}/{name}"
    subprocess.run(
        [
            "psql",
            dsn,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            f"DROP DATABASE IF EXISTS {name} WITH (FORCE)",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-c", f"CREATE DATABASE {name}"],
        check=True,
        capture_output=True,
    )
    root = Path(__file__).parents[2] / "migrations"
    for sql_name in (
        "001_trial_registry.sql",
        "002_paper_risk_state.sql",
        "003_paper_journal.sql",
        "004_paper_equity_state.sql",
    ):
        subprocess.run(
            ["psql", target, "-v", "ON_ERROR_STOP=1", "-f", str(root / sql_name)],
            check=True,
            capture_output=True,
        )
    from jev_trading_lab.paper.halt import PaperHaltController, PostgresHaltStore

    halt_file = tmp_path / "PAPER_HALT"
    PaperHaltController(PostgresHaltStore(target), halt_file=halt_file).halt(
        "reconcile", source="reconcile"
    )
    halt_file.unlink()
    subprocess.run(
        [
            "psql",
            dsn,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "ALTER ROLE trader_app LOGIN PASSWORD 'cli-secret'",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "psql",
            target,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "GRANT CONNECT ON DATABASE paper_cli_dsn TO trader_app",
        ],
        check=True,
        capture_output=True,
    )
    monkeypatch.delenv("TRADER_PG_DSN", raising=False)  # type: ignore[attr-defined]
    password = tmp_path / "trader_app_password"
    password.write_text("cli-secret\n", encoding="utf-8")
    monkeypatch.setenv("TRADER_APP_PASSWORD_FILE", str(password))  # type: ignore[attr-defined]
    monkeypatch.setenv("JEV_PAPER_HALT_FILE", str(halt_file))  # type: ignore[attr-defined]
    monkeypatch.setenv("TRADER_PG_HOST", "127.0.0.1")  # type: ignore[attr-defined]
    monkeypatch.setenv("TRADER_PG_PORT", "5432")  # type: ignore[attr-defined]
    monkeypatch.setenv("TRADER_PG_DATABASE", name)  # type: ignore[attr-defined]
    runner = CliRunner()
    status = runner.invoke(app, ["paper", "status"])
    assert status.exit_code == 0
    assert '"halted":true' in status.output.replace(" ", "")
    refused = runner.invoke(app, ["paper", "resume", "--reason", "clear"])
    assert refused.exit_code == 1
    still_halted = runner.invoke(app, ["paper", "status"])
    assert '"halted":true' in still_halted.output.replace(" ", "")
    resumed = runner.invoke(
        app, ["paper", "resume", "--reason", "clear", "--ack-reconcile"]
    )
    assert resumed.exit_code == 0
    cleared = runner.invoke(app, ["paper", "status"])
    assert '"halted":false' in cleared.output.replace(" ", "")
    noop = runner.invoke(app, ["paper", "resume", "--reason", "again"])
    assert noop.exit_code == 0
    assert "no active HALT" in noop.output
    commands = subprocess.run(
        [
            "psql",
            target,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            "SELECT count(*) FROM public.paper_halt_command",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert commands.stdout.strip() == "2"
    subprocess.run(
        [
            "psql",
            dsn,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            f"DROP DATABASE IF EXISTS {name} WITH (FORCE)",
        ],
        check=False,
        capture_output=True,
    )


def test_paper_run_refuses_live_llm_by_default() -> None:
    result = CliRunner().invoke(
        app,
        ["paper", "run", "--live-llm", "--mlflow-run-id", "run-1", "--cycles", "1"],
    )
    assert result.exit_code == 1
    assert "live LLM" in result.output
