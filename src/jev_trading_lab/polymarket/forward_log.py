"""Append-only Polymarket forward forecast log with SHA-256 hash chaining.

Forecast rows are never rewritten. Resolutions append as separate events
(T12). ``verify_log`` / ``replay_log`` fail closed on a broken chain, a
tampered line, a symlink, or a non-canonical record. Q8 scoring keeps the
last forecast with ``recorded_ts <= close_time - 24h`` and excludes
short-duration, one-sided, and pre-cutoff markets from G7.
A market is pre-cutoff when ``open_time <= model_cutoff_date``.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

from jev_trading_lab.core.ids import canonical_json_bytes
from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.eval.cutoff import validate_model_cutoff_date
from jev_trading_lab.metrics import (
    brier,
    brier_market,
    delta_brier,
    delta_brier_ci95_high,
    log_loss,
    resolved_markets,
)

_G7_N_MIN: Final = 200
_G7_EVENTS_MIN: Final = 30
_G7_RESAMPLES_MIN: Final = 10_000
_G7_HORIZON_US: Final = 24 * 60 * 60 * 1_000_000
_FORECAST_KIND: Final = "forecast"
_RESOLUTION_KIND: Final = "resolution"
_HASH_FIELDS_FORECAST: Final = (
    "kind",
    "entry_seq",
    "market_id",
    "event_id",
    "recorded_ts_us",
    "open_time_us",
    "close_time_us",
    "probability",
    "market_probability",
    "one_sided",
    "not_scored",
    "prev_hash",
)
_HASH_FIELDS_RESOLUTION: Final = (
    "kind",
    "entry_seq",
    "market_id",
    "resolved_ts_us",
    "outcome",
    "prev_hash",
)


class ForwardLogSecurityError(OSError):
    """Raised fail-closed when a forward-log path violates file safety."""


class ForwardLogCorruptionError(ValueError):
    """Raised fail-closed when a forward log fails hash-chain verification."""


@dataclass(slots=True)
class _MarketState:
    event_id: str
    open_time_us: int
    close_time_us: int
    resolved: bool = False


@dataclass(frozen=True, slots=True)
class G7Result:
    """Deterministic G7 evaluation of a verified forward log."""

    brier: Decimal
    brier_market: Decimal
    delta_brier: Decimal
    delta_brier_ci95_high: Decimal
    log_loss: Decimal
    resolved_markets: int
    coverage: dict[str, object]
    g7_passed: bool
    scored: tuple[dict[str, object], ...]


def entry_hash(fields: Mapping[str, object]) -> str:
    """Return SHA-256 of the canonical JSON payload excluding ``entry_hash``."""
    kind = fields.get("kind")
    names = (
        _HASH_FIELDS_FORECAST
        if kind == _FORECAST_KIND
        else _HASH_FIELDS_RESOLUTION
        if kind == _RESOLUTION_KIND
        else None
    )
    if names is None:
        raise ValueError("forward log kind must be forecast or resolution")
    payload = {name: fields[name] for name in names}
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


class ForwardLogWriter:
    """Append-only JSONL writer using ``O_APPEND | O_NOFOLLOW`` and fsync."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        if not isinstance(path, (str, os.PathLike)):
            raise TypeError("path must be a path-like object")
        log_path = Path(path)
        _ensure_safe_parent(log_path)
        next_seq = 0
        prev_hash = ""
        markets: dict[str, _MarketState] = {}
        if log_path.exists() or log_path.is_symlink():
            meta = _lstat_regular(log_path)
            if meta.st_size > 0:
                existing = verify_log(log_path)
                next_seq = len(existing)
                prev_hash = str(existing[-1]["entry_hash"])
                markets = _market_index(existing)
        flags = (
            os.O_WRONLY
            | os.O_APPEND
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(log_path, flags, 0o600)
        except OSError as error:
            raise ForwardLogSecurityError(
                f"forward log cannot be opened safely: {log_path}"
            ) from error
        fd_meta = os.fstat(fd)
        if not stat.S_ISREG(fd_meta.st_mode):
            os.close(fd)
            raise ForwardLogSecurityError(
                f"forward log is not a regular file: {log_path}"
            )
        self._path = log_path
        self._fd: int | None = fd
        self._next_seq = next_seq
        self._prev_hash = prev_hash
        self._markets = markets

    @property
    def path(self) -> Path:
        return self._path

    @property
    def entry_count(self) -> int:
        return self._next_seq

    def append_forecast(
        self,
        *,
        market_id: str,
        event_id: str,
        recorded_ts: datetime,
        open_time: datetime,
        close_time: datetime,
        probability: object,
        market_probability: object,
        one_sided: bool = False,
        model_cutoff_date: date | datetime | str | None = None,
    ) -> dict[str, object]:
        recorded_us = _aware_utc_us(recorded_ts, name="recorded_ts")
        open_us = _aware_utc_us(open_time, name="open_time")
        close_us = _aware_utc_us(close_time, name="close_time")
        if recorded_us > close_us:
            raise ValueError("recorded_ts must not be after close_time")
        if close_us < open_us:
            raise ValueError("close_time must not precede open_time")
        if type(one_sided) is not bool:
            raise ValueError("one_sided must be a bool")
        market_id = _nonempty_str(market_id, name="market_id")
        event_id = _nonempty_str(event_id, name="event_id")
        state = self._markets.get(market_id)
        if state is not None:
            if state.resolved:
                raise ValueError("cannot append forecast for a resolved market")
            _require_same_metadata(
                state,
                event_id=event_id,
                open_time_us=open_us,
                close_time_us=close_us,
            )
        not_scored = False
        if model_cutoff_date is not None:
            cutoff = validate_model_cutoff_date(model_cutoff_date, required=True)
            if cutoff is None:
                raise ValueError("model_cutoff_date is required")
            cutoff_us = datetime_to_utc_us(cutoff)
            if open_us <= cutoff_us:
                not_scored = True
        record = {
            "kind": _FORECAST_KIND,
            "entry_seq": self._next_seq,
            "market_id": market_id,
            "event_id": event_id,
            "recorded_ts_us": recorded_us,
            "open_time_us": open_us,
            "close_time_us": close_us,
            "probability": _probability_text(probability, name="probability"),
            "market_probability": _probability_text(
                market_probability, name="market_probability"
            ),
            "one_sided": one_sided,
            "not_scored": not_scored,
            "prev_hash": self._prev_hash,
        }
        stored = self._append(record)
        if state is None:
            self._markets[market_id] = _MarketState(
                event_id=event_id,
                open_time_us=open_us,
                close_time_us=close_us,
            )
        return stored

    def append_resolution(
        self,
        *,
        market_id: str,
        resolved_ts: datetime,
        outcome: object,
    ) -> dict[str, object]:
        if type(outcome) is not int or outcome not in (0, 1):
            raise ValueError("outcome must be a binary integer in {0, 1}")
        market_id = _nonempty_str(market_id, name="market_id")
        resolved_us = _aware_utc_us(resolved_ts, name="resolved_ts")
        state = self._markets.get(market_id)
        if state is None:
            raise ValueError("resolution requires a prior forecast")
        if state.resolved:
            raise ValueError("duplicate resolution is forbidden")
        if resolved_us < state.close_time_us:
            raise ValueError("resolved_ts must not precede close_time")
        record = {
            "kind": _RESOLUTION_KIND,
            "entry_seq": self._next_seq,
            "market_id": market_id,
            "resolved_ts_us": resolved_us,
            "outcome": outcome,
            "prev_hash": self._prev_hash,
        }
        stored = self._append(record)
        state.resolved = True
        return stored

    def _append(self, record: dict[str, object]) -> dict[str, object]:
        if self._fd is None:
            raise RuntimeError("ForwardLogWriter is closed")
        digest = entry_hash(record)
        stored = dict(record)
        stored["entry_hash"] = digest
        line = canonical_json_bytes(stored) + b"\n"
        _write_all(self._fd, line)
        os.fsync(self._fd)
        self._next_seq += 1
        self._prev_hash = digest
        return stored

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            os.fsync(self._fd)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> ForwardLogWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def verify_log(path: str | os.PathLike[str]) -> tuple[dict[str, object], ...]:
    """Read a forward log and fail closed unless the hash chain is intact."""
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError("path must be a path-like object")
    log_path = Path(path)
    fd = _open_readonly(log_path)
    records: list[dict[str, object]] = []
    expected_seq = 0
    expected_prev = ""
    with os.fdopen(fd, "rb") as stream:
        for line_number, raw_line in enumerate(stream, start=1):
            if not raw_line.endswith(b"\n"):
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} has truncated tail"
                )
            body = raw_line[:-1]
            if not body or b"\r" in body:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} is empty or contains CR"
                )
            try:
                parsed = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} invalid JSON: {error}"
                ) from error
            if not isinstance(parsed, dict):
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} root must be a JSON object"
                )
            try:
                canonical = canonical_json_bytes(parsed)
            except (TypeError, ValueError) as error:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} non-canonical value: {error}"
                ) from error
            if canonical != body:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} is not canonical JSON"
                )
            record = _validated_record(parsed, line_number=line_number)
            if record["entry_seq"] != expected_seq:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} entry_seq is not monotonic"
                )
            if record["prev_hash"] != expected_prev:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} hash chain is broken"
                )
            if record["entry_hash"] != entry_hash(record):
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} entry hash does not match"
                )
            records.append(record)
            expected_seq += 1
            expected_prev = str(record["entry_hash"])
    _market_index(records)
    return tuple(records)


