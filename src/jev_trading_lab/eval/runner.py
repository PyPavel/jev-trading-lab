"""End-to-end deterministic evaluation runner and append-only decision journal (P3-5).

Wires the full strictly causal evaluation pipeline across walk-forward OOS folds:

``PIT Gateway (eval/pit_gateway.py) -> LLM Signal Adapter (llm/client.py) ->
Deterministic Risk Layer (risk/layer.py) -> PortfolioLedger (ledger.py)``

Key invariants:
- Offline mock transport (``OfflineMockTransport``) is the default — zero paid
  LLM API calls and zero network or broker imports/calls (ADR-2).
- All money, sizing, PnL, and LLM cost arithmetic executes in strict built-in
  ``int`` micros (``1_000_000 = $1.00`` or ``1.0`` share; ``bool`` rejected).
  Floats appear only at explicit reporting / MLflow boundaries.
- Q4 / C6 LLM cost accounting: ``budget="live"`` LLM spend is deducted from
  candidate cash/equity via :meth:`PortfolioLedger.record_llm_cost` (reducing
  candidate ``net_return`` while preserving exact T6 conservation);
  ``budget="research"`` spend (including G6 stability reruns) is tracked
  separately and never deducted from PnL.
- Append-only canonical JSONL decision journal with hash chaining and **no**
  10k-entry cap, paired with :func:`replay_decision_journal` verifying 100%
  identical ``events_hash`` and ``state_hash`` (T7).
- Q2 pre-run ``trial_registry`` writes (folds share ``trial_key``;
  ``role="candidate"`` vs ``role="baseline"``; ``kind in ("backtest", "llm_eval")``)
  and T14 whitelisted MLflow params/metrics validation explicitly passing
  ``is_llm``.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, Protocol

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.ids import (
    CanonicalValue,
    canonical_hash,
    canonical_json_bytes,
)
from jev_trading_lab.core.time import (
    utc_us_to_datetime,
    validate_utc_us,
)
from jev_trading_lab.eval.baselines import (
    BuyAndHoldBaseline,
    BuyAndHoldConfig,
    RandomBaselineSuiteResult,
    SeededRandomConfig,
    SimpleMomentumBaseline,
    SimpleMomentumConfig,
    run_random_baseline_suite,
)
from jev_trading_lab.eval.cutoff import (
    CutoffDateInput,
    CutoffGuardConfig,
    CutoffGuardResult,
    evaluate_cutoff_guard,
    format_cutoff_date_utc,
    validate_model_cutoff_date,
)
from jev_trading_lab.eval.mlflow_params import (
    MlflowParams,
    build_eval_mlflow_metrics,
    build_eval_mlflow_params,
    validate_logged_metrics,
    validate_logged_params,
)
from jev_trading_lab.eval.pit_gateway import (
    MarketSnapshot,
    PITGateway,
    PITRecord,
    UniverseMember,
    fixed_clock,
    make_raw_bar,
)
from jev_trading_lab.eval.stability import (
    StabilityConfig,
    StabilityReport,
    run_stability_check,
)
from jev_trading_lab.eval.walk_forward import (
    BacktestResult,
    EvaluationMetrics,
    EvaluationRole,
    FoldResult,
    WalkForwardConfig,
    WalkForwardFold,
    WalkForwardResult,
    _action_ts,
    _compute_metrics,
    _SimulationClock,
    generate_folds,
    run_walk_forward,
)
from jev_trading_lab.ledger import (
    MICRO,
    ClosedTrade,
    CorporateAction,
    CostModel,
    EndOfRunSummary,
    ExecutionConfig,
    ExitReason,
    Fill,
    LedgerSnapshot,
    MarketBar,
    Order,
    OrderType,
    PortfolioLedger,
    Side,
    TimeInForce,
    UnmodelledCorporateAction,
    round_half_to_even,
    validate_raw_bars,
)
from jev_trading_lab.llm.budget import (
    VALID_BUDGETS,
    BudgetExceededError,
    BudgetKind,
)
from jev_trading_lab.llm.client import (
    DEFAULT_SCHEMA_VERSION,
    LLMCallResult,
    LLMRequest,
    LLMSignalClient,
    OfflineMockTransport,
    SignalMandate,
)
from jev_trading_lab.risk.contracts import (
    BPS_SCALE,
    MAX_INT64,
    PortfolioRiskState,
    QuoteSnapshot,
    RiskVerdict,
    Signal,
    SignalSide,
    normalize_symbol,
)
from jev_trading_lab.risk.layer import DeterministicRiskLayer, RiskConfig
from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.trial_registry import (
    DSR_KINDS,
    PsqlSession,
    dsr_trial_count,
    event_row_hash,
    trial_row_hash,
    verify_event_chain,
    verify_trial_chain,
)
from jev_trading_lab.trial_registry import (
    append_event as psql_append_event,
)
from jev_trading_lab.trial_registry import (
    append_trial as psql_append_trial,
)

DECISION_JOURNAL_SCHEMA_VERSION: Final[str] = "decision_journal.v1"
DEFAULT_EVAL_PROMPT: Final[str] = (
    "Evaluate the strictly point-in-time market snapshot and emit a strict "
    "signal.v1 JSON object."
)

JournalOutcome = Literal[
    "ok",
    "error",
    "rate_limited",
    "invalid_json",
    "out_of_mandate",
    "budget_exceeded",
]
_VALID_JOURNAL_OUTCOMES: Final[frozenset[str]] = frozenset(
    {
        "ok",
        "error",
        "rate_limited",
        "invalid_json",
        "out_of_mandate",
        "budget_exceeded",
    }
)
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "asof_ts_us",
        "budget",
        "cache_hit",
        "cache_key",
        "entry_seq",
        "fill",
        "fills",
        "fold_id",
        "input_hash",
        "llm_cost_detail",
        "llm_cost_micros",
        "llm_outcome",
        "mlflow_run_id",
        "model",
        "model_version",
        "order",
        "prev_record_hash",
        "prompt_hash",
        "raw_output",
        "record_hash",
        "risk_verdict",
        "schema_version",
        "signal",
        "strategy_id",
        "symbol",
    }
)
_DEFAULT_TRIAL_CLOCK_START_US: Final[int] = 1_700_000_000_000_000


class JournalSecurityError(OSError):
    """Raised fail-closed when a decision journal path violates file safety."""


class JournalCorruptionError(ValueError):
    """Raised fail-closed when a decision journal fails canonical/hash verification."""


class JournalReplayMismatchError(ValueError):
    """Raised fail-closed when journal replay hashes differ from expected hashes."""


class TrialRegistrySink(Protocol):
    """Append-only writer interface for ``trial_registry`` and lifecycle events."""

    def append_trial(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Persist one starting row in ``trial_registry`` pre-run."""
        ...

    def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Persist one lifecycle event in ``trial_registry_event``."""
        ...


class EvalMlflowLogger(Protocol):
    """Injectable MLflow logger receiving strictly whitelisted params & metrics."""

    def __call__(
        self,
        *,
        experiment_id: str,
        params: Mapping[str, str],
        metrics: Mapping[str, float],
        trial_id: int | None,
        is_llm: bool,
        run_id: str | None = None,
    ) -> str:
        """Log validated whitelisted params and metrics and return the run id."""
        ...


CandidateRequestBuilder = Callable[
    [MarketSnapshot, LedgerSnapshot, str, int, int],
    LLMRequest,
]


def _require_int(
    value: object,
    *,
    name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return value


def _require_bool(value: object, *, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value.strip() == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string without NUL bytes")
    return value


def _require_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if "\x00" in value:
        raise ValueError(f"{name} must not contain NUL bytes")
    return value


def _require_sha256(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256")
    return value


def _require_positive_utc_us(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    validated = validate_utc_us(value)
    if validated <= 0:
        raise ValueError(f"{name} must be > 0")
    return validated


def _reject_json_constant(token: str) -> object:
    raise JournalCorruptionError(f"non-finite JSON constant is forbidden: {token!r}")


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise JournalCorruptionError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _freeze_canonical_mapping(
    value: object,
    *,
    name: str,
) -> Mapping[str, CanonicalValue]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping")
    encoded = canonical_json_bytes(value)
    decoded = json.loads(encoded.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise TypeError(f"{name} must serialize to a JSON object")
    return MappingProxyType(decoded)


def _thaw_mapping(value: Mapping[str, CanonicalValue]) -> dict[str, CanonicalValue]:
    return {key: value[key] for key in sorted(value)}


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    offset = 0
    while offset < len(view):
        try:
            written = os.write(fd, view[offset:])
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError(errno.EIO, "journal write made no progress")
        offset += written


def _ensure_safe_parent(path: Path) -> None:
    parent = path.parent
    if parent.exists() or parent.is_symlink():
        try:
            meta = os.lstat(parent)
        except OSError as error:
            raise JournalSecurityError(
                f"journal parent directory cannot be inspected: {parent}"
            ) from error
        if stat.S_ISLNK(meta.st_mode):
            raise JournalSecurityError(
                f"journal parent directory must not be a symlink: {parent}"
            )
        if not stat.S_ISDIR(meta.st_mode):
            raise JournalSecurityError(
                f"journal parent path is not a directory: {parent}"
            )
    else:
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)


def _validate_clean_output_file(path: Path, *, label: str) -> None:
    """Fail closed before any writes if an output artifact exists or is unsafe."""
    _ensure_safe_parent(path)
    if path.exists() or path.is_symlink():
        try:
            meta = os.lstat(path)
        except OSError as error:
            raise JournalSecurityError(
                f"{label} path cannot be inspected: {path}"
            ) from error
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
            raise JournalSecurityError(f"{label} must be a regular file: {path}")
        raise FileExistsError(f"{label} already exists: {path}")


def _open_journal_readonly(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise JournalSecurityError(
            f"decision journal cannot be opened safely (symlink or permission): {path}"
        ) from error
    meta = os.fstat(fd)
    if not stat.S_ISREG(meta.st_mode):
        os.close(fd)
        raise JournalSecurityError(f"decision journal is not a regular file: {path}")
    return fd


def _order_from_canonical(data: Mapping[str, object]) -> Order:
    side_raw = data.get("side")
    order_type_raw = data.get("order_type")
    exit_reason_raw = data.get("exit_reason")
    tif_raw = data.get("tif")
    if side_raw not in ("BUY", "SELL"):
        raise JournalCorruptionError(f"invalid order side: {side_raw!r}")
    if order_type_raw != "MKT_NEXT_OPEN":
        raise JournalCorruptionError(f"invalid order_type: {order_type_raw!r}")
    if exit_reason_raw is not None and exit_reason_raw not in (
        "signal",
        "stop",
        "horizon",
        "delisted",
    ):
        raise JournalCorruptionError(f"invalid order exit_reason: {exit_reason_raw!r}")
    if tif_raw not in ("DAY", "CARRY"):
        raise JournalCorruptionError(f"invalid order tif: {tif_raw!r}")
    side: Side = side_raw
    order_type: OrderType = order_type_raw
    exit_reason: ExitReason | None = exit_reason_raw
    tif: TimeInForce = tif_raw
    try:
        return Order(
            client_order_id=data["client_order_id"],  # type: ignore[arg-type]
            signal_id=data["signal_id"],  # type: ignore[arg-type]
            instrument_id=data["instrument_id"],  # type: ignore[arg-type]
            side=side,
            qty_units=data["qty_units"],  # type: ignore[arg-type]
            order_type=order_type,
            created_asof_ts=data["created_asof_ts"],  # type: ignore[arg-type]
            earliest_fill_bar_ts=data["earliest_fill_bar_ts"],  # type: ignore[arg-type]
            exit_reason=exit_reason,
            stop_micros=data.get("stop_micros"),  # type: ignore[arg-type]
            horizon_bars=data.get("horizon_bars"),  # type: ignore[arg-type]
            tif=tif,
            carry_bars=data.get("carry_bars"),  # type: ignore[arg-type]
        )
    except (KeyError, TypeError, ValueError) as error:
        raise JournalCorruptionError(f"invalid canonical order: {error}") from error


@dataclass(frozen=True, slots=True)
class DecisionJournalRecord:
    """Immutable hash-chained canonical JSONL record for one evaluation decision."""

    schema_version: str
    entry_seq: int
    fold_id: int
    asof_ts_us: int
    symbol: str
    strategy_id: str
    model: str
    model_version: str
    prompt_hash: str
    input_hash: str
    cache_key: str
    cache_hit: bool
    budget: BudgetKind
    llm_outcome: JournalOutcome
    llm_cost_micros: int
    llm_cost_detail: str
    raw_output: str | None
    signal: Mapping[str, CanonicalValue] | None
    risk_verdict: Mapping[str, CanonicalValue] | None
    order: Mapping[str, CanonicalValue] | None
    fill: Mapping[str, CanonicalValue] | None
    fills: tuple[Mapping[str, CanonicalValue], ...]
    mlflow_run_id: str | None
    prev_record_hash: str
    record_hash: str

    def __post_init__(self) -> None:
        if self.schema_version != DECISION_JOURNAL_SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {DECISION_JOURNAL_SCHEMA_VERSION!r}"
            )
        _require_int(self.entry_seq, name="entry_seq", minimum=0, maximum=MAX_INT64)
        _require_int(self.fold_id, name="fold_id", minimum=0, maximum=MAX_INT64)
        _require_positive_utc_us(self.asof_ts_us, name="asof_ts_us")
        _require_nonempty_str(self.symbol, name="symbol")
        _require_nonempty_str(self.strategy_id, name="strategy_id")
        _require_nonempty_str(self.model, name="model")
        _require_nonempty_str(self.model_version, name="model_version")
        _require_sha256(self.prompt_hash, name="prompt_hash")
        _require_sha256(self.input_hash, name="input_hash")
        _require_sha256(self.cache_key, name="cache_key")
        _require_bool(self.cache_hit, name="cache_hit")
        if type(self.budget) is not str or self.budget not in VALID_BUDGETS:
            raise ValueError("budget must be 'live' or 'research'")
        if (
            type(self.llm_outcome) is not str
            or self.llm_outcome not in _VALID_JOURNAL_OUTCOMES
        ):
            raise ValueError(f"invalid llm_outcome: {self.llm_outcome!r}")
        _require_int(
            self.llm_cost_micros,
            name="llm_cost_micros",
            minimum=0,
            maximum=MAX_INT64,
        )
        _require_str(self.llm_cost_detail, name="llm_cost_detail")
        if self.raw_output is not None and type(self.raw_output) is not str:
            raise TypeError("raw_output must be a str or None")
        if self.mlflow_run_id is not None:
            _require_nonempty_str(self.mlflow_run_id, name="mlflow_run_id")

        frozen_signal = (
            None
            if self.signal is None
            else _freeze_canonical_mapping(self.signal, name="signal")
        )
        frozen_verdict = (
            None
            if self.risk_verdict is None
            else _freeze_canonical_mapping(self.risk_verdict, name="risk_verdict")
        )
        frozen_order = (
            None
            if self.order is None
            else _freeze_canonical_mapping(self.order, name="order")
        )
        frozen_fill = (
            None
            if self.fill is None
            else _freeze_canonical_mapping(self.fill, name="fill")
        )
        if isinstance(self.fills, (str, bytes)) or not isinstance(
            self.fills, (list, tuple)
        ):
            raise TypeError("fills must be a tuple or list of canonical mappings")
        frozen_fills = tuple(
            _freeze_canonical_mapping(item, name="fills entry") for item in self.fills
        )

        if self.entry_seq == 0:
            if self.prev_record_hash != "":
                raise ValueError("entry_seq=0 must have prev_record_hash=''")
        else:
            _require_sha256(self.prev_record_hash, name="prev_record_hash")

        object.__setattr__(self, "signal", frozen_signal)
        object.__setattr__(self, "risk_verdict", frozen_verdict)
        object.__setattr__(self, "order", frozen_order)
        object.__setattr__(self, "fill", frozen_fill)
        object.__setattr__(self, "fills", frozen_fills)

        expected_hash = canonical_hash(
            "decision_journal_record",
            self._hash_payload(),
        )
        provided_hash = _require_sha256(self.record_hash, name="record_hash")
        if provided_hash != expected_hash:
            raise JournalCorruptionError(
                "record_hash does not match canonical decision journal payload"
            )

    def _hash_payload(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts_us": self.asof_ts_us,
            "budget": self.budget,
            "cache_hit": self.cache_hit,
            "cache_key": self.cache_key,
            "entry_seq": self.entry_seq,
            "fill": None if self.fill is None else _thaw_mapping(self.fill),
            "fills": [_thaw_mapping(item) for item in self.fills],
            "fold_id": self.fold_id,
            "input_hash": self.input_hash,
            "llm_cost_detail": self.llm_cost_detail,
            "llm_cost_micros": self.llm_cost_micros,
            "llm_outcome": self.llm_outcome,
            "mlflow_run_id": self.mlflow_run_id,
            "model": self.model,
            "model_version": self.model_version,
            "order": None if self.order is None else _thaw_mapping(self.order),
            "prev_record_hash": self.prev_record_hash,
            "prompt_hash": self.prompt_hash,
            "raw_output": self.raw_output,
            "risk_verdict": (
                None if self.risk_verdict is None else _thaw_mapping(self.risk_verdict)
            ),
            "schema_version": self.schema_version,
            "signal": None if self.signal is None else _thaw_mapping(self.signal),
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
        }

    def to_canonical(self) -> dict[str, CanonicalValue]:
        payload = self._hash_payload()
        payload["record_hash"] = self.record_hash
        return payload

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_canonical())

    @classmethod
    def create(
        cls,
        *,
        entry_seq: int,
        fold_id: int,
        asof_ts_us: int,
        symbol: str,
        strategy_id: str,
        model: str,
        model_version: str,
        prompt_hash: str,
        input_hash: str,
        cache_key: str,
        cache_hit: bool,
        budget: BudgetKind,
        llm_outcome: JournalOutcome,
        llm_cost_micros: int,
        llm_cost_detail: str = "",
        raw_output: str | None = None,
        signal: Mapping[str, CanonicalValue] | None = None,
        risk_verdict: Mapping[str, CanonicalValue] | None = None,
        order: Mapping[str, CanonicalValue] | None = None,
        fill: Mapping[str, CanonicalValue] | None = None,
        fills: Sequence[Mapping[str, CanonicalValue]] = (),
        mlflow_run_id: str | None = None,
        prev_record_hash: str = "",
    ) -> DecisionJournalRecord:
        """Construct a hash-verified :class:`DecisionJournalRecord`."""
        frozen_signal = (
            None if signal is None else _freeze_canonical_mapping(signal, name="signal")
        )
        frozen_verdict = (
            None
            if risk_verdict is None
            else _freeze_canonical_mapping(risk_verdict, name="risk_verdict")
        )
        frozen_order = (
            None if order is None else _freeze_canonical_mapping(order, name="order")
        )
        frozen_fill = (
            None if fill is None else _freeze_canonical_mapping(fill, name="fill")
        )
        frozen_fills = tuple(
            _freeze_canonical_mapping(item, name="fills entry") for item in fills
        )
        payload: dict[str, CanonicalValue] = {
            "asof_ts_us": asof_ts_us,
            "budget": budget,
            "cache_hit": cache_hit,
            "cache_key": cache_key,
            "entry_seq": entry_seq,
            "fill": None if frozen_fill is None else _thaw_mapping(frozen_fill),
            "fills": [_thaw_mapping(item) for item in frozen_fills],
            "fold_id": fold_id,
            "input_hash": input_hash,
            "llm_cost_detail": llm_cost_detail,
            "llm_cost_micros": llm_cost_micros,
            "llm_outcome": llm_outcome,
            "mlflow_run_id": mlflow_run_id,
            "model": model,
            "model_version": model_version,
            "order": None if frozen_order is None else _thaw_mapping(frozen_order),
            "prev_record_hash": prev_record_hash,
            "prompt_hash": prompt_hash,
            "raw_output": raw_output,
            "risk_verdict": (
                None if frozen_verdict is None else _thaw_mapping(frozen_verdict)
            ),
            "schema_version": DECISION_JOURNAL_SCHEMA_VERSION,
            "signal": None if frozen_signal is None else _thaw_mapping(frozen_signal),
            "strategy_id": strategy_id,
            "symbol": symbol,
        }
        record_hash = canonical_hash("decision_journal_record", payload)
        return cls(
            schema_version=DECISION_JOURNAL_SCHEMA_VERSION,
            entry_seq=entry_seq,
            fold_id=fold_id,
            asof_ts_us=asof_ts_us,
            symbol=symbol,
            strategy_id=strategy_id,
            model=model,
            model_version=model_version,
            prompt_hash=prompt_hash,
            input_hash=input_hash,
            cache_key=cache_key,
            cache_hit=cache_hit,
            budget=budget,
            llm_outcome=llm_outcome,
            llm_cost_micros=llm_cost_micros,
            llm_cost_detail=llm_cost_detail,
            raw_output=raw_output,
            signal=frozen_signal,
            risk_verdict=frozen_verdict,
            order=frozen_order,
            fill=frozen_fill,
            fills=frozen_fills,
            mlflow_run_id=mlflow_run_id,
            prev_record_hash=prev_record_hash,
            record_hash=record_hash,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> DecisionJournalRecord:
        """Strictly parse and verify one journal record from a decoded JSON dict."""
        if not isinstance(data, Mapping):
            raise JournalCorruptionError("decision journal record must be a JSON dict")
        keys = set(data.keys())
        if keys != _RECORD_FIELDS:
            raise JournalCorruptionError(
                "decision journal record keys do not match schema"
            )
        try:
            return cls(
                schema_version=data["schema_version"],  # type: ignore[arg-type]
                entry_seq=data["entry_seq"],  # type: ignore[arg-type]
                fold_id=data["fold_id"],  # type: ignore[arg-type]
                asof_ts_us=data["asof_ts_us"],  # type: ignore[arg-type]
                symbol=data["symbol"],  # type: ignore[arg-type]
                strategy_id=data["strategy_id"],  # type: ignore[arg-type]
                model=data["model"],  # type: ignore[arg-type]
                model_version=data["model_version"],  # type: ignore[arg-type]
                prompt_hash=data["prompt_hash"],  # type: ignore[arg-type]
                input_hash=data["input_hash"],  # type: ignore[arg-type]
                cache_key=data["cache_key"],  # type: ignore[arg-type]
                cache_hit=data["cache_hit"],  # type: ignore[arg-type]
                budget=data["budget"],  # type: ignore[arg-type]
                llm_outcome=data["llm_outcome"],  # type: ignore[arg-type]
                llm_cost_micros=data["llm_cost_micros"],  # type: ignore[arg-type]
                llm_cost_detail=data["llm_cost_detail"],  # type: ignore[arg-type]
                raw_output=data["raw_output"],  # type: ignore[arg-type]
                signal=data["signal"],  # type: ignore[arg-type]
                risk_verdict=data["risk_verdict"],  # type: ignore[arg-type]
                order=data["order"],  # type: ignore[arg-type]
                fill=data["fill"],  # type: ignore[arg-type]
                fills=data["fills"],  # type: ignore[arg-type]
                mlflow_run_id=data["mlflow_run_id"],  # type: ignore[arg-type]
                prev_record_hash=data["prev_record_hash"],  # type: ignore[arg-type]
                record_hash=data["record_hash"],  # type: ignore[arg-type]
            )
        except JournalCorruptionError:
            raise
        except (TypeError, ValueError) as error:
            raise JournalCorruptionError(
                f"invalid decision journal record: {error}"
            ) from error


def iter_decision_journal(
    path: str | os.PathLike[str],
) -> Iterator[DecisionJournalRecord]:
    """Stream and verify canonical JSONL records from an append-only journal.

    Streams line-by-line with **no 10k-entry cap**, rejecting symlinks,
    non-canonical JSON, floats, NaN/Infinity, duplicate keys, non-monotonic
    sequence numbers, and broken hash chains fail-closed.
    """
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError("path must be a path-like object")
    journal_path = Path(path)
    fd = _open_journal_readonly(journal_path)
    expected_seq = 0
    expected_prev = ""
    with os.fdopen(fd, "rb", buffering=65_536) as stream:
        for line_number, raw_line in enumerate(stream, start=1):
            if not raw_line.endswith(b"\n"):
                raise JournalCorruptionError(
                    f"decision journal line {line_number} has truncated tail"
                )
            body = raw_line[:-1]
            if not body or b"\r" in body:
                raise JournalCorruptionError(
                    f"decision journal line {line_number} is empty or contains CR"
                )
            try:
                text = body.decode("utf-8")
                parsed = json.loads(
                    text,
                    parse_constant=_reject_json_constant,
                    object_pairs_hook=_reject_duplicate_json_keys,
                )
            except JournalCorruptionError:
                raise
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise JournalCorruptionError(
                    f"decision journal line {line_number} invalid JSON: {error}"
                ) from error
            if not isinstance(parsed, dict):
                raise JournalCorruptionError(
                    f"decision journal line {line_number} root must be a JSON object"
                )
            try:
                canonical = canonical_json_bytes(parsed)
            except (TypeError, ValueError) as error:
                raise JournalCorruptionError(
                    f"decision journal line {line_number} non-canonical value: {error}"
                ) from error
            if canonical != body:
                raise JournalCorruptionError(
                    f"decision journal line {line_number} is not canonical JSON"
                )
            record = DecisionJournalRecord.from_dict(parsed)
            if record.entry_seq != expected_seq:
                raise JournalCorruptionError(
                    f"decision journal line {line_number} entry_seq={record.entry_seq} "
                    f"!= expected {expected_seq}"
                )
            if record.prev_record_hash != expected_prev:
                raise JournalCorruptionError(
                    f"decision journal line {line_number} hash chain broken"
                )
            expected_seq += 1
            expected_prev = record.record_hash
            yield record


def read_decision_journal(
    path: str | os.PathLike[str],
) -> tuple[DecisionJournalRecord, ...]:
    """Read and verify all records from an append-only decision journal."""
    return tuple(iter_decision_journal(path))


class DecisionJournalWriter:
    """Append-only canonical JSONL decision journal writer with no 10k-entry cap.

    Opens the target file with ``O_APPEND | O_NOFOLLOW``, rejects symlinks and
    non-regular files fail-closed, and maintains an exact SHA-256 hash chain
    across arbitrarily many records.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        sync_on_append: bool = False,
        must_be_empty: bool = False,
    ) -> None:
        if not isinstance(path, (str, os.PathLike)):
            raise TypeError("path must be a path-like object")
        _require_bool(sync_on_append, name="sync_on_append")
        _require_bool(must_be_empty, name="must_be_empty")
        journal_path = Path(path)
        _ensure_safe_parent(journal_path)

        next_seq = 0
        prev_hash = ""
        if journal_path.exists() or journal_path.is_symlink():
            try:
                meta = os.lstat(journal_path)
            except OSError as error:
                raise JournalSecurityError(
                    f"decision journal path cannot be inspected: {journal_path}"
                ) from error
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
                raise JournalSecurityError(
                    f"decision journal must be a regular file: {journal_path}"
                )
            if meta.st_size > 0:
                if must_be_empty:
                    raise FileExistsError(
                        f"decision journal already exists and is non-empty: "
                        f"{journal_path}"
                    )
                for existing in iter_decision_journal(journal_path):
                    next_seq = existing.entry_seq + 1
                    prev_hash = existing.record_hash

        flags = (
            os.O_WRONLY
            | os.O_APPEND
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(journal_path, flags, 0o600)
        except OSError as error:
            raise JournalSecurityError(
                f"decision journal cannot be opened safely: {journal_path}"
            ) from error
        fd_meta = os.fstat(fd)
        if not stat.S_ISREG(fd_meta.st_mode):
            os.close(fd)
            raise JournalSecurityError(
                f"decision journal is not a regular file: {journal_path}"
            )

        self._path = journal_path
        self._fd: int | None = fd
        self._sync_on_append = sync_on_append
        self._next_seq = next_seq
        self._prev_hash = prev_hash
        self._buffer = bytearray()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def entry_count(self) -> int:
        return self._next_seq

    @property
    def last_record_hash(self) -> str:
        return self._prev_hash

    def append(
        self,
        *,
        fold_id: int,
        asof_ts_us: int,
        symbol: str,
        strategy_id: str,
        model: str,
        model_version: str,
        prompt_hash: str,
        input_hash: str,
        cache_key: str,
        cache_hit: bool,
        budget: BudgetKind,
        llm_outcome: JournalOutcome,
        llm_cost_micros: int,
        llm_cost_detail: str = "",
        raw_output: str | None = None,
        signal: Mapping[str, CanonicalValue] | None = None,
        risk_verdict: Mapping[str, CanonicalValue] | None = None,
        order: Mapping[str, CanonicalValue] | None = None,
        fill: Mapping[str, CanonicalValue] | None = None,
        fills: Sequence[Mapping[str, CanonicalValue]] = (),
        mlflow_run_id: str | None = None,
    ) -> DecisionJournalRecord:
        if self._fd is None:
            raise RuntimeError("DecisionJournalWriter is closed")
        record = DecisionJournalRecord.create(
            entry_seq=self._next_seq,
            fold_id=fold_id,
            asof_ts_us=asof_ts_us,
            symbol=symbol,
            strategy_id=strategy_id,
            model=model,
            model_version=model_version,
            prompt_hash=prompt_hash,
            input_hash=input_hash,
            cache_key=cache_key,
            cache_hit=cache_hit,
            budget=budget,
            llm_outcome=llm_outcome,
            llm_cost_micros=llm_cost_micros,
            llm_cost_detail=llm_cost_detail,
            raw_output=raw_output,
            signal=signal,
            risk_verdict=risk_verdict,
            order=order,
            fill=fill,
            fills=fills,
            mlflow_run_id=mlflow_run_id,
            prev_record_hash=self._prev_hash,
        )
        line = record.canonical_bytes() + b"\n"
        self._buffer.extend(line)
        if self._sync_on_append or len(self._buffer) >= 65_536:
            self._drain_buffer(fsync=self._sync_on_append)
        self._next_seq += 1
        self._prev_hash = record.record_hash
        return record

    def _drain_buffer(self, *, fsync: bool) -> None:
        if self._fd is None:
            return
        if self._buffer:
            _write_all(self._fd, bytes(self._buffer))
            self._buffer.clear()
        if fsync:
            os.fsync(self._fd)

    def flush(self) -> None:
        if self._fd is None:
            return
        self._drain_buffer(fsync=True)

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            self._drain_buffer(fsync=True)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> DecisionJournalWriter:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class JournalReplayResult:
    """Deterministic replay outcome verifying exact ledger hash identity (T7)."""

    entries_replayed: int
    fold_events_hashes: Mapping[int, str]
    fold_state_hashes: Mapping[int, str]
    events_hash: str
    state_hash: str
    combined_summary: EndOfRunSummary
    fills_replayed: int
    closed_trades_replayed: int
    live_llm_cost_micros: int
    verified: bool


@dataclass(frozen=True, slots=True)
class _ReplayAction:
    entry_seq: int
    symbol: str
    model: str
    budget: BudgetKind
    llm_cost_micros: int
    llm_cost_detail: str
    order: Order | None
    recorded_fills: tuple[Mapping[str, CanonicalValue], ...]


def _verify_bar_fills_match_journal(
    *,
    fold_id: int,
    asof_ts: int,
    actual_fills_by_symbol: Mapping[str, tuple[Fill, ...]],
    actions: Sequence[_ReplayAction],
) -> None:
    recorded_by_sym: dict[str, list[Mapping[str, CanonicalValue]]] = {}
    for action in actions:
        if action.recorded_fills:
            recorded_by_sym.setdefault(action.symbol, []).extend(action.recorded_fills)
    for sym, recorded in recorded_by_sym.items():
        actual = [item.to_canonical() for item in actual_fills_by_symbol.get(sym, ())]
        if actual != recorded:
            raise JournalReplayMismatchError(
                f"replayed fills mismatch for fold={fold_id} asof_ts={asof_ts} "
                f"symbol={sym!r}"
            )


def _aggregate_walk_forward(
    *,
    strategy_id: str,
    role: EvaluationRole,
    config: WalkForwardConfig,
    initial_cash_micros: int,
    fold_results: Sequence[FoldResult],
) -> WalkForwardResult:
    combined_timestamps: list[int] = []
    combined_equity: list[int] = [initial_cash_micros]
    combined_returns: list[Decimal] = []
    combined_fills: list[Fill] = []
    combined_trades: list[ClosedTrade] = []
    combined_unmodelled: list[UnmodelledCorporateAction] = []

    total_event_seq = 0
    total_realized = 0
    total_unrealized = 0
    total_gross_realized = 0
    total_gross_unrealized = 0
    total_fees = 0
    total_slippage = 0
    total_llm_cost = 0
    total_closed_trades = 0
    total_dividends = 0

    for item in fold_results:
        bt = item.backtest
        summ = bt.summary
        combined_timestamps.extend(bt.bar_timestamps)
        combined_equity.extend(bt.equity_curve[1:])
        combined_returns.extend(bt.returns)
        combined_fills.extend(bt.fills)
        combined_trades.extend(bt.closed_trades)
        combined_unmodelled.extend(summ.unmodelled_corporate_actions)
        total_event_seq += summ.event_seq
        total_realized += summ.realized_pnl_micros
        total_unrealized += summ.unrealized_pnl_micros
        total_gross_realized += summ.gross_realized_pnl_micros
        total_gross_unrealized += summ.gross_unrealized_pnl_micros
        total_fees += summ.fees_total_micros
        total_slippage += summ.slippage_total_micros
        total_llm_cost += summ.llm_cost_total_micros
        total_closed_trades += summ.closed_trades
        total_dividends += summ.dividends_total_micros

    final_summary = fold_results[-1].backtest.summary
    combined_events_hash = canonical_hash(
        "walk_forward_events",
        [item.backtest.events_hash for item in fold_results],
    )
    combined_state_hash = canonical_hash(
        "walk_forward_state",
        {
            "config": config.to_canonical(),
            "folds": [item.to_canonical() for item in fold_results],
            "role": role,
            "strategy_id": strategy_id,
        },
    )
    combined_marks: Mapping[str, int] = MappingProxyType(
        {
            sym: final_summary.last_mark_micros[sym]
            for sym in sorted(final_summary.last_mark_micros)
        }
    )
    combined_summary = EndOfRunSummary(
        asof_ts=final_summary.asof_ts,
        event_seq=total_event_seq,
        initial_cash_micros=initial_cash_micros,
        cash_micros=final_summary.cash_micros,
        positions_value_micros=final_summary.positions_value_micros,
        equity_micros=final_summary.equity_micros,
        realized_pnl_micros=total_realized,
        unrealized_pnl_micros=total_unrealized,
        gross_realized_pnl_micros=total_gross_realized,
        gross_unrealized_pnl_micros=total_gross_unrealized,
        fees_total_micros=total_fees,
        slippage_total_micros=total_slippage,
        llm_cost_total_micros=total_llm_cost,
        closed_trades=total_closed_trades,
        open_positions=final_summary.open_positions,
        last_mark_micros=combined_marks,
        state_hash=combined_state_hash,
        dividends_total_micros=total_dividends,
        unmodelled_corporate_actions=tuple(combined_unmodelled),
    )
    combined_metrics = _compute_metrics(
        initial_cash_micros=initial_cash_micros,
        summary=combined_summary,
        equity_curve=combined_equity,
        returns=combined_returns,
        fills=combined_fills,
        closed_trades=combined_trades,
    )
    return WalkForwardResult(
        strategy_id=strategy_id,
        role=role,
        config=config,
        folds=tuple(fold_results),
        combined_summary=combined_summary,
        combined_bar_timestamps=tuple(combined_timestamps),
        combined_equity_curve=tuple(combined_equity),
        combined_returns=tuple(combined_returns),
        combined_metrics=combined_metrics,
        events_hash=combined_events_hash,
        state_hash=combined_state_hash,
    )


def _replay_fold_window(
    *,
    fold_id: int,
    strategy_id: str,
    role: EvaluationRole,
    by_ts: Mapping[int, list[MarketBar]],
    ordered_ts: Sequence[int],
    initial_cash_micros: int,
    cost_model: CostModel | None,
    execution_config: ExecutionConfig | None,
    corporate_actions: Sequence[CorporateAction],
    actions_by_key: dict[tuple[int, int], list[_ReplayAction]],
    verify_recorded_fills: bool,
) -> BacktestResult:
    first_open_us = min(bar.bar_ts_open for bar in by_ts[ordered_ts[0]])
    last_avail_us = ordered_ts[-1]
    window_actions = tuple(
        action
        for action in corporate_actions
        if first_open_us <= _action_ts(action) <= last_avail_us
    )
    ledger = PortfolioLedger(
        initial_cash_micros=initial_cash_micros,
        cost_model=cost_model,
        execution_config=execution_config,
        corporate_actions=window_actions,
    )
    equity_curve: list[int] = [initial_cash_micros]
    bar_returns: list[Decimal] = []

    for asof_ts in ordered_ts:
        prev_equity = equity_curve[-1]
        batch = sorted(by_ts[asof_ts], key=lambda b: b.instrument_id)
        bar_results = ledger.process_bars(batch, asof_ts=asof_ts)
        actions = actions_by_key.pop((fold_id, asof_ts), [])
        if verify_recorded_fills and actions:
            actual_fills = {
                res.bar.instrument_id: res.fills for res in bar_results if res.fills
            }
            _verify_bar_fills_match_journal(
                fold_id=fold_id,
                asof_ts=asof_ts,
                actual_fills_by_symbol=actual_fills,
                actions=actions,
            )
        for action in actions:
            if action.budget == "live" and action.llm_cost_micros > 0:
                ledger.record_llm_cost(
                    action.llm_cost_micros,
                    asof_ts,
                    model=action.model,
                    detail=action.llm_cost_detail,
                )
            if action.order is not None:
                ledger.submit_order(action.order)

        curr_equity = ledger.equity_micros
        equity_curve.append(curr_equity)
        if prev_equity > 0:
            bar_returns.append(
                Decimal(curr_equity - prev_equity) / Decimal(prev_equity)
            )
        else:
            bar_returns.append(Decimal(0))

    summary = ledger.finalize_run()
    eval_metrics = _compute_metrics(
        initial_cash_micros=initial_cash_micros,
        summary=summary,
        equity_curve=equity_curve,
        returns=bar_returns,
        fills=ledger.fills,
        closed_trades=ledger.closed_trades,
    )
    return BacktestResult(
        strategy_id=strategy_id,
        role=role,
        start_ts=ordered_ts[0],
        end_ts=ordered_ts[-1],
        bar_timestamps=tuple(ordered_ts),
        equity_curve=tuple(equity_curve),
        returns=tuple(bar_returns),
        summary=summary,
        events_hash=ledger.events_hash(),
        state_hash=ledger.state_hash(),
        fills=ledger.fills,
        closed_trades=ledger.closed_trades,
        metrics=eval_metrics,
    )


def replay_decision_journal(
    journal_path: str | os.PathLike[str],
    bars: Sequence[MarketBar],
    *,
    initial_cash_micros: int,
    cost_model: CostModel | None = None,
    execution_config: ExecutionConfig | None = None,
    corporate_actions: Sequence[CorporateAction] = (),
    walk_forward_config: WalkForwardConfig | None = None,
    strategy_id: str | None = None,
    role: EvaluationRole = "candidate",
    expected_events_hash: str | None = None,
    expected_state_hash: str | None = None,
    verify_recorded_fills: bool = True,
) -> JournalReplayResult:
    """Replay an append-only decision journal into fresh ``PortfolioLedger``(s) (T7).

    Verifies every journal line's canonical JSON and SHA-256 chain, replays all
    live LLM costs and orders in exact ``entry_seq`` order, and confirms 100%
    identical ``events_hash`` and ``state_hash`` when expected hashes are given.
    """
    initial_cash = _require_int(
        initial_cash_micros, name="initial_cash_micros", minimum=1
    )
    _require_bool(verify_recorded_fills, name="verify_recorded_fills")
    if role not in ("baseline", "candidate"):
        raise ValueError("role must be 'baseline' or 'candidate'")
    if walk_forward_config is not None and not isinstance(
        walk_forward_config, WalkForwardConfig
    ):
        raise TypeError("walk_forward_config must be a WalkForwardConfig or None")
    if strategy_id is not None:
        _require_nonempty_str(strategy_id, name="strategy_id")
    if expected_events_hash is not None:
        _require_sha256(expected_events_hash, name="expected_events_hash")
    if expected_state_hash is not None:
        _require_sha256(expected_state_hash, name="expected_state_hash")

    raw_bars = validate_raw_bars(bars)
    if not raw_bars:
        raise ValueError("bars must be non-empty")

    actions_by_key: dict[tuple[int, int], list[_ReplayAction]] = {}
    entries_replayed = 0
    inferred_strategy_id: str | None = strategy_id
    for record in iter_decision_journal(journal_path):
        entries_replayed += 1
        if inferred_strategy_id is None:
            inferred_strategy_id = record.strategy_id
        elif record.strategy_id != inferred_strategy_id:
            raise JournalCorruptionError(
                f"inconsistent strategy_id in journal: {record.strategy_id!r} != "
                f"{inferred_strategy_id!r}"
            )
        reconstructed_order = (
            None if record.order is None else _order_from_canonical(record.order)
        )
        actions_by_key.setdefault((record.fold_id, record.asof_ts_us), []).append(
            _ReplayAction(
                entry_seq=record.entry_seq,
                symbol=record.symbol,
                model=record.model,
                budget=record.budget,
                llm_cost_micros=record.llm_cost_micros,
                llm_cost_detail=record.llm_cost_detail,
                order=reconstructed_order,
                recorded_fills=record.fills,
            )
        )

    resolved_strategy_id = (
        "replayed-candidate" if inferred_strategy_id is None else inferred_strategy_id
    )

    by_ts_all: dict[int, list[MarketBar]] = {}
    for bar in raw_bars:
        by_ts_all.setdefault(bar.available_ts, []).append(bar)
    distinct_timestamps = sorted(by_ts_all)

    fold_events: dict[int, str] = {}
    fold_states: dict[int, str] = {}

    if walk_forward_config is not None:
        folds = generate_folds(distinct_timestamps, walk_forward_config)
        chained_cash = initial_cash
        fold_results: list[FoldResult] = []
        for fold in folds:
            if chained_cash < 1:
                raise ValueError(
                    f"fold {fold.fold_index}: prior fold exhausted equity "
                    f"({chained_cash})"
                )
            fold_ts = [
                ts
                for ts in distinct_timestamps
                if fold.test_start_ts <= ts <= fold.test_end_ts
            ]
            bt = _replay_fold_window(
                fold_id=fold.fold_index,
                strategy_id=resolved_strategy_id,
                role=role,
                by_ts=by_ts_all,
                ordered_ts=fold_ts,
                initial_cash_micros=chained_cash,
                cost_model=cost_model,
                execution_config=execution_config,
                corporate_actions=corporate_actions,
                actions_by_key=actions_by_key,
                verify_recorded_fills=verify_recorded_fills,
            )
            fold_events[fold.fold_index] = bt.events_hash
            fold_states[fold.fold_index] = bt.state_hash
            fold_results.append(FoldResult(fold=fold, backtest=bt))
            chained_cash = bt.summary.equity_micros

        if actions_by_key:
            orphans = sorted(actions_by_key)
            raise JournalCorruptionError(
                f"journal contains unconsumed records outside replay folds: "
                f"{orphans[:3]}"
            )
        wf = _aggregate_walk_forward(
            strategy_id=resolved_strategy_id,
            role=role,
            config=walk_forward_config,
            initial_cash_micros=initial_cash,
            fold_results=fold_results,
        )
        final_events_hash = wf.events_hash
        final_state_hash = wf.state_hash
        final_summary = wf.combined_summary
        fills_replayed = sum(len(item.backtest.fills) for item in fold_results)
        closed_trades_replayed = final_summary.closed_trades
        live_llm_cost_micros = final_summary.llm_cost_total_micros
    else:
        bt = _replay_fold_window(
            fold_id=0,
            strategy_id=resolved_strategy_id,
            role=role,
            by_ts=by_ts_all,
            ordered_ts=distinct_timestamps,
            initial_cash_micros=initial_cash,
            cost_model=cost_model,
            execution_config=execution_config,
            corporate_actions=corporate_actions,
            actions_by_key=actions_by_key,
            verify_recorded_fills=verify_recorded_fills,
        )
        if actions_by_key:
            orphans = sorted(actions_by_key)
            raise JournalCorruptionError(
                f"journal contains unconsumed records outside replay window: "
                f"{orphans[:3]}"
            )
        fold_events[0] = bt.events_hash
        fold_states[0] = bt.state_hash
        final_events_hash = bt.events_hash
        final_state_hash = bt.state_hash
        final_summary = bt.summary
        fills_replayed = len(bt.fills)
        closed_trades_replayed = bt.summary.closed_trades
        live_llm_cost_micros = bt.summary.llm_cost_total_micros

    if expected_events_hash is not None and final_events_hash != expected_events_hash:
        raise JournalReplayMismatchError(
            f"replayed events_hash ({final_events_hash}) != expected "
            f"({expected_events_hash})"
        )
    if expected_state_hash is not None and final_state_hash != expected_state_hash:
        raise JournalReplayMismatchError(
            f"replayed state_hash ({final_state_hash}) != expected "
            f"({expected_state_hash})"
        )

    return JournalReplayResult(
        entries_replayed=entries_replayed,
        fold_events_hashes=MappingProxyType(fold_events),
        fold_state_hashes=MappingProxyType(fold_states),
        events_hash=final_events_hash,
        state_hash=final_state_hash,
        combined_summary=final_summary,
        fills_replayed=fills_replayed,
        closed_trades_replayed=closed_trades_replayed,
        live_llm_cost_micros=live_llm_cost_micros,
        verified=True,
    )


class InMemoryTrialRegistry:
    """Offline append-only hash-chained ``trial_registry`` adapter (Q2).

    Produces exact ``trial_row_hash`` / ``event_row_hash`` chains verifiable by
    :func:`jev_trading_lab.trial_registry.verify_trial_chain` and
    :func:`jev_trading_lab.trial_registry.verify_event_chain`. Optionally
    persists rows to an append-only JSONL file for offline audit artifacts.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], int] | None = None,
        output_path: str | os.PathLike[str] | None = None,
        must_be_empty: bool = False,
    ) -> None:
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable or None")
        _require_bool(must_be_empty, name="must_be_empty")
        self._clock = clock
        self._counter_us = _DEFAULT_TRIAL_CLOCK_START_US
        self._lock = threading.RLock()
        self._trials: list[dict[str, object]] = []
        self._events: list[dict[str, object]] = []
        self._output_path: Path | None = None
        if output_path is not None:
            if not isinstance(output_path, (str, os.PathLike)):
                raise TypeError("output_path must be path-like or None")
            resolved = Path(output_path)
            if must_be_empty:
                _validate_clean_output_file(resolved, label="trial registry")
            else:
                _ensure_safe_parent(resolved)
            self._output_path = resolved

    @property
    def output_path(self) -> Path | None:
        return self._output_path

    @property
    def trials(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(dict(row) for row in self._trials)

    @property
    def events(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(dict(row) for row in self._events)

    def _next_recorded_at(self) -> int:
        if self._clock is not None:
            return _require_positive_utc_us(self._clock(), name="clock()")
        value = self._counter_us
        self._counter_us += 1
        return value

    def _persist_line(self, record_type: str, row: Mapping[str, object]) -> None:
        if self._output_path is None:
            return
        flags = (
            os.O_WRONLY
            | os.O_APPEND
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(self._output_path, flags, 0o600)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode):
                raise JournalSecurityError("trial registry file is not a regular file")
            payload = canonical_json_bytes({"record_type": record_type, "row": row})
            _write_all(fd, payload + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)

    def append_trial(self, fields: Mapping[str, object]) -> dict[str, object]:
        if not isinstance(fields, Mapping):
            raise TypeError("fields must be a mapping")
        for forbidden in ("trial_id", "recorded_at", "prev_row_hash", "row_hash"):
            if forbidden in fields:
                raise ValueError(f"the writer assigns {forbidden}")
        role = _require_nonempty_str(fields.get("role"), name="role")
        if role not in ("candidate", "baseline"):
            raise ValueError("role must be 'candidate' or 'baseline'")
        kind = _require_nonempty_str(fields.get("kind"), name="kind")
        if kind not in DSR_KINDS:
            raise ValueError(f"kind must be one of: {', '.join(sorted(DSR_KINDS))}")
        seed = _require_int(fields.get("seed"), name="seed")
        win_start = _coerce_iso_date_str(fields.get("window_start"), "window_start")
        win_end = _coerce_iso_date_str(fields.get("window_end"), "window_end")
        if date.fromisoformat(win_end) < date.fromisoformat(win_start):
            raise ValueError("window_end must not precede window_start")

        with self._lock:
            trial_id = len(self._trials) + 1
            prev_hash = "" if not self._trials else str(self._trials[-1]["row_hash"])
            row: dict[str, object] = {
                "trial_id": trial_id,
                "recorded_at": self._next_recorded_at(),
                "experiment_id": _require_nonempty_str(
                    fields.get("experiment_id"), name="experiment_id"
                ),
                "trial_key": _require_nonempty_str(
                    fields.get("trial_key"), name="trial_key"
                ),
                "kind": kind,
                "role": role,
                "strategy_id": _require_nonempty_str(
                    fields.get("strategy_id"), name="strategy_id"
                ),
                "strategy_version": _require_nonempty_str(
                    fields.get("strategy_version"), name="strategy_version"
                ),
                "git_commit": _require_nonempty_str(
                    fields.get("git_commit"), name="git_commit"
                ),
                "data_snapshot_hash": _require_nonempty_str(
                    fields.get("data_snapshot_hash"), name="data_snapshot_hash"
                ),
                "model_name_version": _require_nonempty_str(
                    fields.get("model_name_version"), name="model_name_version"
                ),
                "prompt_hash": _require_nonempty_str(
                    fields.get("prompt_hash"), name="prompt_hash"
                ),
                "cost_model_version": _require_nonempty_str(
                    fields.get("cost_model_version"), name="cost_model_version"
                ),
                "thresholds_version": _require_nonempty_str(
                    fields.get("thresholds_version"), name="thresholds_version"
                ),
                "seed": seed,
                "window_start": win_start,
                "window_end": win_end,
                "params_hash": _require_nonempty_str(
                    fields.get("params_hash"), name="params_hash"
                ),
                "prev_row_hash": prev_hash,
            }
            row["row_hash"] = trial_row_hash(row)
            self._trials.append(row)
            self._persist_line("trial", row)
            return dict(row)

    def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
        if not isinstance(fields, Mapping):
            raise TypeError("fields must be a mapping")
        for forbidden in ("event_id", "recorded_at", "prev_row_hash", "row_hash"):
            if forbidden in fields:
                raise ValueError(f"the writer assigns {forbidden}")
        trial_id = _require_int(fields.get("trial_id"), name="trial_id", minimum=1)
        event = _require_nonempty_str(fields.get("event"), name="event")
        mlflow_run_id = fields.get("mlflow_run_id", None)
        if mlflow_run_id is not None:
            _require_nonempty_str(mlflow_run_id, name="mlflow_run_id")
        detail = fields.get("detail", "")
        _require_str(detail, name="detail")

        with self._lock:
            if trial_id > len(self._trials):
                raise ValueError(f"unknown trial_id: {trial_id}")
            event_id = len(self._events) + 1
            prev_hash = "" if not self._events else str(self._events[-1]["row_hash"])
            row: dict[str, object] = {
                "event_id": event_id,
                "trial_id": trial_id,
                "recorded_at": self._next_recorded_at(),
                "event": event,
                "mlflow_run_id": mlflow_run_id,
                "detail": detail,
                "prev_row_hash": prev_hash,
            }
            row["row_hash"] = event_row_hash(row)
            self._events.append(row)
            self._persist_line("event", row)
            return dict(row)

    def dsr_trial_count(self) -> int:
        with self._lock:
            projected = [
                {
                    "role": str(row["role"]),
                    "kind": str(row["kind"]),
                    "trial_key": str(row["trial_key"]),
                }
                for row in self._trials
            ]
        return dsr_trial_count(projected)

    def verify_chains(self) -> None:
        with self._lock:
            verify_trial_chain(self._trials)
            verify_event_chain(self._events)


class PsqlTrialRegistryAdapter:
    """Thin :class:`TrialRegistrySink` wrapper around :class:`PsqlSession`."""

    def __init__(self, session: PsqlSession) -> None:
        if not isinstance(session, PsqlSession):
            raise TypeError("session must be a PsqlSession")
        self._session = session

    def append_trial(self, fields: Mapping[str, object]) -> dict[str, object]:
        return psql_append_trial(self._session, fields)

    def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
        return psql_append_event(self._session, fields)


def _coerce_iso_date_str(value: object, name: str) -> str:
    if type(value) is date:
        return value.isoformat()
    if type(value) is str:
        return date.fromisoformat(value).isoformat()
    raise ValueError(f"{name} must be a date or ISO-8601 date string")


@dataclass(frozen=True, slots=True)
class EvalRunnerConfig:
    """Immutable configuration for end-to-end deterministic evaluation."""

    strategy_id: str = "llm-swing-offline"
    strategy_version: str = "1"
    experiment_id: str = "jev-trading-lab"
    git_commit: str = "offline"
    data_snapshot_hash: str | None = None
    model_name: str = "offline-mock-llm"
    model_version: str = "v1"
    prompt: str = DEFAULT_EVAL_PROMPT
    schema_version: str = DEFAULT_SCHEMA_VERSION
    thresholds_version: str = "v1"
    is_llm: bool = True
    model_cutoff_date: CutoffDateInput | None = None
    candidate_budget: BudgetKind = "live"
    estimated_cost_micros: int = 0
    seed: int = 7
    initial_cash_micros: int = 100_000 * MICRO
    walk_forward_config: WalkForwardConfig = WalkForwardConfig()
    cost_model: CostModel = CostModel()
    execution_config: ExecutionConfig = ExecutionConfig()
    risk_config: RiskConfig = RiskConfig()
    cutoff_config: CutoffGuardConfig = CutoffGuardConfig()
    stability_config: StabilityConfig | None = None
    buy_and_hold_config: BuyAndHoldConfig = BuyAndHoldConfig()
    momentum_config: SimpleMomentumConfig = SimpleMomentumConfig()
    random_config: SeededRandomConfig = SeededRandomConfig()
    random_seeds: tuple[int, ...] = (0, 1, 2)
    symbols: tuple[str, ...] | None = None
    lookback_bars: int = 5
    trial_key: str | None = None
    mlflow_run_id: str | None = None
    pre_cutoff_stress_passed: bool = True

    def __post_init__(self) -> None:
        _require_nonempty_str(self.strategy_id, name="strategy_id")
        _require_nonempty_str(self.strategy_version, name="strategy_version")
        _require_nonempty_str(self.experiment_id, name="experiment_id")
        _require_nonempty_str(self.git_commit, name="git_commit")
        if self.data_snapshot_hash is not None:
            _require_nonempty_str(self.data_snapshot_hash, name="data_snapshot_hash")
        _require_nonempty_str(self.model_name, name="model_name")
        _require_nonempty_str(self.model_version, name="model_version")
        _require_nonempty_str(self.prompt, name="prompt")
        _require_nonempty_str(self.schema_version, name="schema_version")
        if self.thresholds_version != "v1":
            raise ValueError("thresholds_version must be 'v1'")
        _require_bool(self.is_llm, name="is_llm")
        _require_bool(self.pre_cutoff_stress_passed, name="pre_cutoff_stress_passed")
        validated_cutoff = validate_model_cutoff_date(
            self.model_cutoff_date,
            required=self.is_llm,
        )
        if (
            type(self.candidate_budget) is not str
            or self.candidate_budget not in VALID_BUDGETS
        ):
            raise ValueError("candidate_budget must be 'live' or 'research'")
        _require_int(
            self.estimated_cost_micros,
            name="estimated_cost_micros",
            minimum=0,
            maximum=MAX_INT64,
        )
        _require_int(self.seed, name="seed")
        _require_int(
            self.initial_cash_micros,
            name="initial_cash_micros",
            minimum=1,
            maximum=MAX_INT64,
        )
        if not isinstance(self.walk_forward_config, WalkForwardConfig):
            raise TypeError("walk_forward_config must be a WalkForwardConfig")
        if not isinstance(self.cost_model, CostModel):
            raise TypeError("cost_model must be a CostModel")
        if not isinstance(self.execution_config, ExecutionConfig):
            raise TypeError("execution_config must be an ExecutionConfig")
        if not isinstance(self.risk_config, RiskConfig):
            raise TypeError("risk_config must be a RiskConfig")
        if not isinstance(self.cutoff_config, CutoffGuardConfig):
            raise TypeError("cutoff_config must be a CutoffGuardConfig")
        if self.stability_config is not None and not isinstance(
            self.stability_config, StabilityConfig
        ):
            raise TypeError("stability_config must be a StabilityConfig or None")
        if not isinstance(self.buy_and_hold_config, BuyAndHoldConfig):
            raise TypeError("buy_and_hold_config must be a BuyAndHoldConfig")
        if not isinstance(self.momentum_config, SimpleMomentumConfig):
            raise TypeError("momentum_config must be a SimpleMomentumConfig")
        if not isinstance(self.random_config, SeededRandomConfig):
            raise TypeError("random_config must be a SeededRandomConfig")

        if isinstance(self.random_seeds, (str, bytes)) or not isinstance(
            self.random_seeds, tuple
        ):
            raise TypeError("random_seeds must be a non-empty tuple of built-in ints")
        if len(self.random_seeds) == 0:
            raise ValueError("random_seeds must be non-empty")
        seen_seeds: set[int] = set()
        for raw_seed in self.random_seeds:
            checked_seed = _require_int(raw_seed, name="random_seeds entry")
            if checked_seed in seen_seeds:
                raise ValueError(f"duplicate seed in random_seeds: {checked_seed}")
            seen_seeds.add(checked_seed)

        if self.symbols is not None:
            if isinstance(self.symbols, (str, bytes)) or not isinstance(
                self.symbols, tuple
            ):
                raise TypeError("symbols must be a tuple of ticker strings or None")
            if len(self.symbols) == 0:
                raise ValueError("symbols must be non-empty when specified")
            normalized_syms = tuple(
                sorted(
                    {normalize_symbol(s, name="symbols entry") for s in self.symbols}
                )
            )
            object.__setattr__(self, "symbols", normalized_syms)

        _require_int(self.lookback_bars, name="lookback_bars", minimum=1)
        if self.trial_key is not None:
            _require_nonempty_str(self.trial_key, name="trial_key")
        if self.mlflow_run_id is not None:
            _require_nonempty_str(self.mlflow_run_id, name="mlflow_run_id")

        object.__setattr__(self, "model_cutoff_date", validated_cutoff)

    @property
    def prompt_hash(self) -> str:
        return canonical_hash("llm_prompt", self.prompt)


@dataclass(frozen=True, slots=True)
class BaselineEvalSummary:
    """Walk-forward evaluation summary for one stock baseline."""

    name: str
    trial_key: str
    trial_ids: tuple[int, ...]
    walk_forward: WalkForwardResult | None
    random_suite: RandomBaselineSuiteResult | None
    cutoff_result: CutoffGuardResult
    mlflow_params: Mapping[str, str]
    mlflow_metrics: Mapping[str, float]
    mlflow_run_id: str | None


@dataclass(frozen=True, slots=True)
class CandidateEvalResult:
    """Full evaluation result for the candidate strategy across OOS folds."""

    strategy_id: str
    trial_key: str
    trial_ids: tuple[int, ...]
    walk_forward: WalkForwardResult
    live_llm_cost_micros: int
    research_llm_cost_micros: int
    cutoff_result: CutoffGuardResult
    stability_report: StabilityReport | None
    mlflow_params: Mapping[str, str]
    mlflow_metrics: Mapping[str, float]
    mlflow_run_id: str
    decision_count: int
    excess_return_vs_spy: Decimal | None


@dataclass(frozen=True, slots=True)
class EvalRunResult:
    """Complete deterministic output of :func:`run_evaluation`."""

    config: EvalRunnerConfig
    data_snapshot_hash: str
    candidate: CandidateEvalResult
    buy_and_hold: BaselineEvalSummary
    simple_momentum: BaselineEvalSummary
    seeded_random: BaselineEvalSummary
    journal_path: Path
    journal_entries: int
    journal_last_hash: str
    events_hash: str
    state_hash: str

    def to_summary_dict(self) -> dict[str, object]:
        """Return a deterministic JSON-serializable summary at the output boundary."""
        cand = self.candidate
        bh_metrics = (
            self.buy_and_hold.walk_forward.combined_metrics.to_float_report()
            if self.buy_and_hold.walk_forward is not None
            else {}
        )
        mom_metrics = (
            self.simple_momentum.walk_forward.combined_metrics.to_float_report()
            if self.simple_momentum.walk_forward is not None
            else {}
        )
        rand_metrics = (
            self.seeded_random.random_suite.to_float_summary()
            if self.seeded_random.random_suite is not None
            else {}
        )
        return {
            "baselines": {
                "buy_and_hold": {
                    "cutoff_passed": self.buy_and_hold.cutoff_result.passed,
                    "cutoff_verdict": self.buy_and_hold.cutoff_result.verdict,
                    "metrics": bh_metrics,
                    "mlflow_params": dict(self.buy_and_hold.mlflow_params),
                    "trial_key": self.buy_and_hold.trial_key,
                },
                "seeded_random": {
                    "cutoff_passed": self.seeded_random.cutoff_result.passed,
                    "cutoff_verdict": self.seeded_random.cutoff_result.verdict,
                    "metrics": rand_metrics,
                    "mlflow_params": dict(self.seeded_random.mlflow_params),
                    "seeds": list(self.config.random_seeds),
                    "trial_key": self.seeded_random.trial_key,
                },
                "simple_momentum": {
                    "cutoff_passed": self.simple_momentum.cutoff_result.passed,
                    "cutoff_verdict": self.simple_momentum.cutoff_result.verdict,
                    "metrics": mom_metrics,
                    "mlflow_params": dict(self.simple_momentum.mlflow_params),
                    "trial_key": self.simple_momentum.trial_key,
                },
            },
            "candidate": {
                "cutoff": {
                    "model_cutoff_date": (
                        None
                        if cand.cutoff_result.model_cutoff_date is None
                        else format_cutoff_date_utc(
                            cand.cutoff_result.model_cutoff_date
                        )
                    ),
                    "passed": cand.cutoff_result.passed,
                    "post_cutoff_months": cand.cutoff_result.post_cutoff_months,
                    "post_cutoff_trades": cand.cutoff_result.post_cutoff_trades,
                    "reason": cand.cutoff_result.reason,
                    "regime": cand.cutoff_result.regime,
                    "verdict": cand.cutoff_result.verdict,
                },
                "decision_count": cand.decision_count,
                "equity_micros": cand.walk_forward.combined_summary.equity_micros,
                "excess_return_vs_spy": (
                    None
                    if cand.excess_return_vs_spy is None
                    else float(cand.excess_return_vs_spy)
                ),
                "live_llm_cost_micros": cand.live_llm_cost_micros,
                "metrics": cand.walk_forward.combined_metrics.to_float_report(),
                "mlflow_metrics": dict(cand.mlflow_metrics),
                "mlflow_params": dict(cand.mlflow_params),
                "mlflow_run_id": cand.mlflow_run_id,
                "research_llm_cost_micros": cand.research_llm_cost_micros,
                "stability": (
                    None
                    if cand.stability_report is None
                    else {
                        "agreement": float(cand.stability_report.agreement),
                        "decisions_evaluated": (
                            cand.stability_report.decisions_evaluated
                        ),
                        "passed": cand.stability_report.passed,
                        "reason": cand.stability_report.reason,
                        "reruns": cand.stability_report.reruns,
                        "total_cost_micros": cand.stability_report.total_cost_micros,
                    }
                ),
                "strategy_id": cand.strategy_id,
                "trial_key": cand.trial_key,
            },
            "data_snapshot_hash": self.data_snapshot_hash,
            "events_hash": self.events_hash,
            "folds": len(cand.walk_forward.folds),
            "journal_entries": self.journal_entries,
            "journal_last_hash": self.journal_last_hash,
            "journal_path": str(self.journal_path),
            "state_hash": self.state_hash,
        }


def _compute_data_snapshot_hash(
    bars: Sequence[MarketBar],
    records: Sequence[PITRecord],
    universe: Sequence[UniverseMember] | None,
    corporate_actions: Sequence[CorporateAction],
) -> str:
    ordered_bars = sorted(
        bars,
        key=lambda b: (b.instrument_id, b.bar_ts_open, b.bar_ts_close, b.available_ts),
    )
    bar_rows: list[CanonicalValue] = [
        {
            "available_ts": b.available_ts,
            "bar_ts_close": b.bar_ts_close,
            "bar_ts_open": b.bar_ts_open,
            "close_micros": b.close_micros,
            "high_micros": b.high_micros,
            "instrument_id": b.instrument_id,
            "low_micros": b.low_micros,
            "open_micros": b.open_micros,
            "volume_units": b.volume_units,
        }
        for b in ordered_bars
    ]
    rec_rows: list[CanonicalValue] = [
        rec.to_canonical()
        for rec in sorted(
            records,
            key=lambda r: (
                r.instrument_id,
                r.effective_available_ts,
                r.event_ts,
                r.record_type,
            ),
        )
    ]
    uni_rows: list[CanonicalValue] = (
        []
        if universe is None
        else [
            member.to_canonical()
            for member in sorted(universe, key=lambda m: m.instrument_id)
        ]
    )
    action_rows: list[CanonicalValue] = [
        action.to_canonical()
        for action in sorted(
            corporate_actions,
            key=lambda a: (_action_ts(a), a.instrument_id),
        )
    ]
    return canonical_hash(
        "eval_data_snapshot",
        {
            "bars": bar_rows,
            "corporate_actions": action_rows,
            "records": rec_rows,
            "universe": uni_rows,
        },
    )


def _default_build_llm_request(
    snapshot: MarketSnapshot,
    portfolio: LedgerSnapshot,
    symbol: str,
    fold_id: int,
    *,
    config: EvalRunnerConfig,
) -> LLMRequest:
    latest = snapshot.get_latest_bar(symbol)
    assert latest is not None
    recent_bars = snapshot.get_bars(symbol, lookback=config.lookback_bars)
    held_qty = 0
    for pos in portfolio.positions:
        if pos.instrument_id == symbol:
            held_qty = pos.qty_units
            break
    input_payload: dict[str, CanonicalValue] = {
        "asof_ts_us": snapshot.asof_ts,
        "cash_micros": portfolio.cash_micros,
        "equity_micros": portfolio.equity_micros,
        "fold_id": fold_id,
        "latest_bar": {
            "available_ts": latest.available_ts,
            "bar_ts_close": latest.bar_ts_close,
            "bar_ts_open": latest.bar_ts_open,
            "close_micros": latest.close_micros,
            "high_micros": latest.high_micros,
            "low_micros": latest.low_micros,
            "open_micros": latest.open_micros,
            "volume_units": latest.volume_units,
        },
        "position_qty_units": held_qty,
        "recent_closes_micros": [bar.close_micros for bar in recent_bars],
        "records_count": len(snapshot.get_records(symbol)),
        "strategy_id": config.strategy_id,
        "symbol": symbol,
    }
    return LLMRequest(
        model=config.model_name,
        model_version=config.model_version,
        prompt=config.prompt,
        input_payload=input_payload,
        asof_ts_us=snapshot.asof_ts,
        schema_version=config.schema_version,
        budget=config.candidate_budget,
        estimated_cost_micros=config.estimated_cost_micros,
    )


def _build_portfolio_risk_state(
    portfolio: LedgerSnapshot,
    *,
    peak_equity_micros: int,
    day_start_equity_micros: int,
    market_snap: MarketSnapshot | None = None,
) -> PortfolioRiskState:
    filled_notional: dict[str, int] = {}
    for pos in portfolio.positions:
        if pos.qty_units == 0:
            continue
        mark_px = portfolio.last_mark_micros.get(pos.instrument_id, 0)
        if mark_px <= 0 and market_snap is not None:
            bar = market_snap.get_latest_bar(pos.instrument_id)
            if bar is not None and bar.close_micros > 0:
                mark_px = bar.close_micros
        if mark_px > 0:
            filled_notional[pos.instrument_id] = round_half_to_even(
                pos.qty_units * mark_px,
                MICRO,
            )

    pending_buy_notional: dict[str, int] = {}
    pending_sell_notional: dict[str, int] = {}
    for open_order in portfolio.open_orders:
        mark_px = portfolio.last_mark_micros.get(open_order.instrument_id, 0)
        if mark_px <= 0 and market_snap is not None:
            bar = market_snap.get_latest_bar(open_order.instrument_id)
            if bar is not None and bar.close_micros > 0:
                mark_px = bar.close_micros
        if mark_px <= 0:
            continue
        order_notional = round_half_to_even(open_order.qty_units * mark_px, MICRO)
        if order_notional <= 0:
            continue
        if open_order.side == "BUY":
            pending_buy_notional[open_order.instrument_id] = (
                pending_buy_notional.get(open_order.instrument_id, 0) + order_notional
            )
        else:
            pending_sell_notional[open_order.instrument_id] = (
                pending_sell_notional.get(open_order.instrument_id, 0) + order_notional
            )

    positions_notional: dict[str, int] = {}
    positions_quantity: dict[str, int] = {}
    for pos in portfolio.positions:
        if pos.qty_units == 0:
            continue
        positions_quantity[pos.instrument_id] = pos.qty_units
    all_symbols = (
        set(filled_notional) | set(pending_buy_notional) | set(pending_sell_notional)
    )
    for sym in sorted(all_symbols):
        base = filled_notional.get(sym, 0)
        buy_add = pending_buy_notional.get(sym, 0)
        sell_sub = pending_sell_notional.get(sym, 0)
        # Conservative worst-case exposure across unfilled open orders:
        # unfilled BUYs always add exposure immediately; unfilled SELLs never
        # reduce existing long exposure prior to fill.
        long_case = base + buy_add
        short_case = base - sell_sub
        effective = short_case if abs(short_case) > abs(long_case) else long_case
        if effective != 0:
            positions_notional[sym] = effective
            # Pending-only exposure is not filled inventory; record 0 so the
            # risk layer does not treat missing quantity as unknown.
            positions_quantity.setdefault(sym, 0)

    return PortfolioRiskState(
        equity_micros=portfolio.equity_micros,
        peak_equity_micros=peak_equity_micros,
        day_start_equity_micros=day_start_equity_micros,
        positions_notional_micros=positions_notional,
        positions_quantity_micros=positions_quantity,
    )


def _order_from_approved_verdict(
    signal: Signal,
    verdict: RiskVerdict,
    quote: QuoteSnapshot | None,
    *,
    asof_ts: int,
) -> Order | None:
    if not verdict.approved or signal.side is SignalSide.HOLD:
        return None
    if verdict.approved_quantity_micros <= 0:
        return None
    qty_units = verdict.approved_quantity_micros
    if signal.side is SignalSide.BUY:
        stop_micros: int | None = None
        if (
            signal.stop_loss_bps is not None
            and quote is not None
            and quote.is_valid_price
        ):
            stop_micros = max(
                1,
                (quote.price_micros * (BPS_SCALE - signal.stop_loss_bps)) // BPS_SCALE,
            )
        return Order(
            client_order_id=verdict.client_order_id,
            signal_id=signal.signal_id,
            instrument_id=signal.symbol,
            side="BUY",
            qty_units=qty_units,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=asof_ts,
            earliest_fill_bar_ts=asof_ts + 1,
            stop_micros=stop_micros,
            horizon_bars=signal.horizon_bars,
        )
    return Order(
        client_order_id=verdict.client_order_id,
        signal_id=signal.signal_id,
        instrument_id=signal.symbol,
        side="SELL",
        qty_units=qty_units,
        order_type="MKT_NEXT_OPEN",
        created_asof_ts=asof_ts,
        earliest_fill_bar_ts=asof_ts + 1,
        exit_reason="signal",
    )


def _register_fold_trials(
    registry: TrialRegistrySink | None,
    *,
    folds: Sequence[WalkForwardFold],
    experiment_id: str,
    trial_key: str,
    kind: Literal["backtest", "llm_eval"],
    role: EvaluationRole,
    strategy_id: str,
    strategy_version: str,
    git_commit: str,
    data_snapshot_hash: str,
    model_name_version: str,
    prompt_hash: str,
    cost_model_version: str,
    thresholds_version: str,
    seed: int,
    params_hash: str,
) -> list[int]:
    if registry is None:
        return []
    trial_ids: list[int] = []
    for fold in folds:
        row = registry.append_trial(
            {
                "experiment_id": experiment_id,
                "trial_key": trial_key,
                "kind": kind,
                "role": role,
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "git_commit": git_commit,
                "data_snapshot_hash": data_snapshot_hash,
                "model_name_version": model_name_version,
                "prompt_hash": prompt_hash,
                "cost_model_version": cost_model_version,
                "thresholds_version": thresholds_version,
                "seed": seed,
                "window_start": utc_us_to_datetime(fold.test_start_ts).date(),
                "window_end": utc_us_to_datetime(fold.test_end_ts).date(),
                "params_hash": params_hash,
            }
        )
        raw_id = row.get("trial_id")
        if type(raw_id) is not int or raw_id <= 0:
            raise RuntimeError("trial_registry did not return a valid trial_id")
        trial_ids.append(raw_id)
    return trial_ids


def _emit_trial_events(
    registry: TrialRegistrySink | None,
    trial_ids: Sequence[int],
    *,
    event: str,
    mlflow_run_id: str | None = None,
    detail: str = "",
) -> None:
    if registry is None:
        return
    for trial_id in trial_ids:
        registry.append_event(
            {
                "trial_id": trial_id,
                "event": event,
                "mlflow_run_id": mlflow_run_id,
                "detail": detail,
            }
        )


def _oos_window_bounds(
    by_ts_all: Mapping[int, list[MarketBar]],
    folds: Sequence[WalkForwardFold],
    closed_trades: Sequence[ClosedTrade],
) -> tuple[int, int]:
    first_test_ts = folds[0].test_start_ts
    last_test_ts = folds[-1].test_end_ts
    first_open_us = min(bar.bar_ts_open for bar in by_ts_all[first_test_ts])
    window_start_us = first_open_us
    window_end_us = last_test_ts
    for trade in closed_trades:
        if trade.entry_ts < window_start_us:
            window_start_us = trade.entry_ts
        if trade.exit_ts > window_end_us:
            window_end_us = trade.exit_ts
    return window_start_us, window_end_us


def _build_validated_mlflow_bundle(
    *,
    strategy_id: str,
    strategy_version: str,
    git_commit: str,
    data_snapshot_hash: str,
    model_name: str,
    model_version: str,
    prompt_hash: str,
    cost_model_version: str,
    thresholds_version: str,
    window_start_us: int,
    window_end_us: int,
    seed: int,
    is_llm: bool,
    model_cutoff_date: datetime | None,
    cutoff_result: CutoffGuardResult,
    stability_report: StabilityReport | None,
    base_metrics: Mapping[str, object],
) -> tuple[dict[str, str], dict[str, float]]:
    base = MlflowParams(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        git_commit=git_commit,
        data_snapshot_hash=data_snapshot_hash,
        model_name=model_name,
        model_version=model_version,
        prompt_hash=prompt_hash,
        cost_model_version=cost_model_version,
        thresholds_version=thresholds_version,
        window_start=utc_us_to_datetime(window_start_us).date(),
        window_end=utc_us_to_datetime(window_end_us).date(),
        seed=seed,
        model_cutoff_date=model_cutoff_date,
        is_llm=is_llm,
    )
    enriched = build_eval_mlflow_params(
        base,
        cutoff_result=cutoff_result,
        stability_report=stability_report,
        is_llm=is_llm,
    )
    validated_params = validate_logged_params(
        enriched.to_mlflow_params(),
        is_llm=is_llm,
    )
    eval_metrics = build_eval_mlflow_metrics(
        cutoff_result=cutoff_result,
        stability_report=stability_report,
    )
    combined_metrics: dict[str, object] = dict(base_metrics)
    combined_metrics.update(eval_metrics)
    validated_metrics = validate_logged_metrics(combined_metrics)
    return validated_params, validated_metrics


def run_evaluation(
    bars: Sequence[MarketBar],
    *,
    config: EvalRunnerConfig,
    journal_path: str | os.PathLike[str],
    llm_client: LLMSignalClient | None = None,
    mandate: SignalMandate | None = None,
    request_builder: CandidateRequestBuilder | None = None,
    corporate_actions: Sequence[CorporateAction] = (),
    records: Sequence[PITRecord] = (),
    universe: Sequence[UniverseMember] | None = None,
    registry: TrialRegistrySink | None = None,
    mlflow_logger: EvalMlflowLogger | None = None,
    billing_ts_us: int | None = None,
) -> EvalRunResult:
    """Execute the full deterministic walk-forward evaluation pipeline (P3-5).

    Runs:
    1. Pre-run ``trial_registry`` registration for candidate folds (shared
       ``trial_key``, ``role="candidate"``, ``kind="llm_eval"`` or ``"backtest"``).
    2. Candidate pipeline across walk-forward OOS folds:
       ``PITGateway -> LLMSignalClient -> DeterministicRiskLayer -> PortfolioLedger``,
       recording every decision to an append-only canonical JSONL journal and
       deducting ``budget="live"`` LLM costs from candidate cash/equity (Q4/C6).
    3. Cutoff guard (R7/G5/C1) and optional G6 stability check (C7, strictly
       ``bypass_cache=True`` and ``budget="research"``, never deducted from PnL).
    4. All 3 stock baselines (Buy & Hold SPY, Simple Momentum 12-1, Seeded
       Random) on the exact same snapshot, folds, cost model, and ledger rules,
       with pre-run ``trial_registry`` rows (``role="baseline"``).
    5. Strict T14 MLflow parameter & metric validation explicitly passing
       ``is_llm``.
    """
    if not isinstance(config, EvalRunnerConfig):
        raise TypeError("config must be an EvalRunnerConfig")
    if llm_client is not None and not isinstance(llm_client, LLMSignalClient):
        raise TypeError("llm_client must be an LLMSignalClient or None")
    if mandate is not None and not isinstance(mandate, SignalMandate):
        raise TypeError("mandate must be a SignalMandate or None")
    if request_builder is not None and not callable(request_builder):
        raise TypeError("request_builder must be callable or None")
    if billing_ts_us is not None:
        _require_positive_utc_us(billing_ts_us, name="billing_ts_us")

    raw_bars = validate_raw_bars(bars)
    if not raw_bars:
        raise ValueError("bars must be non-empty")

    by_ts_all: dict[int, list[MarketBar]] = {}
    for bar in raw_bars:
        by_ts_all.setdefault(bar.available_ts, []).append(bar)
    distinct_timestamps = sorted(by_ts_all)
    folds = generate_folds(distinct_timestamps, config.walk_forward_config)

    snapshot_hash = (
        config.data_snapshot_hash
        if config.data_snapshot_hash is not None
        else _compute_data_snapshot_hash(raw_bars, records, universe, corporate_actions)
    )
    prompt_hash = config.prompt_hash

    if llm_client is None:
        default_billing_us = distinct_timestamps[-1]
        active_client = LLMSignalClient(
            transport=OfflineMockTransport(),
            billing_clock=lambda: default_billing_us,
        )
    else:
        active_client = llm_client

    master_gateway = PITGateway(
        raw_bars,
        clock=fixed_clock(distinct_timestamps[-1]),
        records=records,
        universe=universe,
    )

    candidate_params_hash = canonical_hash(
        "eval_candidate_params",
        {
            "candidate_budget": config.candidate_budget,
            "cost_model_version": config.cost_model.cost_model_version,
            "data_snapshot_hash": snapshot_hash,
            "is_llm": config.is_llm,
            "model_cutoff_date": (
                None
                if config.model_cutoff_date is None
                else format_cutoff_date_utc(config.model_cutoff_date)  # type: ignore[arg-type]
            ),
            "model_name": config.model_name,
            "model_version": config.model_version,
            "prompt_hash": prompt_hash,
            "risk_config_hash": config.risk_config.canonical_hash(),
            "seed": config.seed,
            "strategy_id": config.strategy_id,
            "strategy_version": config.strategy_version,
            "thresholds_version": config.thresholds_version,
            "walk_forward_hash": config.walk_forward_config.canonical_hash(),
        },
    )
    if not isinstance(journal_path, (str, os.PathLike)):
        raise TypeError("journal_path must be a path-like object")
    resolved_journal_target = Path(journal_path)
    _validate_clean_output_file(resolved_journal_target, label="decision journal")
    if (
        isinstance(registry, InMemoryTrialRegistry)
        and registry.output_path is not None
        and len(registry.trials) == 0
        and len(registry.events) == 0
    ):
        _validate_clean_output_file(registry.output_path, label="trial registry")

    candidate_trial_key = (
        config.trial_key
        if config.trial_key is not None
        else f"cand-{config.strategy_id}-{candidate_params_hash[:16]}"
    )
    candidate_kind: Literal["backtest", "llm_eval"] = (
        "llm_eval" if config.is_llm else "backtest"
    )

    # 1. Pre-run trial_registry writes for candidate folds (Q2).
    candidate_trial_ids = _register_fold_trials(
        registry,
        folds=folds,
        experiment_id=config.experiment_id,
        trial_key=candidate_trial_key,
        kind=candidate_kind,
        role="candidate",
        strategy_id=config.strategy_id,
        strategy_version=config.strategy_version,
        git_commit=config.git_commit,
        data_snapshot_hash=snapshot_hash,
        model_name_version=f"{config.model_name}:{config.model_version}",
        prompt_hash=prompt_hash,
        cost_model_version=config.cost_model.cost_model_version,
        thresholds_version=config.thresholds_version,
        seed=config.seed,
        params_hash=candidate_params_hash,
    )

    # Obtain/fix mlflow_run_id BEFORE the decision loop starts so every journal
    # record, trial event, MLflow log call, and CandidateEvalResult agree 100%.
    start_run_fn = (
        getattr(mlflow_logger, "start_run", None) if mlflow_logger is not None else None
    )
    if callable(start_run_fn):
        candidate_run_id = start_run_fn(
            experiment_id=config.experiment_id,
            trial_id=candidate_trial_ids[0] if candidate_trial_ids else None,
            is_llm=config.is_llm,
            run_id=config.mlflow_run_id,
        )
        _require_nonempty_str(candidate_run_id, name="mlflow_run_id")
    else:
        candidate_run_id = (
            config.mlflow_run_id
            if config.mlflow_run_id is not None
            else f"offline-{candidate_params_hash[:32]}"
        )

    # 2. Candidate walk-forward execution + append-only decision journal.
    fold_results: list[FoldResult] = []
    collected_requests: list[LLMRequest] = []
    seen_request_keys: set[str] = set()
    chained_cash = config.initial_cash_micros
    live_llm_cost_micros = 0
    research_llm_cost_micros = 0
    decision_count = 0

    # Single risk layer and continuous peak equity across all folds so a -10%
    # latching HALT triggered in fold N stays latched in fold N+1.
    risk_layer = DeterministicRiskLayer(config=config.risk_config)
    peak_equity_micros = config.initial_cash_micros
    day_start_equity_micros = config.initial_cash_micros
    current_day: date | None = None

    try:
        with DecisionJournalWriter(
            resolved_journal_target, must_be_empty=True
        ) as journal:
            for fold in folds:
                if chained_cash < 1:
                    raise ValueError(
                        f"fold {fold.fold_index}: prior fold exhausted equity "
                        f"({chained_cash})"
                    )
                # Enforce train-only gateway boundary construction per fold (R4).
                _train_gateway = master_gateway.capped_at(
                    fold.train_end_ts,
                    min_available_ts=fold.train_start_ts,
                    clock=fixed_clock(fold.train_end_ts),
                )
                assert _train_gateway.max_asof_ts == fold.train_end_ts

                ordered_ts = [
                    ts
                    for ts in distinct_timestamps
                    if fold.test_start_ts <= ts <= fold.test_end_ts
                ]
                first_open_us = min(bar.bar_ts_open for bar in by_ts_all[ordered_ts[0]])
                last_avail_us = ordered_ts[-1]
                window_actions = tuple(
                    action
                    for action in corporate_actions
                    if first_open_us <= _action_ts(action) <= last_avail_us
                )

                sim_clock = _SimulationClock(ordered_ts[0])
                active_gateway = master_gateway.capped_at(
                    last_avail_us,
                    clock=sim_clock.now,
                )
                ledger = PortfolioLedger(
                    initial_cash_micros=chained_cash,
                    cost_model=config.cost_model,
                    execution_config=config.execution_config,
                    corporate_actions=window_actions,
                )

                equity_curve: list[int] = [chained_cash]
                bar_returns: list[Decimal] = []
                peak_equity_micros = max(peak_equity_micros, chained_cash)

                for bar_index, asof_ts in enumerate(ordered_ts):
                    sim_clock.advance(asof_ts)
                    prev_equity = equity_curve[-1]
                    batch = sorted(by_ts_all[asof_ts], key=lambda b: b.instrument_id)
                    bar_results = ledger.process_bars(batch, asof_ts=asof_ts)

                    fills_by_symbol: dict[str, list[Mapping[str, CanonicalValue]]] = {}
                    for bar_res in bar_results:
                        if bar_res.fills:
                            fills_by_symbol[bar_res.bar.instrument_id] = [
                                item.to_canonical() for item in bar_res.fills
                            ]

                    bar_day = utc_us_to_datetime(asof_ts).date()
                    if current_day is None or bar_day != current_day:
                        current_day = bar_day
                        day_start_equity_micros = prev_equity

                    peak_equity_micros = max(peak_equity_micros, ledger.equity_micros)
                    market_snap = active_gateway.snapshot(asof_ts=asof_ts)

                    if config.symbols is not None:
                        target_symbols = [
                            sym
                            for sym in config.symbols
                            if market_snap.is_in_universe(sym)
                            and market_snap.get_latest_bar(sym) is not None
                        ]
                    else:
                        target_symbols = [
                            sym
                            for sym in market_snap.universe
                            if market_snap.get_latest_bar(sym) is not None
                        ]

                    for sym in target_symbols:
                        portfolio_snap = ledger.snapshot()
                        if request_builder is not None:
                            llm_request = request_builder(
                                market_snap,
                                portfolio_snap,
                                sym,
                                fold.fold_index,
                                bar_index,
                            )
                            if not isinstance(llm_request, LLMRequest):
                                raise TypeError(
                                    "request_builder must return an LLMRequest"
                                )
                            if llm_request.asof_ts_us != asof_ts:
                                raise ValueError(
                                    "request_builder asof_ts_us must equal bar asof_ts"
                                )
                            if llm_request.budget != config.candidate_budget:
                                raise ValueError(
                                    "request_builder budget must match "
                                    "config.candidate_budget"
                                )
                        else:
                            llm_request = _default_build_llm_request(
                                market_snap,
                                portfolio_snap,
                                sym,
                                fold.fold_index,
                                config=config,
                            )

                        if llm_request.cache_key not in seen_request_keys:
                            seen_request_keys.add(llm_request.cache_key)
                            collected_requests.append(llm_request)

                        sym_fills = fills_by_symbol.pop(sym, [])
                        latest_fill = sym_fills[-1] if sym_fills else None

                        call_result: LLMCallResult | None = None
                        try:
                            call_result = active_client.generate_signal(
                                llm_request,
                                bypass_cache=False,
                                mandate=mandate,
                                billing_ts_us=billing_ts_us,
                            )
                        except BudgetExceededError:
                            journal.append(
                                fold_id=fold.fold_index,
                                asof_ts_us=asof_ts,
                                symbol=sym,
                                strategy_id=config.strategy_id,
                                model=llm_request.model,
                                model_version=llm_request.model_version,
                                prompt_hash=llm_request.prompt_hash,
                                input_hash=llm_request.input_hash,
                                cache_key=llm_request.cache_key,
                                cache_hit=False,
                                budget=llm_request.budget,
                                llm_outcome="budget_exceeded",
                                llm_cost_micros=0,
                                llm_cost_detail="",
                                raw_output=None,
                                signal=None,
                                risk_verdict=None,
                                order=None,
                                fill=latest_fill,
                                fills=sym_fills,
                                mlflow_run_id=candidate_run_id,
                            )
                            decision_count += 1
                            raise

                        cost_detail = ""
                        if call_result.cost_micros > 0:
                            if llm_request.budget == "live":
                                cost_detail = (
                                    f"fold={fold.fold_index};"
                                    f"cache_key={llm_request.cache_key}"
                                )
                                ledger.record_llm_cost(
                                    call_result.cost_micros,
                                    asof_ts,
                                    model=llm_request.model,
                                    detail=cost_detail,
                                )
                                live_llm_cost_micros += call_result.cost_micros
                            else:
                                research_llm_cost_micros += call_result.cost_micros

                        journal_llm_outcome: JournalOutcome = call_result.outcome
                        verdict_canonical: Mapping[str, CanonicalValue] | None = None
                        order_canonical: Mapping[str, CanonicalValue] | None = None
                        signal_canonical: Mapping[str, CanonicalValue] | None = None

                        if call_result.ok and call_result.signal is not None:
                            signal = call_result.signal
                            if signal.symbol != sym:
                                # Fail closed when LLM targets a symbol other than
                                # the requested symbol so cross-symbol responses
                                # cannot bypass position/gross exposure caps.
                                journal_llm_outcome = "out_of_mandate"
                            else:
                                signal_canonical = signal.to_canonical()
                                updated_snap = ledger.snapshot()
                                peak_equity_micros = max(
                                    peak_equity_micros, updated_snap.equity_micros
                                )
                                risk_state = _build_portfolio_risk_state(
                                    updated_snap,
                                    peak_equity_micros=peak_equity_micros,
                                    day_start_equity_micros=day_start_equity_micros,
                                    market_snap=market_snap,
                                )
                                sig_bar = market_snap.get_latest_bar(signal.symbol)
                                quote = (
                                    None
                                    if sig_bar is None
                                    else QuoteSnapshot(
                                        symbol=sig_bar.instrument_id,
                                        price_micros=sig_bar.close_micros,
                                        quote_ts_us=sig_bar.available_ts,
                                        source="pit_bar",
                                    )
                                )
                                verdict = risk_layer.evaluate(
                                    signal,
                                    risk_state,
                                    quote,
                                    now_ts_us=asof_ts,
                                )
                                verdict_canonical = verdict.to_canonical()
                                order = _order_from_approved_verdict(
                                    signal,
                                    verdict,
                                    quote,
                                    asof_ts=asof_ts,
                                )
                                if order is not None:
                                    ledger.submit_order(order)
                                    order_canonical = order.to_canonical()

                        journal.append(
                            fold_id=fold.fold_index,
                            asof_ts_us=asof_ts,
                            symbol=sym,
                            strategy_id=config.strategy_id,
                            model=llm_request.model,
                            model_version=llm_request.model_version,
                            prompt_hash=llm_request.prompt_hash,
                            input_hash=llm_request.input_hash,
                            cache_key=llm_request.cache_key,
                            cache_hit=call_result.cache_hit,
                            budget=llm_request.budget,
                            llm_outcome=journal_llm_outcome,
                            llm_cost_micros=call_result.cost_micros,
                            llm_cost_detail=cost_detail,
                            raw_output=call_result.raw_output,
                            signal=signal_canonical,
                            risk_verdict=verdict_canonical,
                            order=order_canonical,
                            fill=latest_fill,
                            fills=sym_fills,
                            mlflow_run_id=candidate_run_id,
                        )
                        decision_count += 1

                    curr_equity = ledger.equity_micros
                    peak_equity_micros = max(peak_equity_micros, curr_equity)
                    equity_curve.append(curr_equity)
                    if prev_equity > 0:
                        bar_returns.append(
                            Decimal(curr_equity - prev_equity) / Decimal(prev_equity)
                        )
                    else:
                        bar_returns.append(Decimal(0))

                summary = ledger.finalize_run()
                eval_metrics: EvaluationMetrics = _compute_metrics(
                    initial_cash_micros=chained_cash,
                    summary=summary,
                    equity_curve=equity_curve,
                    returns=bar_returns,
                    fills=ledger.fills,
                    closed_trades=ledger.closed_trades,
                )
                bt = BacktestResult(
                    strategy_id=config.strategy_id,
                    role="candidate",
                    start_ts=ordered_ts[0],
                    end_ts=ordered_ts[-1],
                    bar_timestamps=tuple(ordered_ts),
                    equity_curve=tuple(equity_curve),
                    returns=tuple(bar_returns),
                    summary=summary,
                    events_hash=ledger.events_hash(),
                    state_hash=ledger.state_hash(),
                    fills=ledger.fills,
                    closed_trades=ledger.closed_trades,
                    metrics=eval_metrics,
                )
                fold_results.append(FoldResult(fold=fold, backtest=bt))
                chained_cash = summary.equity_micros

            journal_entries = journal.entry_count
            journal_last_hash = journal.last_record_hash
            resolved_journal_path = journal.path
    except Exception as error:
        _emit_trial_events(
            registry,
            candidate_trial_ids,
            event="failed",
            mlflow_run_id=None,
            detail=f"candidate evaluation failed: {type(error).__name__}",
        )
        raise

    candidate_wf = _aggregate_walk_forward(
        strategy_id=config.strategy_id,
        role="candidate",
        config=config.walk_forward_config,
        initial_cash_micros=config.initial_cash_micros,
        fold_results=fold_results,
    )

    # 3. Cutoff guard (R7/G5/C1) and optional G6 stability check (C7).
    candidate_trades: list[ClosedTrade] = []
    for fold_res in fold_results:
        candidate_trades.extend(fold_res.backtest.closed_trades)
    cand_win_start, cand_win_end = _oos_window_bounds(
        by_ts_all, folds, candidate_trades
    )
    candidate_cutoff = evaluate_cutoff_guard(
        is_llm=config.is_llm,
        window_start=cand_win_start,
        window_end=cand_win_end,
        trades=candidate_trades,
        model_cutoff_date=config.model_cutoff_date,
        config=config.cutoff_config,
        pre_cutoff_stress_passed=config.pre_cutoff_stress_passed,
    )

    stability_report: StabilityReport | None = None
    if config.stability_config is not None:
        stability_report = run_stability_check(
            active_client,
            collected_requests,
            config=config.stability_config,
            mandate=mandate,
            billing_ts_us=billing_ts_us,
        )
        # Research-only cost (never deducted from candidate equity / net_return).
        research_llm_cost_micros += stability_report.total_cost_micros

    # 4. Run all 3 stock baselines on the exact same snapshot, folds, & costs.
    bh_summary = _run_single_baseline(
        name="buy_and_hold",
        strategy_factory=lambda: BuyAndHoldBaseline(config.buy_and_hold_config),
        strategy_id=f"buy_and_hold:{config.buy_and_hold_config.benchmark_symbol}",
        baseline_hash_payload=config.buy_and_hold_config.to_canonical(),
        bars=raw_bars,
        by_ts_all=by_ts_all,
        folds=folds,
        config=config,
        snapshot_hash=snapshot_hash,
        corporate_actions=corporate_actions,
        records=records,
        universe=universe,
        registry=registry,
        mlflow_logger=mlflow_logger,
    )
    mom_summary = _run_single_baseline(
        name="simple_momentum",
        strategy_factory=lambda: SimpleMomentumBaseline(config.momentum_config),
        strategy_id="simple_momentum",
        baseline_hash_payload=config.momentum_config.to_canonical(),
        bars=raw_bars,
        by_ts_all=by_ts_all,
        folds=folds,
        config=config,
        snapshot_hash=snapshot_hash,
        corporate_actions=corporate_actions,
        records=records,
        universe=universe,
        registry=registry,
        mlflow_logger=mlflow_logger,
    )
    rand_summary = _run_random_suite_baseline(
        bars=raw_bars,
        by_ts_all=by_ts_all,
        folds=folds,
        config=config,
        snapshot_hash=snapshot_hash,
        corporate_actions=corporate_actions,
        records=records,
        universe=universe,
        registry=registry,
        mlflow_logger=mlflow_logger,
    )

    # 5. Build and validate whitelisted candidate MLflow params/metrics (T14).
    excess_vs_spy: Decimal | None = None
    if bh_summary.walk_forward is not None:
        excess_vs_spy = lab_metrics.excess_return(
            candidate_wf.combined_metrics.net_return,
            bh_summary.walk_forward.combined_metrics.net_return,
        )

    cand_raw_metrics: dict[str, object] = dict(
        candidate_wf.combined_metrics.to_float_report()
    )
    if excess_vs_spy is not None:
        cand_raw_metrics["excess_return"] = float(excess_vs_spy)

    cand_mlflow_params, cand_mlflow_metrics = _build_validated_mlflow_bundle(
        strategy_id=config.strategy_id,
        strategy_version=config.strategy_version,
        git_commit=config.git_commit,
        data_snapshot_hash=snapshot_hash,
        model_name=config.model_name,
        model_version=config.model_version,
        prompt_hash=prompt_hash,
        cost_model_version=config.cost_model.cost_model_version,
        thresholds_version=config.thresholds_version,
        window_start_us=cand_win_start,
        window_end_us=cand_win_end,
        seed=config.seed,
        is_llm=config.is_llm,
        model_cutoff_date=(
            config.model_cutoff_date
            if isinstance(config.model_cutoff_date, datetime)
            else None
        ),
        cutoff_result=candidate_cutoff,
        stability_report=stability_report,
        base_metrics=cand_raw_metrics,
    )

    logged_cand_run_id = candidate_run_id
    if mlflow_logger is not None:
        logged_cand_run_id = mlflow_logger(
            experiment_id=config.experiment_id,
            params=cand_mlflow_params,
            metrics=cand_mlflow_metrics,
            trial_id=candidate_trial_ids[0] if candidate_trial_ids else None,
            is_llm=config.is_llm,
            run_id=candidate_run_id,
        )
        _require_nonempty_str(logged_cand_run_id, name="mlflow_run_id")
        if logged_cand_run_id != candidate_run_id:
            raise ValueError(
                "mlflow_logger returned a different run_id than recorded in "
                f"decision journal: {logged_cand_run_id!r} != {candidate_run_id!r}"
            )

    _emit_trial_events(
        registry,
        candidate_trial_ids,
        event="mlflow_linked",
        mlflow_run_id=logged_cand_run_id,
    )
    _emit_trial_events(
        registry,
        candidate_trial_ids,
        event="finished",
        mlflow_run_id=logged_cand_run_id,
    )

    candidate_result = CandidateEvalResult(
        strategy_id=config.strategy_id,
        trial_key=candidate_trial_key,
        trial_ids=tuple(candidate_trial_ids),
        walk_forward=candidate_wf,
        live_llm_cost_micros=live_llm_cost_micros,
        research_llm_cost_micros=research_llm_cost_micros,
        cutoff_result=candidate_cutoff,
        stability_report=stability_report,
        mlflow_params=MappingProxyType(cand_mlflow_params),
        mlflow_metrics=MappingProxyType(cand_mlflow_metrics),
        mlflow_run_id=logged_cand_run_id,
        decision_count=decision_count,
        excess_return_vs_spy=excess_vs_spy,
    )

    return EvalRunResult(
        config=config,
        data_snapshot_hash=snapshot_hash,
        candidate=candidate_result,
        buy_and_hold=bh_summary,
        simple_momentum=mom_summary,
        seeded_random=rand_summary,
        journal_path=resolved_journal_path,
        journal_entries=journal_entries,
        journal_last_hash=journal_last_hash,
        events_hash=candidate_wf.events_hash,
        state_hash=candidate_wf.state_hash,
    )


def _run_single_baseline(
    *,
    name: str,
    strategy_factory: Callable[[], BuyAndHoldBaseline | SimpleMomentumBaseline],
    strategy_id: str,
    baseline_hash_payload: Mapping[str, CanonicalValue],
    bars: Sequence[MarketBar],
    by_ts_all: Mapping[int, list[MarketBar]],
    folds: Sequence[WalkForwardFold],
    config: EvalRunnerConfig,
    snapshot_hash: str,
    corporate_actions: Sequence[CorporateAction],
    records: Sequence[PITRecord],
    universe: Sequence[UniverseMember] | None,
    registry: TrialRegistrySink | None,
    mlflow_logger: EvalMlflowLogger | None,
) -> BaselineEvalSummary:
    params_hash = canonical_hash(
        f"eval_baseline_{name}",
        {
            "baseline_config": dict(baseline_hash_payload),
            "cost_model_version": config.cost_model.cost_model_version,
            "data_snapshot_hash": snapshot_hash,
            "seed": config.seed,
            "strategy_id": strategy_id,
            "thresholds_version": config.thresholds_version,
            "walk_forward_hash": config.walk_forward_config.canonical_hash(),
        },
    )
    trial_key = f"base-{name}-{params_hash[:16]}"
    trial_ids = _register_fold_trials(
        registry,
        folds=folds,
        experiment_id=config.experiment_id,
        trial_key=trial_key,
        kind="backtest",
        role="baseline",
        strategy_id=strategy_id,
        strategy_version="1",
        git_commit=config.git_commit,
        data_snapshot_hash=snapshot_hash,
        model_name_version="none:0",
        prompt_hash="none",
        cost_model_version=config.cost_model.cost_model_version,
        thresholds_version=config.thresholds_version,
        seed=config.seed,
        params_hash=params_hash,
    )
    try:
        wf = run_walk_forward(
            bars,
            strategy_factory,
            config.walk_forward_config,
            initial_cash_micros=config.initial_cash_micros,
            cost_model=config.cost_model,
            execution_config=config.execution_config,
            corporate_actions=corporate_actions,
            records=records,
            universe=universe,
            role="baseline",
        )
    except Exception as error:
        _emit_trial_events(
            registry,
            trial_ids,
            event="failed",
            mlflow_run_id=None,
            detail=f"baseline {name} failed: {type(error).__name__}",
        )
        raise

    all_trades: list[ClosedTrade] = []
    for item in wf.folds:
        all_trades.extend(item.backtest.closed_trades)
    win_start, win_end = _oos_window_bounds(by_ts_all, folds, all_trades)
    cutoff_res = evaluate_cutoff_guard(
        is_llm=False,
        window_start=win_start,
        window_end=win_end,
        trades=all_trades,
        model_cutoff_date=None,
        config=config.cutoff_config,
    )
    mlflow_params, mlflow_metrics = _build_validated_mlflow_bundle(
        strategy_id=strategy_id,
        strategy_version="1",
        git_commit=config.git_commit,
        data_snapshot_hash=snapshot_hash,
        model_name="none",
        model_version="0",
        prompt_hash="none",
        cost_model_version=config.cost_model.cost_model_version,
        thresholds_version=config.thresholds_version,
        window_start_us=win_start,
        window_end_us=win_end,
        seed=config.seed,
        is_llm=False,
        model_cutoff_date=None,
        cutoff_result=cutoff_res,
        stability_report=None,
        base_metrics=wf.combined_metrics.to_float_report(),
    )
    run_id: str | None = f"offline-base-{name}-{params_hash[:24]}"
    if mlflow_logger is not None:
        run_id = mlflow_logger(
            experiment_id=config.experiment_id,
            params=mlflow_params,
            metrics=mlflow_metrics,
            trial_id=trial_ids[0] if trial_ids else None,
            is_llm=False,
            run_id=run_id,
        )
        _require_nonempty_str(run_id, name="mlflow_run_id")
    _emit_trial_events(registry, trial_ids, event="mlflow_linked", mlflow_run_id=run_id)
    _emit_trial_events(registry, trial_ids, event="finished", mlflow_run_id=run_id)
    return BaselineEvalSummary(
        name=name,
        trial_key=trial_key,
        trial_ids=tuple(trial_ids),
        walk_forward=wf,
        random_suite=None,
        cutoff_result=cutoff_res,
        mlflow_params=MappingProxyType(mlflow_params),
        mlflow_metrics=MappingProxyType(mlflow_metrics),
        mlflow_run_id=run_id,
    )


def _run_random_suite_baseline(
    *,
    bars: Sequence[MarketBar],
    by_ts_all: Mapping[int, list[MarketBar]],
    folds: Sequence[WalkForwardFold],
    config: EvalRunnerConfig,
    snapshot_hash: str,
    corporate_actions: Sequence[CorporateAction],
    records: Sequence[PITRecord],
    universe: Sequence[UniverseMember] | None,
    registry: TrialRegistrySink | None,
    mlflow_logger: EvalMlflowLogger | None,
) -> BaselineEvalSummary:
    params_hash = canonical_hash(
        "eval_baseline_seeded_random",
        {
            "cost_model_version": config.cost_model.cost_model_version,
            "data_snapshot_hash": snapshot_hash,
            "random_config": config.random_config.to_canonical(),
            "random_seeds": list(config.random_seeds),
            "thresholds_version": config.thresholds_version,
            "walk_forward_hash": config.walk_forward_config.canonical_hash(),
        },
    )
    suite_trial_key = f"base-seeded_random-{params_hash[:16]}"
    all_trial_ids: list[int] = []
    for seed in config.random_seeds:
        seed_trial_key = f"base-seeded_random-s{seed}-{params_hash[:12]}"
        all_trial_ids.extend(
            _register_fold_trials(
                registry,
                folds=folds,
                experiment_id=config.experiment_id,
                trial_key=seed_trial_key,
                kind="backtest",
                role="baseline",
                strategy_id=f"seeded_random:{seed}",
                strategy_version="1",
                git_commit=config.git_commit,
                data_snapshot_hash=snapshot_hash,
                model_name_version="none:0",
                prompt_hash="none",
                cost_model_version=config.cost_model.cost_model_version,
                thresholds_version=config.thresholds_version,
                seed=seed,
                params_hash=params_hash,
            )
        )
    try:
        suite = run_random_baseline_suite(
            bars,
            seeds=config.random_seeds,
            initial_cash_micros=config.initial_cash_micros,
            base_config=config.random_config,
            cost_model=config.cost_model,
            execution_config=config.execution_config,
            corporate_actions=corporate_actions,
            records=records,
            universe=universe,
            walk_forward_config=config.walk_forward_config,
            role="baseline",
        )
    except Exception as error:
        _emit_trial_events(
            registry,
            all_trial_ids,
            event="failed",
            mlflow_run_id=None,
            detail=f"baseline seeded_random failed: {type(error).__name__}",
        )
        raise

    first_run = suite.runs[0]
    assert isinstance(first_run, WalkForwardResult)
    first_trades: list[ClosedTrade] = []
    for fold_res in first_run.folds:
        first_trades.extend(fold_res.backtest.closed_trades)
    win_start, win_end = _oos_window_bounds(by_ts_all, folds, first_trades)
    cutoff_res = evaluate_cutoff_guard(
        is_llm=False,
        window_start=win_start,
        window_end=win_end,
        trades=first_trades,
        model_cutoff_date=None,
        config=config.cutoff_config,
    )
    suite_metrics: dict[str, object] = {
        "fees_total_usd": lab_metrics.money_usd(suite.mean_fees_micros),
        "net_return": float(suite.mean_net_return),
        "slippage_total_usd": lab_metrics.money_usd(suite.mean_slippage_micros),
        "trades": float(suite.mean_trades),
    }
    mlflow_params, mlflow_metrics = _build_validated_mlflow_bundle(
        strategy_id="seeded_random",
        strategy_version="1",
        git_commit=config.git_commit,
        data_snapshot_hash=snapshot_hash,
        model_name="none",
        model_version="0",
        prompt_hash="none",
        cost_model_version=config.cost_model.cost_model_version,
        thresholds_version=config.thresholds_version,
        window_start_us=win_start,
        window_end_us=win_end,
        seed=config.random_seeds[0],
        is_llm=False,
        model_cutoff_date=None,
        cutoff_result=cutoff_res,
        stability_report=None,
        base_metrics=suite_metrics,
    )
    run_id: str | None = f"offline-base-seeded_random-{params_hash[:24]}"
    if mlflow_logger is not None:
        run_id = mlflow_logger(
            experiment_id=config.experiment_id,
            params=mlflow_params,
            metrics=mlflow_metrics,
            trial_id=all_trial_ids[0] if all_trial_ids else None,
            is_llm=False,
            run_id=run_id,
        )
        _require_nonempty_str(run_id, name="mlflow_run_id")
    _emit_trial_events(
        registry, all_trial_ids, event="mlflow_linked", mlflow_run_id=run_id
    )
    _emit_trial_events(registry, all_trial_ids, event="finished", mlflow_run_id=run_id)
    return BaselineEvalSummary(
        name="seeded_random",
        trial_key=suite_trial_key,
        trial_ids=tuple(all_trial_ids),
        walk_forward=first_run,
        random_suite=suite,
        cutoff_result=cutoff_res,
        mlflow_params=MappingProxyType(mlflow_params),
        mlflow_metrics=MappingProxyType(mlflow_metrics),
        mlflow_run_id=run_id,
    )


def generate_offline_eval_bars(
    *,
    symbols: Sequence[str] = ("SPY", "AAPL", "MSFT"),
    session_count: int = 80,
    start_after_date: date = date(2024, 6, 3),
) -> tuple[MarketBar, ...]:
    """Generate deterministic XNYS-aligned raw integer-micros bars for offline CLI."""
    if isinstance(symbols, (str, bytes)) or not isinstance(symbols, Sequence):
        raise TypeError("symbols must be a non-empty sequence of ticker strings")
    normalized_syms = tuple(
        sorted({normalize_symbol(sym, name="symbol") for sym in symbols})
    )
    if not normalized_syms:
        raise ValueError("symbols must be non-empty")
    count = _require_int(session_count, name="session_count", minimum=2)
    if type(start_after_date) is not date:
        raise TypeError("start_after_date must be a built-in date")

    calendar = XnysCalendar()
    sessions = calendar.session_dates_strictly_after(start_after_date, count=count)
    bars: list[MarketBar] = []
    for sym_idx, sym in enumerate(normalized_syms):
        base_px = (100 + sym_idx * 40) * MICRO
        for day_idx, session in enumerate(sessions):
            open_us = calendar.official_open_us(session)
            close_us = calendar.official_close_us(session)
            # Pure integer deterministic drift + wave (zero floats).
            wave = ((day_idx * 3 + sym_idx * 5) % 9) - 4
            open_px = base_px + day_idx * 250_000 + wave * 100_000
            close_px = open_px + ((day_idx + sym_idx) % 5 - 1) * 150_000
            high_px = max(open_px, close_px) + 400_000
            low_px = max(1, min(open_px, close_px) - 400_000)
            bars.append(
                make_raw_bar(
                    instrument_id=sym,
                    bar_ts_open=open_us,
                    bar_ts_close=close_us,
                    open_micros=open_px,
                    high_micros=high_px,
                    low_micros=low_px,
                    close_micros=close_px,
                    volume_units=10_000 * MICRO,
                )
            )
    return tuple(bars)


def load_eval_bars_fixture(path: str | os.PathLike[str]) -> tuple[MarketBar, ...]:
    """Load strictly raw integer-micros ``MarketBar`` records from a JSON fixture."""
    fixture_path = Path(path)
    try:
        raw_bytes = fixture_path.read_bytes()
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"eval fixture is unreadable or malformed: {error}") from error

    if isinstance(parsed, dict):
        raw_rows = parsed.get("bars")
    elif isinstance(parsed, list):
        raw_rows = parsed
    else:
        raise ValueError("eval fixture must be a JSON array or object with 'bars'")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError("eval fixture must contain a non-empty 'bars' list")

    bars: list[MarketBar] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            raise ValueError("each bar entry in eval fixture must be a JSON object")
        bars.append(
            make_raw_bar(
                instrument_id=row["instrument_id"],
                bar_ts_open=row["bar_ts_open"],
                bar_ts_close=row["bar_ts_close"],
                open_micros=row["open_micros"],
                high_micros=row["high_micros"],
                low_micros=row["low_micros"],
                close_micros=row["close_micros"],
                volume_units=row.get("volume_units"),
                published_ts=row.get("published_ts"),
                price_adjustment=row.get("price_adjustment", "raw"),
                adjusted=row.get("adjusted", False),
            )
        )
    return validate_raw_bars(bars)


def run_offline_cli_eval(
    *,
    output_dir: Path,
    fixture: Path | None = None,
    strategy_id: str = "llm-swing-offline",
    model_name: str = "offline-mock-llm",
    model_cutoff_date: str = "2024-06-01",
    seed: int = 7,
    train_bars: int = 30,
    test_bars: int = 15,
    step_bars: int = 15,
    embargo_bars: int = 5,
    initial_cash_usd: int = 100_000,
    run_stability: bool = False,
) -> dict[str, object]:
    """Offline entrypoint backing ``jev-lab stocks eval`` (zero network/broker)."""
    _require_int(seed, name="seed")
    _require_int(train_bars, name="train_bars", minimum=1)
    _require_int(test_bars, name="test_bars", minimum=1)
    _require_int(step_bars, name="step_bars", minimum=1)
    _require_int(embargo_bars, name="embargo_bars", minimum=1)
    _require_int(initial_cash_usd, name="initial_cash_usd", minimum=1)
    _require_bool(run_stability, name="run_stability")

    out_root = Path(output_dir)
    if out_root.is_symlink():
        raise JournalSecurityError("output_dir must not be a symlink")
    out_root.mkdir(parents=True, mode=0o700, exist_ok=True)

    wf_config = WalkForwardConfig(
        mode="rolling",
        train_bars=train_bars,
        test_bars=test_bars,
        step_bars=step_bars,
        embargo_bars=embargo_bars,
        max_horizon_bars=min(5, embargo_bars),
    )

    if fixture is not None:
        bars = load_eval_bars_fixture(fixture)
    else:
        needed_sessions = max(80, train_bars + embargo_bars + test_bars * 2)
        bars = generate_offline_eval_bars(session_count=needed_sessions)

    momentum_lookback = max(2, min(20, train_bars - 1))
    momentum_skip = max(1, min(3, momentum_lookback - 1))
    stability_cfg = StabilityConfig(seed=seed) if run_stability else None

    config = EvalRunnerConfig(
        strategy_id=strategy_id,
        model_name=model_name,
        model_cutoff_date=model_cutoff_date,
        is_llm=True,
        candidate_budget="live",
        seed=seed,
        initial_cash_micros=initial_cash_usd * MICRO,
        walk_forward_config=wf_config,
        cost_model=CostModel(
            cost_model_version="v1",
            half_spread_bps_ppm=500,
            slippage_bps_ppm=500,
        ),
        momentum_config=SimpleMomentumConfig(
            lookback_bars=momentum_lookback,
            skip_bars=momentum_skip,
            rebalance_every_bars=max(1, min(5, test_bars)),
        ),
        random_seeds=(seed, seed + 1, seed + 2),
        stability_config=stability_cfg,
    )

    journal_path = out_root / "decision_journal.jsonl"
    registry_path = out_root / "trial_registry.jsonl"
    _validate_clean_output_file(journal_path, label="decision journal")
    _validate_clean_output_file(registry_path, label="trial registry")
    registry = InMemoryTrialRegistry(output_path=registry_path, must_be_empty=True)

    result = run_evaluation(
        bars,
        config=config,
        journal_path=journal_path,
        registry=registry,
    )
    replay = replay_decision_journal(
        result.journal_path,
        bars,
        initial_cash_micros=config.initial_cash_micros,
        cost_model=config.cost_model,
        execution_config=config.execution_config,
        walk_forward_config=config.walk_forward_config,
        strategy_id=config.strategy_id,
        role="candidate",
        expected_events_hash=result.events_hash,
        expected_state_hash=result.state_hash,
    )
    registry.verify_chains()

    summary = result.to_summary_dict()
    summary["replay_verified"] = replay.verified
    summary["trial_registry"] = {
        "candidate_trial_key": result.candidate.trial_key,
        "chain_verified": True,
        "dsr_trial_count": registry.dsr_trial_count(),
        "event_count": len(registry.events),
        "path": str(registry_path),
        "trial_count": len(registry.trials),
    }
    return summary


__all__ = [
    "BaselineEvalSummary",
    "CandidateEvalResult",
    "CandidateRequestBuilder",
    "DECISION_JOURNAL_SCHEMA_VERSION",
    "DEFAULT_EVAL_PROMPT",
    "DecisionJournalRecord",
    "DecisionJournalWriter",
    "EvalMlflowLogger",
    "EvalRunResult",
    "EvalRunnerConfig",
    "InMemoryTrialRegistry",
    "JournalCorruptionError",
    "JournalOutcome",
    "JournalReplayMismatchError",
    "JournalReplayResult",
    "JournalSecurityError",
    "PsqlTrialRegistryAdapter",
    "TrialRegistrySink",
    "generate_offline_eval_bars",
    "iter_decision_journal",
    "load_eval_bars_fixture",
    "read_decision_journal",
    "replay_decision_journal",
    "run_evaluation",
    "run_offline_cli_eval",
]
