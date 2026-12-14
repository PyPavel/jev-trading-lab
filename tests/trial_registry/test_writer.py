"""Writer, real NULL reads, tamper detection, and concurrent appends."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

from jev_trading_lab.trial_registry import (
    PsqlSession,
    append_event,
    append_trial,
    read_events,
    read_trials,
    verify_event_chain,
    verify_trial_chain,
)

DSN = os.environ.get("TRADER_PG_DSN")
SQL = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
pytestmark = pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")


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


def _prepare(name: str) -> str:
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    applied = subprocess.run(
        ["psql", _target(name), "-v", "ON_ERROR_STOP=1", "-f", str(SQL)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr
    return name


def _trial(key: str, seed: int) -> dict[str, object]:
    return {
        "experiment_id": "exp",
        "trial_key": key,
        "kind": "backtest",
        "role": "candidate",
        "strategy_id": "swing",
        "strategy_version": "1",
        "git_commit": "abc",
        "data_snapshot_hash": "snap",
        "model_name_version": "jev-1",
        "prompt_hash": "prompt",
        "cost_model_version": "cost",
        "thresholds_version": "thr",
        "seed": seed,
        "window_start": "2026-01-01",
        "window_end": "2026-06-01",
        "params_hash": "params",
    }


@pytest.fixture(scope="module")
def database() -> str:
    name = _prepare("trial_registry_writer")
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_app_role_appends_a_chain_that_verifies(database: str) -> None:
    session = PsqlSession(_target(database))
    session.query("SET ROLE trader_app")
    assert session.query("SELECT current_user") == "trader_app"
    first = append_trial(session, _trial("key-a", 1))
    second = append_trial(session, _trial("key-b", 2))
    quoted = _trial("key-c", 3)
    quoted["experiment_id"] = 'exp "3"'
    third = append_trial(session, quoted)
    assert second["prev_row_hash"] == first["row_hash"]
    assert third["prev_row_hash"] == second["row_hash"]
    rows = read_trials(session)
    verify_trial_chain(rows)
    assert [row["trial_key"] for row in rows] == ["key-a", "key-b", "key-c"]
    assert rows[2]["experiment_id"] == 'exp "3"'
    append_event(
        session,
        {"trial_id": first["trial_id"], "event": "finished", "detail": "done"},
    )
    is_null = session.query(
        "SELECT mlflow_run_id IS NULL FROM trial_registry_event "
        "WHERE event = 'finished'"
    )
    assert is_null == "t"
    events = read_events(session)
    assert events[0]["mlflow_run_id"] is None
    verify_event_chain(events)
    session.close()


def test_writer_rejects_a_caller_supplied_row_hash(database: str) -> None:
    session = PsqlSession(_target(database))
    fields = _trial("key-c", 3)
    fields["row_hash"] = "hash"
    with pytest.raises(ValueError, match="writer assigns"):
        append_trial(session, fields)
    session.close()


def test_disabled_trigger_mutation_fails_verification() -> None:
    name = _prepare("trial_registry_tamper")
    session = PsqlSession(_target(name))
    session.query("SET ROLE trader_app")
    append_trial(session, _trial("key-a", 1))
    session.close()
    _psql(name, "ALTER TABLE trial_registry DISABLE TRIGGER USER")
    updated = _psql(name, "UPDATE trial_registry SET seed = 99")
    assert updated.returncode == 0, updated.stderr
    _psql(name, "ALTER TABLE trial_registry ENABLE TRIGGER USER")
    session = PsqlSession(_target(name))
    rows = read_trials(session)
    session.close()
    with pytest.raises(ValueError, match="row hash"):
        verify_trial_chain(rows)
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_concurrent_writers_produce_one_chain() -> None:
    name = _prepare("trial_registry_concurrent")
    errors: list[BaseException] = []

    def append_many(worker: int) -> None:
        try:
            session = PsqlSession(_target(name))
            session.query("SET ROLE trader_app")
            for offset in range(4):
                append_trial(
                    session, _trial(f"w{worker}-{offset}", worker * 10 + offset)
                )
            session.close()
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=append_many, args=(worker,)) for worker in (1, 2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    session = PsqlSession(_target(name))
    rows = read_trials(session)
    session.close()
    verify_trial_chain(rows)
    assert len(rows) == 8
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