def replay_log(path: str | os.PathLike[str]) -> tuple[dict[str, object], ...]:
    """Deterministic replay: re-verify the append-only hash chain."""
    return verify_log(path)


def evaluate_g7(
    path: str | os.PathLike[str],
    *,
    resamples: int = 10_000,
    seed: int = 0,
    model_cutoff_date: date | datetime | str | None = None,
    is_llm: bool = True,
) -> G7Result:
    """Score eligible resolved markets and apply frozen METRICS.md v1 G7 gates."""
    if type(is_llm) is not bool:
        raise ValueError("is_llm must be a bool")
    if type(resamples) is not int or resamples < _G7_RESAMPLES_MIN:
        raise ValueError("resamples must be an integer >= 10000")
    if is_llm and model_cutoff_date is None:
        raise ValueError("model_cutoff_date is required")
    records = verify_log(path)
    cutoff_us: int | None = None
    if model_cutoff_date is not None:
        cutoff = validate_model_cutoff_date(model_cutoff_date, required=True)
        if cutoff is None:
            raise ValueError("model_cutoff_date is required")
        cutoff_us = datetime_to_utc_us(cutoff)

    forecasts: dict[str, list[dict[str, object]]] = {}
    resolutions: dict[str, dict[str, object]] = {}
    for record in records:
        market_id = str(record["market_id"])
        if record["kind"] == _FORECAST_KIND:
            forecasts.setdefault(market_id, []).append(record)
        else:
            if market_id in resolutions:
                raise ForwardLogCorruptionError("duplicate resolution is forbidden")
            resolutions[market_id] = record

    scored: list[dict[str, object]] = []
    excluded_short = 0
    excluded_one_sided = 0
    excluded_not_scored = 0
    excluded_no_forecast = 0
    resolved_logged = 0

    for market_id, resolution in resolutions.items():
        resolved_logged += 1
        rows = forecasts.get(market_id, [])
        if not rows:
            excluded_no_forecast += 1
            continue
        latest_meta = rows[-1]
        open_us = _record_int(latest_meta, "open_time_us")
        close_us = _record_int(latest_meta, "close_time_us")
        not_scored = any(bool(row["not_scored"]) for row in rows)
        if cutoff_us is not None and open_us <= cutoff_us:
            not_scored = True
        if not_scored:
            excluded_not_scored += 1
            continue
        if close_us - open_us < _G7_HORIZON_US:
            excluded_short += 1
            continue
        eligible = [
            row
            for row in rows
            if _record_int(row, "recorded_ts_us") <= close_us - _G7_HORIZON_US
        ]
        if not eligible:
            excluded_no_forecast += 1
            continue
        chosen = max(
            eligible,
            key=lambda row: (
                _record_int(row, "recorded_ts_us"),
                _record_int(row, "entry_seq"),
            ),
        )
        if bool(chosen["one_sided"]):
            excluded_one_sided += 1
            continue
        scored.append(
            {
                "market_id": market_id,
                "event_id": str(chosen["event_id"]),
                "probability": Decimal(str(chosen["probability"])),
                "market_probability": Decimal(str(chosen["market_probability"])),
                "outcome": _record_int(resolution, "outcome"),
                "entry_hash": str(chosen["entry_hash"]),
                "recorded_ts_us": _record_int(chosen, "recorded_ts_us"),
            }
        )

    scored_count = len(scored)
    coverage_ratio = (
        Decimal(0)
        if resolved_logged == 0
        else Decimal(scored_count) / Decimal(resolved_logged)
    )
    coverage: dict[str, object] = {
        "scored_markets": scored_count,
        "excluded_short_duration": excluded_short,
        "excluded_one_sided": excluded_one_sided,
        "excluded_not_scored": excluded_not_scored,
        "excluded_no_eligible_forecast": excluded_no_forecast,
        "resolved_logged": resolved_logged,
        "coverage_ratio": coverage_ratio,
    }
    if scored_count == 0:
        raise ValueError("G7 evaluation requires at least one scored market")

    probabilities = tuple(row["probability"] for row in scored)
    mids = tuple(row["market_probability"] for row in scored)
    outcomes = tuple(_record_int(row, "outcome") for row in scored)
    events = tuple(str(row["event_id"]) for row in scored)
    score = brier(probabilities, outcomes)
    market_score = brier_market(mids, outcomes)
    delta = delta_brier(probabilities, mids, outcomes)
    ci_high = delta_brier_ci95_high(
        probabilities,
        mids,
        outcomes,
        events,
        resamples=resamples,
        seed=seed,
    )
    n_resolved = resolved_markets(scored_count)
    unique_events = len(set(events))
    passed = n_resolved >= _G7_N_MIN and unique_events >= _G7_EVENTS_MIN and ci_high < 0
    return G7Result(
        brier=score,
        brier_market=market_score,
        delta_brier=delta,
        delta_brier_ci95_high=ci_high,
        log_loss=log_loss(probabilities, outcomes),
        resolved_markets=n_resolved,
        coverage=coverage,
        g7_passed=passed,
        scored=tuple(scored),
    )


