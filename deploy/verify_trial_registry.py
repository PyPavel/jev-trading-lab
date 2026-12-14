"""Real trial_registry checks for deploy/verify.sh, run against the compose stack.

Uses the repository's own PsqlSession and chain verifiers. psql is a stand-in
script (made by verify.sh, first on PATH) that runs psql inside the compose
postgres container, so the host needs no Postgres client. TRIAL_PSQL_USER and
the password variable select the role; passwords come from the environment
(never argv) and are never printed.

Checks, as trader_app under hostile session settings (DateStyle, TimeZone,
extra_float_digits): both append functions succeed and chain, the stored dates
are ISO, and verify_trial_chain / verify_event_chain pass on the whole table.
Negative control: as trader_owner, inside a transaction that is ALWAYS rolled
back, disable the row triggers, change a stored field, and require the verifier
to fail; afterwards the triggers must be enabled and the data unchanged.
"""

from __future__ import annotations

import os
import sys

from jev_trading_lab.trial_registry import (
    PsqlSession,
    append_event,
    append_trial,
    read_events,
    read_trials,
    verify_event_chain,
    verify_trial_chain,
)

_failed = False

_TRIAL = {
    "experiment_id": "compose-verify",
    "trial_key": "k-\u00e9\u20ac'\"",
    "kind": "backtest",
    "role": "candidate",
    "strategy_id": "verify",
    "strategy_version": "1",
    "git_commit": "0000000",
    "data_snapshot_hash": "snap",
    "model_name_version": "none",
    "prompt_hash": "prompt",
    "cost_model_version": "cost",
    "thresholds_version": "thr",
    "seed": 7,
    "window_start": "2026-03-04",
    "window_end": "2026-11-12",
    "params_hash": "params",
}


def ok(message: str) -> None:
    print(f"PASS  {message}")


def bad(message: str) -> None:
    global _failed
    _failed = True
    print(f"FAIL  {message}")


def check(condition: bool, message: str) -> None:
    if condition:
        ok(message)
    else:
        bad(message)


def open_session(user: str, password_variable: str) -> PsqlSession:
    os.environ["TRIAL_PSQL_USER"] = user
    os.environ["PGPASSWORD"] = os.environ[password_variable]
    return PsqlSession("compose")


def counts(session: PsqlSession) -> tuple[int, int]:
    trials = int(session.query("SELECT count(*) FROM trial_registry"))
    events = int(session.query("SELECT count(*) FROM trial_registry_event"))
    return trials, events


def chains_verify(session: PsqlSession) -> tuple[bool, str]:
    try:
        verify_trial_chain(read_trials(session))
        verify_event_chain(read_events(session))
    except ValueError as error:
        return False, str(error)
    return True, ""


def append_and_verify() -> None:
    app = open_session("trader_app", "TRADER_APP_PASSWORD")
    try:
        for setting in (
            "SET datestyle = 'SQL, DMY'",
            "SET TimeZone = 'Asia/Tokyo'",
            "SET extra_float_digits = 0",
        ):
            app.query(setting)
        style = app.query("SHOW datestyle")
        check(
            style.startswith("SQL, DMY"), "trader_app session uses DateStyle 'SQL, DMY'"
        )
        before = counts(app)
        first = append_trial(app, _TRIAL)
        second = append_trial(app, {**_TRIAL, "trial_key": "k2", "seed": 8})
        check(
            second["prev_row_hash"] == first["row_hash"],
            "trader_app trial_registry_append succeeds and chains "
            "(prev_row_hash == previous row_hash)",
        )
        check(
            first["window_start"] == "2026-03-04"
            and first["window_end"] == "2026-11-12",
            "append under hostile DateStyle/TimeZone/extra_float_digits "
            "stores ISO dates",
        )
        trial_id = first["trial_id"]
        assert isinstance(trial_id, int)
        one = append_event(
            app,
            {"trial_id": trial_id, "event": "mlflow_linked", "mlflow_run_id": "run-1"},
        )
        two = append_event(
            app,
            {
                "trial_id": trial_id,
                "event": "finished",
                "detail": "caf\u00e9 \u20ac5 it's",
            },
        )
        check(
            two["prev_row_hash"] == one["row_hash"],
            "trader_app trial_registry_event_append succeeds and chains",
        )
        passed, reason = chains_verify(app)
        check(
            passed,
            "Python verify_trial_chain/verify_event_chain pass on the whole registry"
            + (f" ({reason})" if reason else ""),
        )
        after = counts(app)
        check(
            after == (before[0] + 2, before[1] + 2),
            f"row counts grew by exactly the appended rows ({before} -> {after})",
        )
    finally:
        app.close()


def negative_control() -> None:
    app = open_session("trader_app", "TRADER_APP_PASSWORD")
    owner = open_session("trader_owner", "TRADER_OWNER_PASSWORD")
    try:
        before = counts(app)
        trial_failed = ""
        event_failed = ""
        owner.query("BEGIN")
        try:
            owner.query(
                "ALTER TABLE trial_registry "
                "DISABLE TRIGGER trial_registry_reject_row_write"
            )
            owner.query(
                "ALTER TABLE trial_registry_event "
                "DISABLE TRIGGER trial_registry_event_reject_row_write"
            )
            owner.query(
                "UPDATE trial_registry SET seed = seed + 1 "
                "WHERE trial_id = (SELECT max(trial_id) FROM trial_registry)"
            )
            try:
                verify_trial_chain(read_trials(owner))
            except ValueError as error:
                trial_failed = str(error)
            owner.query(
                "UPDATE trial_registry_event SET detail = detail || 'x' "
                "WHERE event_id = (SELECT max(event_id) FROM trial_registry_event)"
            )
            try:
                verify_event_chain(read_events(owner))
            except ValueError as error:
                event_failed = str(error)
        finally:
            owner.query("ROLLBACK")
        check(
            "does not match its fields" in trial_failed,
            "negative control: tampered trial row is detected by verify_trial_chain "
            f"({trial_failed or 'NOT DETECTED'})",
        )
        check(
            "does not match its fields" in event_failed,
            "negative control: tampered event row is detected by verify_event_chain "
            f"({event_failed or 'NOT DETECTED'})",
        )
        states = app.query(
            "SELECT string_agg(tgenabled::text, ',' ORDER BY tgname) FROM pg_trigger "
            "WHERE tgrelid IN ('trial_registry'::regclass, "
            "'trial_registry_event'::regclass) AND NOT tgisinternal"
        )
        check(
            states == "O,O,O,O",
            "negative control was rolled back: all 4 reject triggers enabled "
            f"({states})",
        )
        passed, reason = chains_verify(app)
        check(
            passed,
            "negative control was rolled back: registry chains verify again"
            + (f" ({reason})" if reason else ""),
        )
        check(
            counts(app) == before,
            "negative control left row counts unchanged",
        )
    finally:
        owner.close()
        app.close()


def main() -> int:
    for step in (append_and_verify, negative_control):
        try:
            step()
        except Exception as error:  # noqa: BLE001 - report, never traceback with env
            bad(f"{step.__name__} aborted: {type(error).__name__}: {str(error)[:300]}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
