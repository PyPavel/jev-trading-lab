"""Privilege and trigger checks against a real Postgres.

Skipped unless ``TRADER_PG_DSN`` is a superuser libpq URI. The app role is
not the owner. UPDATE, DELETE and TRUNCATE fail for the app role on both
tables, as do DROP and ``ALTER TABLE ... DISABLE TRIGGER``. The owner role
is blocked by the triggers.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from jev_trading_lab.trial_registry import PsqlSession, append_event, append_trial

DSN = os.environ.get("TRADER_PG_DSN")
SQL = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
pytestmark = pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")

_TRIAL = {
    "experiment_id": "exp",
    "trial_key": "key",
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
    "seed": 1,
    "window_start": "2026-01-01",
    "window_end": "2026-06-01",
    "params_hash": "params",
}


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
    name = "trial_registry_guard"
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
    session = PsqlSession(_target(name))
    session.query("SET ROLE trader_app")
    trial = append_trial(session, _TRIAL)
    append_event(
        session,
        {"trial_id": trial["trial_id"], "event": "finished", "detail": ""},
    )
    session.close()
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_app_role_cannot_insert_a_chosen_id_or_timestamp(database: str) -> None:
    _fail(
        database,
        """
        SET ROLE trader_app;
        INSERT INTO trial_registry (
            trial_id, recorded_at, experiment_id, trial_key, kind, role,
            strategy_id, strategy_version, git_commit, data_snapshot_hash,
            model_name_version, prompt_hash, cost_model_version,
            thresholds_version, seed, window_start, window_end, params_hash,
            prev_row_hash, row_hash
        ) OVERRIDING SYSTEM VALUE VALUES (
            999999, '2020-01-01', 'e', 'k', 'backtest', 'candidate',
            's', '1', 'g', 'd', 'm', 'p', 'c', 't',
            1, '2026-01-01', '2026-06-01', 'params', 'prev', 'row'
        )
        """,
        "permission denied",
    )
    _fail(
        database,
        """
        SET ROLE trader_app;
        INSERT INTO trial_registry_event (
            event_id, trial_id, recorded_at, event, detail, prev_row_hash, row_hash
        ) OVERRIDING SYSTEM VALUE VALUES (
            999999, 1, '2020-01-01', 'finished', '', 'prev', 'row'
        )
        """,
        "permission denied",
    )


@pytest.mark.parametrize("table", ("trial_registry", "trial_registry_event"))
def test_app_role_cannot_update_delete_or_truncate(database: str, table: str) -> None:
    _fail(
        database,
        f"SET ROLE trader_app; UPDATE {table} SET prev_row_hash = 'x'",
        "permission denied",
    )
    _fail(database, f"SET ROLE trader_app; DELETE FROM {table}", "permission denied")
    _fail(database, f"SET ROLE trader_app; TRUNCATE {table}", "permission denied")


def test_role_without_grants_cannot_call_the_append_functions(database: str) -> None:
    created = _psql(
        database,
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles "
        "WHERE rolname = 'trader_nogrant') THEN "
        "CREATE ROLE trader_nogrant NOLOGIN; END IF; END $$",
    )
    assert created.returncode == 0, created.stderr
    _fail(
        database,
        """
        SET ROLE trader_nogrant;
        SELECT trial_registry_append(
            'e', 'k', 'backtest', 'candidate', 's', '1', 'g', 'd', 'm', 'p',
            'c', 't', 1, '2026-01-01', '2026-06-01', 'params'
        )
        """,
        "permission denied",
    )
    _fail(
        database,
        """
        SET ROLE trader_nogrant;
        SELECT trial_registry_event_append(1, 'finished', NULL, '')
        """,
        "permission denied",
    )


def test_app_role_cannot_create_in_public(database: str) -> None:
    _fail(
        database,
        "SET ROLE trader_app; CREATE TABLE public.app_should_not_create(id integer)",
        "permission denied",
    )


def test_app_role_cannot_drop_or_disable_triggers(database: str) -> None:
    _fail(database, "SET ROLE trader_app; DROP TABLE trial_registry", "must be owner")
    _fail(
        database,
        "SET ROLE trader_app; ALTER TABLE trial_registry DISABLE TRIGGER USER",
        "must be owner",
    )


@pytest.mark.parametrize("table", ("trial_registry", "trial_registry_event"))
def test_owner_triggers_reject_update_and_delete(database: str, table: str) -> None:
    _fail(
        database,
        f"SET ROLE trader_owner; UPDATE {table} SET prev_row_hash = 'tamper'",
        "rejected",
    )
    _fail(database, f"SET ROLE trader_owner; DELETE FROM {table}", "rejected")
    if table == "trial_registry_event":
        _fail(database, f"SET ROLE trader_owner; TRUNCATE {table}", "rejected")


def test_second_empty_prev_hash_is_rejected(database: str) -> None:
    _fail(
        database,
        """
        INSERT INTO trial_registry (
            experiment_id, trial_key, kind, role, strategy_id, strategy_version,
            git_commit, data_snapshot_hash, model_name_version, prompt_hash,
            cost_model_version, thresholds_version, seed, window_start, window_end,
            params_hash, prev_row_hash, row_hash
        ) VALUES (
            'exp', 'other', 'backtest', 'candidate', 'swing', '1',
            'abc', 'snap', 'jev-1', 'prompt',
            'cost', 'thr', 2, '2026-01-01', '2026-06-01',
            'params', '', 'row'
        )
        """,
        "trial_registry_prev_hash_unique",
    )


def test_inverted_window_is_rejected(database: str) -> None:
    _fail(
        database,
        """
        INSERT INTO trial_registry (
            experiment_id, trial_key, kind, role, strategy_id, strategy_version,
            git_commit, data_snapshot_hash, model_name_version, prompt_hash,
            cost_model_version, thresholds_version, seed, window_start, window_end,
            params_hash, prev_row_hash, row_hash
        ) VALUES (
            'exp', 'other', 'backtest', 'candidate', 'swing', '1',
            'abc', 'snap', 'jev-1', 'prompt',
            'cost', 'thr', 1, '2026-06-01', '2026-01-01',
            'params', 'not-genesis', 'row'
        )
        """,
        "trial_registry_window_order",
    )


def test_owner_truncate_of_both_tables_hits_the_trigger(database: str) -> None:
    _fail(
        database,
        "SET ROLE trader_owner; TRUNCATE trial_registry, trial_registry_event",
        "rejected",
    )
