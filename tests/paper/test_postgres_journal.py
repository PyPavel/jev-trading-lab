"""Postgres 16 integration for the paper journal and halt commands."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from jev_trading_lab.paper.halt import (
    HaltCommand,
    PaperHaltController,
    PostgresHaltStore,
)
from jev_trading_lab.paper.journal import (
    PaperOrderEvent,
    PostgresPaperJournal,
    fold_journal,
    replay_hash,
)

DSN = os.environ.get("TRADER_PG_DSN")
SQL_001 = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
SQL_002 = Path(__file__).parents[2] / "migrations" / "002_paper_risk_state.sql"
SQL_003 = Path(__file__).parents[2] / "migrations" / "003_paper_journal.sql"
SQL_004 = Path(__file__).parents[2] / "migrations" / "004_paper_equity_state.sql"
NOW_US = 1_760_000_000_000_000
QTY = 1_000_000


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


def _fail(database: str, sql: str, match: str) -> None:
    result = _psql(database, sql)
    assert result.returncode != 0, result.stdout
    assert match in result.stderr


@pytest.fixture(scope="module")
def database() -> str:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = "paper_journal_guard"
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    for sql_path in (SQL_001, SQL_002, SQL_003, SQL_004):
        applied = subprocess.run(
            ["psql", _target(name), "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert applied.returncode == 0, applied.stderr
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _intent() -> PaperOrderEvent:
    return PaperOrderEvent(
        event_type="ORDER_INTENT",
        client_order_id="pg-cid-1",
        symbol="AAPL",
        side="BUY",
        quantity_micros=QTY,
        filled_quantity_micros=0,
        mlflow_run_id="run-pg",
        strategy_id="strat-1",
        signal_id="sig-pg",
        asof_ts_us=NOW_US,
    )


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_journal_round_trip_and_replay_hash(database: str) -> None:
    journal = PostgresPaperJournal(_target(database))
    journal.append(_intent())
    journal.append(
        PaperOrderEvent(
            event_type="FILL",
            client_order_id="pg-cid-1",
            symbol="AAPL",
            side="BUY",
            quantity_micros=QTY,
            filled_quantity_micros=QTY,
            price_micros=100_000_000,
            broker_order_id="brk-pg",
            mlflow_run_id="run-pg",
            strategy_id="strat-1",
            signal_id="sig-pg",
            asof_ts_us=NOW_US + 1,
        )
    )
    loaded = journal.load()
    assert fold_journal(loaded).positions_quantity_micros["AAPL"] == QTY
    assert replay_hash(loaded) == replay_hash(
        PostgresPaperJournal(_target(database)).load()
    )


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
@pytest.mark.parametrize("table", ("paper_order_event", "paper_halt_command"))
def test_postgres_append_only_guards(database: str, table: str) -> None:
    journal = PostgresPaperJournal(_target(database))
    halt = PostgresHaltStore(_target(database))
    if table == "paper_order_event" and not journal.load():
        journal.append(_intent())
    halt.append(HaltCommand(action="HALT", reason="guard", source="test"))
    _fail(
        database,
        f"SET ROLE trader_app; UPDATE {table} SET recorded_at = recorded_at",
        "permission denied",
    )
    _fail(database, f"SET ROLE trader_app; DELETE FROM {table}", "permission denied")
    _fail(database, f"SET ROLE trader_app; TRUNCATE {table}", "permission denied")
    _fail(
        database,
        f"SET ROLE trader_owner; UPDATE {table} SET recorded_at = recorded_at",
        "rejected",
    )
    _fail(database, f"SET ROLE trader_owner; DELETE FROM {table}", "rejected")
    _fail(database, f"SET ROLE trader_owner; TRUNCATE {table}", "rejected")


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_halt_survives_restart(database: str, tmp_path: Path) -> None:
    halt_file = tmp_path / "HALT"
    controller = PaperHaltController(
        PostgresHaltStore(_target(database)), halt_file=halt_file
    )
    controller.halt("pg operator", source="operator")
    restarted = PaperHaltController(
        PostgresHaltStore(_target(database)), halt_file=halt_file
    )
    assert restarted.is_halted() is True
    restarted.resume("pg resume")
    cleared = PaperHaltController(
        PostgresHaltStore(_target(database)), halt_file=halt_file
    )
    assert cleared.is_halted() is False


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_parallel_halt_resume_ends_consistent(
    database: str, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    halt_file = tmp_path / "HALT-RACE"
    store = PostgresHaltStore(_target(database))
    controller = PaperHaltController(store, halt_file=halt_file)

    def _step(index: int) -> None:
        worker = PaperHaltController(
            PostgresHaltStore(_target(database)), halt_file=halt_file
        )
        if index % 2 == 0:
            worker.halt(f"halt-{index}", source="operator")
        else:
            worker.resume(f"resume-{index}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_step, range(200)))
    commands = store.load()
    latest = commands[-1]
    if latest.action == "HALT":
        assert controller.is_halted() is True
        assert halt_file.is_file()
    else:
        assert controller.is_halted() is False
        assert halt_file.exists() is False
