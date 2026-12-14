"""The registry SQL grants and triggers match the append-only contract."""

from __future__ import annotations

from pathlib import Path

from jev_trading_lab.trial_registry import EVENT_ADVISORY_LOCK, TRIAL_ADVISORY_LOCK

SQL = (Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql").read_text()


def test_sql_declares_both_tables_and_the_hash_columns() -> None:
    for column in (
        "trial_id",
        "recorded_at",
        "experiment_id",
        "trial_key",
        "kind",
        "role",
        "strategy_id",
        "strategy_version",
        "git_commit",
        "data_snapshot_hash",
        "model_name_version",
        "prompt_hash",
        "cost_model_version",
        "thresholds_version",
        "seed",
        "window_start",
        "window_end",
        "params_hash",
        "prev_row_hash",
        "row_hash",
        "event_id",
        "mlflow_run_id",
        "mlflow_linked",
        "discarded",
    ):
        assert column in SQL
    assert "CREATE TABLE trial_registry (" in SQL
    assert "CREATE TABLE trial_registry_event (" in SQL
    assert "DEFAULT clock_timestamp()" in SQL
    assert "CHECK (window_end >= window_start)" in SQL
    assert "UNIQUE (prev_row_hash)" in SQL
    for column in (
        "experiment_id",
        "trial_key",
        "strategy_id",
        "git_commit",
        "params_hash",
        "row_hash",
    ):
        assert f"{column} <> ''" in SQL


def test_sql_separates_owner_and_app_privileges() -> None:
    assert "OWNER TO trader_owner" in SQL
    assert "GRANT SELECT ON TABLE trial_registry TO trader_app" in SQL
    assert "GRANT SELECT ON TABLE trial_registry_event TO trader_app" in SQL
    assert "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE trial_registry" in SQL
    assert "SECURITY DEFINER" in SQL
    assert SQL.count("SET search_path = pg_catalog, pg_temp") == 3
    assert SQL.count("SET datestyle = 'ISO, YMD'") == 3
    assert SQL.count("SET TimeZone = 'UTC'") == 3
    assert SQL.count("SET extra_float_digits = 3") == 3
    assert "pgcrypto" not in SQL
    assert "pg_catalog.sha256" in SQL
    assert "to_char(window_start, 'YYYY-MM-DD')" in SQL
    assert "to_char(window_end, 'YYYY-MM-DD')" in SQL
    assert "window_start::text" not in SQL
    assert "window_end::text" not in SQL
    assert "pg_catalog, public" not in SQL
    assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC" in SQL
    assert "GRANT EXECUTE ON FUNCTION trial_registry_append(" in SQL
    assert "GRANT EXECUTE ON FUNCTION trial_registry_event_append(" in SQL
    assert f"pg_advisory_xact_lock({TRIAL_ADVISORY_LOCK})" in SQL
    assert f"pg_advisory_xact_lock({EVENT_ADVISORY_LOCK})" in SQL
    assert "GRANT INSERT" not in SQL
    assert "GRANT UPDATE" not in SQL
    assert "GRANT DELETE" not in SQL
    assert "GRANT TRUNCATE" not in SQL
    assert "GRANT USAGE, SELECT ON SEQUENCE" not in SQL


def test_revoke_execute_follows_each_create_function() -> None:
    starts = [
        match.start()
        for match in __import__("re").finditer(
            r"^CREATE (?:OR REPLACE )?FUNCTION ", SQL, __import__("re").M
        )
    ]
    assert len(starts) == 5
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(SQL)
        chunk = SQL[start:end]
        assert "REVOKE EXECUTE ON FUNCTION" in chunk
        if "SECURITY DEFINER" in chunk:
            assert "SET search_path = pg_catalog, pg_temp" in chunk


def test_sql_rejects_update_delete_and_truncate_on_both_tables() -> None:
    assert "BEFORE UPDATE OR DELETE ON trial_registry" in SQL
    assert "BEFORE UPDATE OR DELETE ON trial_registry_event" in SQL
    assert "BEFORE TRUNCATE ON trial_registry" in SQL
    assert "BEFORE TRUNCATE ON trial_registry_event" in SQL
    assert "FOR EACH STATEMENT" in SQL
    assert "RAISE EXCEPTION 'trial_registry % is rejected'" in SQL