def _validated_record(
    parsed: Mapping[str, object], *, line_number: int
) -> dict[str, object]:
    kind = parsed.get("kind")
    if kind == _FORECAST_KIND:
        required = set(_HASH_FIELDS_FORECAST) | {"entry_hash"}
    elif kind == _RESOLUTION_KIND:
        required = set(_HASH_FIELDS_RESOLUTION) | {"entry_hash"}
    else:
        raise ForwardLogCorruptionError(
            f"forward log line {line_number} has unknown kind"
        )
    if set(parsed) != required:
        raise ForwardLogCorruptionError(
            f"forward log line {line_number} has unexpected fields"
        )
    record = dict(parsed)
    if type(record["entry_seq"]) is not int or int(record["entry_seq"]) < 0:
        raise ForwardLogCorruptionError(
            f"forward log line {line_number} entry_seq must be a non-negative int"
        )
    if type(record["prev_hash"]) is not str or type(record["entry_hash"]) is not str:
        raise ForwardLogCorruptionError(
            f"forward log line {line_number} hash fields must be strings"
        )
    if type(record["market_id"]) is not str or record["market_id"] == "":
        raise ForwardLogCorruptionError(
            f"forward log line {line_number} market_id must be a non-empty string"
        )
    if kind == _FORECAST_KIND:
        if (
            type(record["one_sided"]) is not bool
            or type(record["not_scored"]) is not bool
        ):
            raise ForwardLogCorruptionError(
                f"forward log line {line_number} flags must be bools"
            )
        if type(record["event_id"]) is not str or record["event_id"] == "":
            raise ForwardLogCorruptionError(
                f"forward log line {line_number} event_id must be a non-empty string"
            )
        for name in ("recorded_ts_us", "open_time_us", "close_time_us"):
            if type(record[name]) is not int:
                raise ForwardLogCorruptionError(
                    f"forward log line {line_number} {name} must be an integer"
                )
        _probability_text(record["probability"], name="probability")
        _probability_text(record["market_probability"], name="market_probability")
    else:
        if type(record["outcome"]) is not int or record["outcome"] not in (0, 1):
            raise ForwardLogCorruptionError(
                f"forward log line {line_number} outcome must be 0 or 1"
            )
        if type(record["resolved_ts_us"]) is not int:
            raise ForwardLogCorruptionError(
                f"forward log line {line_number} resolved_ts_us must be an integer"
            )
    return record


