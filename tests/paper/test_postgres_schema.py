"""paper run fails closed when migration 003 is missing or mismatched."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_trading_lab.cli import app
from jev_trading_lab.risk.contracts import QuoteSnapshot
from tests.paper.fakes import PRICE, FakeBroker

DSN = os.environ.get("TRADER_PG_DSN")
SQL_001 = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
SQL_002 = Path(__file__).parents[2] / "migrations" / "002_paper_risk_state.sql"
SQL_003 = Path(__file__).parents[2] / "migrations" / "003_paper_journal.sql"
SQL_004 = Path(__file__).parents[2] / "migrations" / "004_paper_equity_state.sql"


def _target(database: str) -> str:
    assert DSN is not None
    head, _slash, _database = DSN.rpartition("/")
    return f"{head}/{database}"


def _psql(database: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", _target(database), "-v", "ON_ERROR_STOP=1", "-tAc", sql],
        check=False,
        capture_output=True,
        text=True,
    )


def _apply(database: str, sql_path: Path) -> None:
    applied = subprocess.run(
        ["psql", _target(database), "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr


def _fresh_database(name: str, migrations: tuple[Path, ...]) -> str:
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    for sql_path in migrations:
        _apply(name, sql_path)
    return name


def _drop(name: str) -> None:
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _tables(database: str) -> set[str]:
    result = _psql(
        database,
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
    )
    assert result.returncode == 0, result.stderr
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _invoke_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    database: str,
    *,
    broker_factory: object,
) -> object:
    monkeypatch.setenv("TRADER_PG_DSN", _target(database))
    monkeypatch.setenv("JEV_PAPER_HALT_FILE", str(tmp_path / "HALT"))
    monkeypatch.setenv("JEV_PAPER_HEARTBEAT_FILE", str(tmp_path / "heartbeat.json"))
    monkeypatch.setenv("JEV_MLFLOW_RUN_ID", "run-schema")
    monkeypatch.setattr(
        "jev_trading_lab.broker.alpaca_paper.AlpacaPaperAdapter",
        broker_factory,
    )

    def _snapshot(
        symbol: str,
        *,
        clock: object = None,
        **_kwargs: object,
    ) -> QuoteSnapshot:
        now = clock() if callable(clock) else datetime.now(UTC)
        return QuoteSnapshot.from_datetime(
            symbol=symbol,
            price_micros=PRICE,
            quote_ts_utc=now,
            source="fixture",
        )

    monkeypatch.setattr(
        "jev_trading_lab.stocks.alpaca_quotes.fetch_paper_snapshot",
        _snapshot,
    )
    return CliRunner().invoke(
        app,
        [
            "paper",
            "run",
            "--strategy",
            "baseline",
            "--mlflow-run-id",
            "run-schema",
            "--cycles",
            "1",
        ],
    )


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_paper_run_refuses_when_migration_003_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = _fresh_database("paper_schema_missing", (SQL_001, SQL_002))
    constructed = {"count": 0}

    def _boom() -> FakeBroker:
        constructed["count"] += 1
        raise AssertionError("broker constructed before schema check")

    try:
        result = _invoke_run(monkeypatch, tmp_path, name, broker_factory=_boom)
        assert result.exit_code != 0
        combined = f"{result.output}{result.stderr}{result.exception}"
        assert constructed["count"] == 0
        assert "migration 003" in combined
        assert "paper_order_event" not in _tables(name)
        assert "paper_halt_command" not in _tables(name)
    finally:
        _drop(name)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_paper_run_refuses_when_migration_004_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = _fresh_database("paper_schema_missing_004", (SQL_001, SQL_002, SQL_003))
    constructed = {"count": 0}

    def _boom() -> FakeBroker:
        constructed["count"] += 1
        raise AssertionError("broker constructed before schema check")

    try:
        result = _invoke_run(monkeypatch, tmp_path, name, broker_factory=_boom)
        assert result.exit_code != 0
        combined = f"{result.output}{result.stderr}{result.exception}"
        assert constructed["count"] == 0
        assert "migration 004" in combined
        assert "paper_equity_state" not in _tables(name)
    finally:
        _drop(name)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_paper_run_refuses_when_paper_schema_version_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = _fresh_database(
        "paper_schema_mismatch", (SQL_001, SQL_002, SQL_003, SQL_004)
    )
    altered = _psql(
        name,
        "ALTER TABLE paper_order_event ADD COLUMN unexpected_version integer",
    )
    assert altered.returncode == 0, altered.stderr
    constructed = {"count": 0}

    def _boom() -> FakeBroker:
        constructed["count"] += 1
        raise AssertionError("broker constructed before schema check")

    try:
        result = _invoke_run(monkeypatch, tmp_path, name, broker_factory=_boom)
        assert result.exit_code != 0
        combined = f"{result.output}{result.stderr}{result.exception}"
        assert constructed["count"] == 0
        assert "schema version" in combined
        assert "paper_order_event" in _tables(name)
    finally:
        _drop(name)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_paper_run_proceeds_when_paper_schema_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = _fresh_database("paper_schema_ok", (SQL_001, SQL_002, SQL_003, SQL_004))
    constructed = {"count": 0}

    def _broker() -> FakeBroker:
        constructed["count"] += 1
        return FakeBroker()

    try:
        result = _invoke_run(monkeypatch, tmp_path, name, broker_factory=_broker)
        combined = f"{result.output}{result.stderr}{result.exception}"
        assert result.exit_code == 0, combined
        assert constructed["count"] == 1
        assert "migration 003" not in combined
        assert "schema version" not in combined
    finally:
        _drop(name)
