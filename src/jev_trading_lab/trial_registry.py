"""Append-only trial registry hashes, writer, and the DSR trial count.

``row_hash`` is ``canonical_hash`` over integers and strings. Timestamps enter
the hash as UTC epoch microseconds. Naive datetimes are rejected. Nullable text
(``mlflow_run_id``) is hashed as ``""``; the writer and the verifier both use
``_hash_value`` for that mapping.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime

from jev_trading_lab.core.ids import canonical_hash
from jev_trading_lab.core.time import datetime_to_utc_us

HashRow = Callable[[Mapping[str, object]], str]

TRIAL_HASH_FIELDS: tuple[str, ...] = (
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
)
EVENT_HASH_FIELDS: tuple[str, ...] = (
    "event_id",
    "trial_id",
    "recorded_at",
    "event",
    "mlflow_run_id",
    "detail",
    "prev_row_hash",
)
_INT_FIELDS = frozenset({"trial_id", "event_id", "seed", "recorded_at"})
_NULLABLE_TEXT = frozenset({"mlflow_run_id"})
DSR_KINDS = frozenset({"backtest", "llm_eval"})
TRIAL_ADVISORY_LOCK = 814_271_001
EVENT_ADVISORY_LOCK = 814_271_002
_TRIAL_INPUTS: tuple[str, ...] = (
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
)
_SENTINEL = "___JEV_END_7f3a___"


def recorded_at_us(value: datetime) -> int:
    """Return UTC epoch microseconds. Naive datetimes are rejected."""
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("recorded_at must be a timezone-aware datetime")
    return datetime_to_utc_us(value)


def trial_row_hash(fields: Mapping[str, object]) -> str:
    """Hash one start row, excluding ``row_hash`` itself."""
    return canonical_hash("trial_registry", _payload(fields, TRIAL_HASH_FIELDS))


def event_row_hash(fields: Mapping[str, object]) -> str:
    """Hash one registry event, excluding ``row_hash`` itself."""
    return canonical_hash("trial_registry_event", _payload(fields, EVENT_HASH_FIELDS))


def verify_row_chain(rows: Sequence[Mapping[str, object]], hash_row: HashRow) -> None:
    """Raise when a row hash or its link to the previous row was tampered with."""
    previous = ""
    for row in rows:
        prev = row.get("prev_row_hash")
        current = row.get("row_hash")
        if type(prev) is not str or type(current) is not str:
            raise ValueError("hash chain fields must be strings")
        if prev != previous:
            raise ValueError("trial registry hash chain is broken")
        if current != hash_row(row):
            raise ValueError("trial registry row hash does not match its fields")
        previous = current


def verify_trial_chain(rows: Sequence[Mapping[str, object]]) -> None:
    """Verify start rows in insert order."""
    verify_row_chain(rows, trial_row_hash)


def verify_event_chain(rows: Sequence[Mapping[str, object]]) -> None:
    """Verify event rows in insert order."""
    verify_row_chain(rows, event_row_hash)


def dsr_trial_count(rows: Sequence[Mapping[str, str]]) -> int:
    """Count distinct candidate backtest and llm_eval trial keys.

    Folds that share a ``trial_key`` count once. Baselines and other kinds
    are not trials for the deflated Sharpe ratio.
    """
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise ValueError("registry rows must be a sequence")
    keys: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("registry rows must be mappings")
        role = row.get("role")
        kind = row.get("kind")
        trial_key = row.get("trial_key")
        if type(role) is not str or type(kind) is not str or type(trial_key) is not str:
            raise ValueError("role, kind and trial_key must be strings")
        if role == "candidate" and kind in DSR_KINDS:
            keys.add(trial_key)
    return len(keys)


def _payload(
    fields: Mapping[str, object], names: tuple[str, ...]
) -> dict[str, int | str]:
    payload: dict[str, int | str] = {}
    for name in names:
        if name not in fields:
            raise ValueError(f"missing registry field {name}")
        payload[name] = _hash_value(name, fields[name])
    return payload


def _hash_value(name: str, value: object) -> int | str:
    """Canonicalise one hash field. Nullable text ``None`` becomes ``""``."""
    if name in _NULLABLE_TEXT and value is None:
        value = ""
    if name == "recorded_at":
        if type(value) is datetime:
            return recorded_at_us(value)
        if type(value) is int:
            return value
        raise ValueError(
            "recorded_at must be a timezone-aware datetime or epoch microseconds"
        )
    if name in {"window_start", "window_end"} and type(value) is date:
        return value.isoformat()
    if name in _INT_FIELDS:
        if type(value) is not int:
            raise ValueError(f"{name} must be an integer")
        return value
    if type(value) is not str:
        raise ValueError(f"{name} must be a string")
    return value


class PsqlSession:
    """One ``psql`` session. Statements share a transaction after ``BEGIN``."""

    def __init__(self, dsn: str) -> None:
        if type(dsn) is not str or dsn == "":
            raise ValueError("dsn must be a non-empty string")
        self._proc = subprocess.Popen(
            [
                "stdbuf",
                "-oL",
                "-eL",
                "psql",
                dsn,
                "-X",
                "-q",
                "-A",
                "-t",
                "-v",
                "ON_ERROR_STOP=1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=0,
        )

    def query(self, sql: str) -> str:
        """Run one statement. Return tuples-only text, without a trailing newline."""
        if self._proc.poll() is not None:
            raise RuntimeError("psql session is closed")
        stdin = self._proc.stdin
        stdout = self._proc.stdout
        stderr = self._proc.stderr
        if stdin is None or stdout is None or stderr is None:
            raise RuntimeError("psql session is closed")
        statement = sql.strip().rstrip(";")
        stdin.write(f"{statement};\nSELECT '{_SENTINEL}';\n")
        stdin.flush()
        lines: list[str] = []
        while True:
            line = stdout.readline()
            if line == "":
                self._proc.wait(timeout=5)
                raise RuntimeError(stderr.read().strip() or "psql closed")
            if line.strip() == _SENTINEL:
                text = "".join(lines)
                return text[:-1] if text.endswith("\n") else text
            lines.append(line)

    def close(self) -> None:
        if self._proc.poll() is None:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
            self._proc.wait(timeout=5)


def append_trial(
    session: PsqlSession, fields: Mapping[str, object]
) -> dict[str, object]:
    """Append one trial in a single transaction. The database assigns the chain fields.

    ``OVERRIDING SYSTEM VALUE`` works for ``trader_app`` with ``INSERT`` only on
    PostgreSQL 16, so this does not use a security-definer function.
    """
    values = _trial_values(fields)
    return _append(
        session,
        lock=TRIAL_ADVISORY_LOCK,
        sequence="trial_registry_trial_id_seq",
        table="trial_registry",
        id_column="trial_id",
        hash_fields=TRIAL_HASH_FIELDS,
        hash_row=trial_row_hash,
        values=values,
    )


def append_event(
    session: PsqlSession, fields: Mapping[str, object]
) -> dict[str, object]:
    """Append one event. ``mlflow_run_id`` may be omitted and is stored as NULL."""
    values = _event_values(fields)
    return _append(
        session,
        lock=EVENT_ADVISORY_LOCK,
        sequence="trial_registry_event_event_id_seq",
        table="trial_registry_event",
        id_column="event_id",
        hash_fields=EVENT_HASH_FIELDS,
        hash_row=event_row_hash,
        values=values,
    )


def read_trials(session: PsqlSession) -> list[dict[str, object]]:
    """Read trial rows in chain order. ``recorded_at`` is epoch microseconds."""
    return _read_json(
        session,
        """
        SELECT row_to_json(q)::text FROM (
            SELECT trial_id,
                   ((EXTRACT(EPOCH FROM recorded_at) * 1000000)::bigint) AS recorded_at,
                   experiment_id, trial_key, kind, role, strategy_id, strategy_version,
                   git_commit, data_snapshot_hash, model_name_version, prompt_hash,
                   cost_model_version, thresholds_version, seed,
                   window_start::text AS window_start,
                   window_end::text AS window_end,
                   params_hash, prev_row_hash, row_hash
            FROM trial_registry
            ORDER BY trial_id
        ) q
        """,
    )


def read_events(session: PsqlSession) -> list[dict[str, object]]:
    """Read event rows in chain order. A database NULL stays Python ``None``."""
    return _read_json(
        session,
        """
        SELECT row_to_json(q)::text FROM (
            SELECT event_id, trial_id,
                   ((EXTRACT(EPOCH FROM recorded_at) * 1000000)::bigint) AS recorded_at,
                   event, mlflow_run_id, detail, prev_row_hash, row_hash
            FROM trial_registry_event
            ORDER BY event_id
        ) q
        """,
    )


def _append(
    session: PsqlSession,
    *,
    lock: int,
    sequence: str,
    table: str,
    id_column: str,
    hash_fields: tuple[str, ...],
    hash_row: HashRow,
    values: dict[str, object],
) -> dict[str, object]:
    session.query("BEGIN")
    session.query(f"SELECT pg_advisory_xact_lock({lock})")
    tail = session.query(
        f"SELECT row_hash FROM {table} ORDER BY {id_column} DESC LIMIT 1"
    )
    prev = "" if tail == "" else tail
    assigned = int(session.query(f"SELECT nextval('{sequence}')"))
    recorded = int(
        session.query(
            "SELECT (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint"
        )
    )
    row: dict[str, object] = dict(values)
    row[id_column] = assigned
    row["recorded_at"] = recorded
    row["prev_row_hash"] = prev
    row["row_hash"] = hash_row(row)
    columns = ", ".join(hash_fields + ("row_hash",))
    written = hash_fields + ("row_hash",)
    literals = ", ".join(_sql_expr(name, row[name]) for name in written)
    session.query(
        f"INSERT INTO {table} ({columns}) OVERRIDING SYSTEM VALUE VALUES ({literals})"
    )
    session.query("COMMIT")
    return row


def _read_json(session: PsqlSession, sql: str) -> list[dict[str, object]]:
    raw = session.query(sql)
    if raw == "":
        return []
    rows: list[dict[str, object]] = []
    for line in raw.splitlines():
        parsed = json.loads(line)
        if not isinstance(parsed, dict):
            raise ValueError("registry read did not return objects")
        rows.append(parsed)
    return rows


def _trial_values(fields: Mapping[str, object]) -> dict[str, object]:
    _reject_assigned(fields, ("trial_id", "recorded_at", "prev_row_hash", "row_hash"))
    values: dict[str, object] = {}
    for name in _TRIAL_INPUTS:
        if name == "seed":
            seed = fields.get("seed")
            if type(seed) is not int:
                raise ValueError("seed must be an integer")
            values[name] = seed
            continue
        if name in {"window_start", "window_end"}:
            values[name] = _date_text(fields.get(name), name)
            continue
        values[name] = _text(fields.get(name), name)
    start = date.fromisoformat(str(values["window_start"]))
    end = date.fromisoformat(str(values["window_end"]))
    if end < start:
        raise ValueError("window_end must not precede window_start")
    return values


def _event_values(fields: Mapping[str, object]) -> dict[str, object]:
    _reject_assigned(fields, ("event_id", "recorded_at", "prev_row_hash", "row_hash"))
    trial_id = fields.get("trial_id")
    if type(trial_id) is not int:
        raise ValueError("trial_id must be an integer")
    mlflow = fields.get("mlflow_run_id", None)
    if mlflow is not None and type(mlflow) is not str:
        raise ValueError("mlflow_run_id must be a string or null")
    detail = fields.get("detail", "")
    if type(detail) is not str:
        raise ValueError("detail must be a string")
    return {
        "trial_id": trial_id,
        "event": _text(fields.get("event"), "event"),
        "mlflow_run_id": mlflow,
        "detail": detail,
    }


def _reject_assigned(fields: Mapping[str, object], names: tuple[str, ...]) -> None:
    present = [name for name in names if name in fields]
    if present:
        raise ValueError("the writer assigns " + ", ".join(present))


def _text(value: object, name: str) -> str:
    if type(value) is not str or "\x00" in value:
        raise ValueError(f"{name} must be a string")
    return value


def _date_text(value: object, name: str) -> str:
    if type(value) is date:
        return value.isoformat()
    if type(value) is str:
        date.fromisoformat(value)
        return value
    raise ValueError(f"{name} must be a date")


def _sql_expr(name: str, value: object) -> str:
    if name == "recorded_at":
        if type(value) is not int:
            raise ValueError("recorded_at must be epoch microseconds")
        return f"timestamptz 'epoch' + ({value} * interval '1 microsecond')"
    if name in _NULLABLE_TEXT and value is None:
        return "NULL"
    if type(value) is int:
        return str(value)
    if type(value) is str:
        return "'" + value.replace("'", "''") + "'"
    raise ValueError(f"{name} cannot be written")