def _probability_text(value: object, *, name: str) -> str:
    if type(value) is bool:
        raise ValueError(f"{name} must not be a bool")
    if type(value) is int:
        if value not in (0, 1):
            raise ValueError(f"{name} must be in [0, 1]")
        parsed = Decimal(value)
    elif type(value) is Decimal:
        parsed = value
    elif type(value) is str:
        try:
            parsed = Decimal(value)
        except Exception as error:
            raise ValueError(f"{name} must be a finite Decimal in [0, 1]") from error
    else:
        raise ValueError(f"{name} must be a finite Decimal in [0, 1]")
    if not parsed.is_finite() or parsed < 0 or parsed > 1:
        raise ValueError(f"{name} must be a finite Decimal in [0, 1]")
    return format(parsed, "f")


def _aware_utc_us(value: object, *, name: str) -> int:
    if type(value) is not datetime:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    try:
        return datetime_to_utc_us(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be UTC-aware") from error


def _require_same_metadata(
    state: _MarketState,
    *,
    event_id: str,
    open_time_us: int,
    close_time_us: int,
) -> None:
    if (
        state.event_id != event_id
        or state.open_time_us != open_time_us
        or state.close_time_us != close_time_us
    ):
        raise ValueError("market metadata diverges")


def _market_index(
    records: list[dict[str, object]] | tuple[dict[str, object], ...],
) -> dict[str, _MarketState]:
    markets: dict[str, _MarketState] = {}
    for record in records:
        market_id = str(record["market_id"])
        if record["kind"] == _FORECAST_KIND:
            event_id = str(record["event_id"])
            open_us = _record_int(record, "open_time_us")
            close_us = _record_int(record, "close_time_us")
            state = markets.get(market_id)
            if state is None:
                markets[market_id] = _MarketState(
                    event_id=event_id,
                    open_time_us=open_us,
                    close_time_us=close_us,
                )
                continue
            if state.resolved:
                raise ForwardLogCorruptionError(
                    "forecast after resolution is forbidden"
                )
            try:
                _require_same_metadata(
                    state,
                    event_id=event_id,
                    open_time_us=open_us,
                    close_time_us=close_us,
                )
            except ValueError as error:
                raise ForwardLogCorruptionError(str(error)) from error
            continue
        state = markets.get(market_id)
        if state is None:
            raise ForwardLogCorruptionError("resolution requires a prior forecast")
        if state.resolved:
            raise ForwardLogCorruptionError("duplicate resolution is forbidden")
        if _record_int(record, "resolved_ts_us") < state.close_time_us:
            raise ForwardLogCorruptionError("resolved_ts must not precede close_time")
        state.resolved = True
    return markets


def _record_int(record: Mapping[str, object], name: str) -> int:
    value = record[name]
    if type(value) is not int:
        raise ForwardLogCorruptionError(f"{name} must be an integer")
    return value


def _nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str or value == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _ensure_safe_parent(path: Path) -> None:
    parent = path.parent
    if parent.exists() or parent.is_symlink():
        try:
            meta = os.lstat(parent)
        except OSError as error:
            raise ForwardLogSecurityError(
                f"forward log parent directory cannot be inspected: {parent}"
            ) from error
        if stat.S_ISLNK(meta.st_mode):
            raise ForwardLogSecurityError(
                f"forward log parent directory must not be a symlink: {parent}"
            )
        if not stat.S_ISDIR(meta.st_mode):
            raise ForwardLogSecurityError(
                f"forward log parent path is not a directory: {parent}"
            )
    else:
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)


def _lstat_regular(path: Path) -> os.stat_result:
    try:
        meta = os.lstat(path)
    except OSError as error:
        raise ForwardLogSecurityError(
            f"forward log path cannot be inspected: {path}"
        ) from error
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
        raise ForwardLogSecurityError(
            f"forward log must be a regular file, not a symlink: {path}"
        )
    return meta


def _open_readonly(path: Path) -> int:
    _lstat_regular(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise ForwardLogSecurityError(
            f"forward log cannot be opened safely: {path}"
        ) from error
    meta = os.fstat(fd)
    if not stat.S_ISREG(meta.st_mode):
        os.close(fd)
        raise ForwardLogSecurityError(f"forward log is not a regular file: {path}")
    return fd


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    offset = 0
    while offset < len(view):
        try:
            written = os.write(fd, view[offset:])
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError(errno.EIO, "forward log write made no progress")
        offset += written
