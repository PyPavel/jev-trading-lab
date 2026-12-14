"""Append-only trial registry hashes and the DSR trial count.

``row_hash`` is ``canonical_hash`` over integers and strings only. Timestamps
enter the hash as UTC epoch microseconds. Naive datetimes are rejected.
"""

from __future__ import annotations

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
DSR_KINDS = frozenset({"backtest", "llm_eval"})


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
