"""Strict JSON LLM signal adapter with replay cache, budget cap, and metrics (P3-3).

Implements the ADR-2 boundary:

- The LLM adapter emits validated :class:`~jev_trading_lab.risk.contracts.Signal`
  objects **only** — never orders, and with **zero** broker, execution, or
  network library imports.
- Default transport is :class:`OfflineMockTransport` (zero real network calls).
- Retries HTTP 429 (:class:`LLMRateLimitError`) and timeouts
  (:class:`LLMTimeoutError`) with deterministic exponential backoff via an
  injectable ``sleep_fn`` (default no-op for offline/test runs), re-checking
  the monthly budget cap before every retry attempt.
- Parses raw LLM output fail-closed: rejects duplicate keys, ``NaN``/``Infinity``,
  unknown/extra keys, missing required keys, and ``float``/``bool`` in integer
  micros fields (``outcome="invalid_json"``).
- Normalizes multiline ``rationale`` values to a single whitespace-collapsed line
  before constructing :class:`Signal`, enforces
  ``signal.asof_ts_us == request.asof_ts_us``, and classifies domain/contract/
  mandate violations fail-closed as ``outcome="out_of_mandate"``.
- Integrates with :class:`~jev_trading_lab.llm.cache.ReplayCache`
  (``bypass_cache=True`` for G6 stability reruns; cache hits skip transport,
  bill ``$0``, and do **not** increment ``trader_llm_calls_total``),
  :class:`~jev_trading_lab.llm.budget.LLMBudgetEnforcer` (billed to an
  injectable ``billing_clock`` / ``billing_ts_us`` — never ``request.asof_ts_us``
  — with pre-call reservation and hard stop before transport), and optional
  :class:`~jev_trading_lab.exporter.MetricsExporter`.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final, Literal, Protocol

from jev_trading_lab.core.ids import (
    CanonicalValue,
    canonical_hash,
    canonical_json_bytes,
)
from jev_trading_lab.core.time import datetime_to_utc_us, validate_utc_us
from jev_trading_lab.exporter import LLM_OUTCOMES, MetricsExporter
from jev_trading_lab.llm.budget import (
    VALID_BUDGETS,
    BudgetExceededError,
    BudgetKind,
    LLMBudgetEnforcer,
)
from jev_trading_lab.llm.cache import (
    CachedResponse,
    ReplayCache,
    build_cache_key,
)
from jev_trading_lab.risk.contracts import (
    BPS_SCALE,
    MAX_INT64,
    MAX_RATIONALE_LENGTH,
    Signal,
    SignalSide,
    normalize_symbol,
)

DEFAULT_SCHEMA_VERSION: Final[str] = "signal.v1"
LLMOutcome = Literal["ok", "error", "rate_limited", "invalid_json", "out_of_mandate"]
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")

_REQUIRED_SIGNAL_FIELDS: Final[frozenset[str]] = frozenset(
    {"symbol", "side", "asof_ts_us", "strategy_id", "signal_id"}
)
_OPTIONAL_SIGNAL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "target_notional_micros",
        "quantity_micros",
        "target_weight_bps",
        "confidence_bps",
        "horizon_bars",
        "stop_loss_bps",
        "rationale",
    }
)
_ALL_SIGNAL_FIELDS: Final[frozenset[str]] = (
    _REQUIRED_SIGNAL_FIELDS | _OPTIONAL_SIGNAL_FIELDS
)
_REQUIRED_STR_FIELDS: Final[frozenset[str]] = frozenset(
    {"symbol", "side", "strategy_id", "signal_id"}
)
_OPTIONAL_INT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "target_notional_micros",
        "quantity_micros",
        "target_weight_bps",
        "confidence_bps",
        "horizon_bars",
        "stop_loss_bps",
    }
)


class InvalidSignalJsonError(ValueError):
    """Raised when raw LLM output violates strict JSON syntax or schema types."""


class OutOfMandateError(ValueError):
    """Raised when syntactically valid JSON violates signal contract or mandate."""


class LLMTransportError(RuntimeError):
    """Base error raised by an :class:`LLMTransport`."""

    def __init__(
        self,
        message: str,
        *,
        cost_micros: int = 0,
        latency_seconds: float = 0.0,
    ) -> None:
        self.cost_micros = _require_nonneg_int(cost_micros, name="cost_micros")
        self.latency_seconds = _require_nonneg_seconds(
            latency_seconds, name="latency_seconds"
        )
        super().__init__(message)


class LLMRateLimitError(LLMTransportError):
    """Retryable HTTP 429 rate-limit error raised by a transport."""

    def __init__(
        self,
        message: str = "LLM transport rate limited (HTTP 429)",
        *,
        retry_after_seconds: float | None = None,
        cost_micros: int = 0,
        latency_seconds: float = 0.0,
    ) -> None:
        if retry_after_seconds is not None:
            retry_after_seconds = _require_nonneg_seconds(
                retry_after_seconds, name="retry_after_seconds"
            )
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            message,
            cost_micros=cost_micros,
            latency_seconds=latency_seconds,
        )


class LLMTimeoutError(LLMTransportError):
    """Retryable timeout error raised by a transport."""

    def __init__(
        self,
        message: str = "LLM transport timed out",
        *,
        cost_micros: int = 0,
        latency_seconds: float = 0.0,
    ) -> None:
        super().__init__(
            message,
            cost_micros=cost_micros,
            latency_seconds=latency_seconds,
        )


def _require_identifier(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} must not contain control characters or NUL bytes")
    if value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{name} must not have leading or trailing whitespace")
    return value


def _require_sha256(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256")
    return value


def _default_billing_clock_us() -> int:
    """Return current real UTC timestamp in exact integer microseconds."""
    return datetime_to_utc_us(datetime.now(UTC))


def _require_prompt(value: object) -> str:
    if type(value) is not str:
        raise TypeError("prompt must be a str")
    if "\x00" in value:
        raise ValueError("prompt must not contain NUL bytes")
    if value.strip() == "":
        raise ValueError("prompt must be a non-empty string")
    return value


def _require_nonneg_int(value: object, *, name: str, maximum: int = MAX_INT64) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if not 0 <= value <= maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}")
    return value


def _require_pos_int(value: object, *, name: str, maximum: int = MAX_INT64) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


def _require_positive_utc_us(value: object, *, name: str = "asof_ts_us") -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    validated = validate_utc_us(value)
    if validated <= 0:
        raise ValueError(f"{name} must be > 0")
    return validated


def _require_nonneg_seconds(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite int or float >= 0")
    as_float = float(value)
    if not math.isfinite(as_float) or as_float < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0")
    return as_float


def _require_pos_seconds(value: object, *, name: str) -> float:
    as_float = _require_nonneg_seconds(value, name=name)
    if as_float <= 0.0:
        raise ValueError(f"{name} must be > 0")
    return as_float


def _reject_json_constant(token: str) -> object:
    raise InvalidSignalJsonError(f"non-finite JSON constant is forbidden: {token!r}")


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidSignalJsonError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def normalize_rationale(rationale: str) -> str:
    """Normalize multiline rationale into a single whitespace-collapsed line.

    Strips leading/trailing whitespace, removes ``\\n``, ``\\r``, ``\\t``, and
    collapses internal whitespace runs to single ASCII spaces. Rejects NUL bytes,
    non-whitespace ASCII control characters, empty results, and lengths over
    :data:`~jev_trading_lab.risk.contracts.MAX_RATIONALE_LENGTH`.
    """
    if type(rationale) is not str:
        raise TypeError("rationale must be a str")
    if "\x00" in rationale or any(
        (ord(ch) < 32 and ch not in "\n\r\t") or ord(ch) == 127 for ch in rationale
    ):
        raise OutOfMandateError(
            "rationale must not contain NUL bytes or non-whitespace control characters"
        )
    normalized = " ".join(rationale.split())
    if normalized == "":
        raise OutOfMandateError("rationale must be non-empty after normalization")
    if len(normalized) > MAX_RATIONALE_LENGTH:
        raise OutOfMandateError(
            f"rationale exceeds maximum length of {MAX_RATIONALE_LENGTH} characters"
        )
    return normalized


@dataclass(frozen=True, slots=True)
class SignalMandate:
    """Immutable mandate policy enforced fail-closed on parsed LLM signals."""

    allowed_symbols: frozenset[str] | None = None
    allowed_sides: frozenset[SignalSide] = frozenset(
        {SignalSide.BUY, SignalSide.SELL, SignalSide.HOLD}
    )
    max_target_notional_micros: int | None = None
    max_quantity_micros: int | None = None
    max_target_weight_bps: int | None = None
    min_confidence_bps: int | None = None
    expected_strategy_id: str | None = None

    def __post_init__(self) -> None:
        if self.allowed_symbols is not None:
            if not isinstance(self.allowed_symbols, (frozenset, set)):
                raise TypeError("allowed_symbols must be a set, frozenset, or None")
            normalized_symbols = frozenset(
                normalize_symbol(sym, name="allowed_symbols entry")
                for sym in self.allowed_symbols
            )
            if not normalized_symbols:
                raise ValueError("allowed_symbols must not be empty when specified")
            object.__setattr__(self, "allowed_symbols", normalized_symbols)

        if not isinstance(self.allowed_sides, (frozenset, set)):
            raise TypeError("allowed_sides must be a set or frozenset of SignalSide")
        resolved_sides: set[SignalSide] = set()
        for side in self.allowed_sides:
            if not isinstance(side, SignalSide):
                raise TypeError("allowed_sides entries must be SignalSide")
            resolved_sides.add(side)
        if not resolved_sides:
            raise ValueError("allowed_sides must not be empty")
        object.__setattr__(self, "allowed_sides", frozenset(resolved_sides))

        if self.max_target_notional_micros is not None:
            _require_pos_int(
                self.max_target_notional_micros, name="max_target_notional_micros"
            )
        if self.max_quantity_micros is not None:
            _require_pos_int(self.max_quantity_micros, name="max_quantity_micros")
        if self.max_target_weight_bps is not None:
            _require_pos_int(
                self.max_target_weight_bps,
                name="max_target_weight_bps",
                maximum=BPS_SCALE,
            )
        if self.min_confidence_bps is not None:
            _require_nonneg_int(
                self.min_confidence_bps,
                name="min_confidence_bps",
                maximum=BPS_SCALE,
            )
        if self.expected_strategy_id is not None:
            _require_identifier(self.expected_strategy_id, name="expected_strategy_id")

    def validate(self, signal: Signal) -> None:
        """Raise :class:`OutOfMandateError` if ``signal`` breaches this mandate."""
        if (
            self.allowed_symbols is not None
            and signal.symbol not in self.allowed_symbols
        ):
            raise OutOfMandateError(
                f"symbol {signal.symbol!r} is outside allowed mandate universe"
            )
        if signal.side not in self.allowed_sides:
            raise OutOfMandateError(
                f"side {signal.side.value!r} is outside allowed mandate sides"
            )
        if (
            self.max_target_notional_micros is not None
            and signal.target_notional_micros is not None
            and signal.target_notional_micros > self.max_target_notional_micros
        ):
            raise OutOfMandateError(
                "target_notional_micros exceeds mandate cap "
                f"({signal.target_notional_micros} > {self.max_target_notional_micros})"
            )
        if (
            self.max_quantity_micros is not None
            and signal.quantity_micros is not None
            and signal.quantity_micros > self.max_quantity_micros
        ):
            raise OutOfMandateError(
                "quantity_micros exceeds mandate cap "
                f"({signal.quantity_micros} > {self.max_quantity_micros})"
            )
        if (
            self.max_target_weight_bps is not None
            and signal.target_weight_bps is not None
            and signal.target_weight_bps > self.max_target_weight_bps
        ):
            raise OutOfMandateError(
                "target_weight_bps exceeds mandate cap "
                f"({signal.target_weight_bps} > {self.max_target_weight_bps})"
            )
        if self.min_confidence_bps is not None:
            if (
                signal.confidence_bps is None
                or signal.confidence_bps < self.min_confidence_bps
            ):
                raise OutOfMandateError(
                    f"confidence_bps below mandate minimum ({self.min_confidence_bps})"
                )
        if (
            self.expected_strategy_id is not None
            and signal.strategy_id != self.expected_strategy_id
        ):
            raise OutOfMandateError(
                f"strategy_id {signal.strategy_id!r} does not match expected "
                f"{self.expected_strategy_id!r}"
            )


def parse_signal_json(
    raw: str | bytes | bytearray,
    *,
    mandate: SignalMandate | None = None,
    expected_asof_ts_us: int | None = None,
) -> Signal:
    """Strictly parse raw LLM output into a validated :class:`Signal`.

    Raises
    ------
    InvalidSignalJsonError
        On invalid UTF-8, JSON syntax errors, non-object roots, duplicate keys,
        ``NaN``/``Infinity``, unknown/extra keys, missing required keys, or wrong
        JSON types (such as ``float`` or ``bool`` in integer micros fields).
    OutOfMandateError
        When JSON is syntactically and structurally valid, but violates
        :class:`Signal` contract/range rules, ``expected_asof_ts_us`` equality,
        or the supplied :class:`SignalMandate`.
    """
    if expected_asof_ts_us is not None:
        _require_positive_utc_us(expected_asof_ts_us, name="expected_asof_ts_us")
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise InvalidSignalJsonError("signal JSON must be valid UTF-8") from error
    elif type(raw) is str:
        text = raw
    else:
        raise InvalidSignalJsonError("signal JSON input must be str or bytes")

    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except InvalidSignalJsonError:
        raise
    except json.JSONDecodeError as error:
        raise InvalidSignalJsonError(f"invalid signal JSON: {error}") from error

    if not isinstance(parsed, dict):
        raise InvalidSignalJsonError("signal JSON root must be a JSON object")

    keys = set(parsed.keys())
    unknown = keys - _ALL_SIGNAL_FIELDS
    if unknown:
        raise InvalidSignalJsonError(
            f"unknown signal fields: {', '.join(sorted(unknown))}"
        )
    missing = _REQUIRED_SIGNAL_FIELDS - keys
    if missing:
        raise InvalidSignalJsonError(
            f"missing required signal fields: {', '.join(sorted(missing))}"
        )

    for field_name in _REQUIRED_STR_FIELDS:
        if type(parsed[field_name]) is not str:
            raise InvalidSignalJsonError(f"{field_name} must be a JSON string")

    if type(parsed["asof_ts_us"]) is not int:
        raise InvalidSignalJsonError(
            "asof_ts_us must be a strict JSON integer (no float or bool)"
        )

    for field_name in _OPTIONAL_INT_FIELDS:
        val = parsed.get(field_name)
        if val is not None and type(val) is not int:
            raise InvalidSignalJsonError(
                f"{field_name} must be a strict JSON integer or null (no float or bool)"
            )

    raw_rationale = parsed.get("rationale")
    normalized_payload: dict[str, object] = dict(parsed)
    if raw_rationale is not None:
        if type(raw_rationale) is not str:
            raise InvalidSignalJsonError("rationale must be a JSON string or null")
        normalized_payload["rationale"] = normalize_rationale(raw_rationale)

    try:
        signal = Signal.from_dict(normalized_payload)
    except TypeError as error:
        raise InvalidSignalJsonError(str(error)) from error
    except ValueError as error:
        raise OutOfMandateError(str(error)) from error

    if expected_asof_ts_us is not None and signal.asof_ts_us != expected_asof_ts_us:
        raise OutOfMandateError(
            f"signal asof_ts_us ({signal.asof_ts_us}) does not match "
            f"request asof_ts_us ({expected_asof_ts_us})"
        )

    if mandate is not None:
        if not isinstance(mandate, SignalMandate):
            raise TypeError("mandate must be a SignalMandate or None")
        mandate.validate(signal)

    return signal


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """Immutable LLM signal request with deterministic content-addressed hashes."""

    model: str
    model_version: str
    prompt: str
    input_payload: Mapping[str, CanonicalValue]
    asof_ts_us: int
    schema_version: str = DEFAULT_SCHEMA_VERSION
    budget: BudgetKind = "research"
    estimated_cost_micros: int = 0
    prompt_hash: str = ""
    input_hash: str = ""
    cache_key: str = ""

    def __post_init__(self) -> None:
        _require_identifier(self.model, name="model")
        _require_identifier(self.model_version, name="model_version")
        _require_prompt(self.prompt)
        if not isinstance(self.input_payload, Mapping):
            raise TypeError("input_payload must be a mapping")
        _require_positive_utc_us(self.asof_ts_us, name="asof_ts_us")
        _require_identifier(self.schema_version, name="schema_version")
        if type(self.budget) is not str or self.budget not in VALID_BUDGETS:
            raise ValueError("budget must be 'live' or 'research'")
        _require_nonneg_int(self.estimated_cost_micros, name="estimated_cost_micros")

        # Canonicalize and detach input_payload from caller mutations; also
        # enforces the repo-wide rule that canonical payloads forbid floats.
        canonical_bytes = canonical_json_bytes(self.input_payload)
        frozen_copy = json.loads(canonical_bytes.decode("utf-8"))
        if not isinstance(frozen_copy, dict):
            raise TypeError("input_payload must serialize to a JSON object")
        object.__setattr__(self, "input_payload", MappingProxyType(frozen_copy))

        computed_prompt_hash = canonical_hash("llm_prompt", self.prompt)
        computed_input_hash = canonical_hash("llm_input", frozen_copy)
        if self.prompt_hash != "":
            validated_prompt_hash = _require_sha256(
                self.prompt_hash, name="prompt_hash"
            )
            if validated_prompt_hash != computed_prompt_hash:
                raise ValueError(
                    "prompt_hash must be omitted or match canonical SHA-256 of prompt"
                )
        if self.input_hash != "":
            validated_input_hash = _require_sha256(self.input_hash, name="input_hash")
            if validated_input_hash != computed_input_hash:
                raise ValueError(
                    "input_hash must be omitted or match canonical SHA-256 of "
                    "input_payload"
                )
        computed_cache_key = build_cache_key(
            model=self.model,
            model_version=self.model_version,
            prompt_hash=computed_prompt_hash,
            input_hash=computed_input_hash,
            schema_version=self.schema_version,
        )
        if self.cache_key != "":
            validated_cache_key = _require_sha256(self.cache_key, name="cache_key")
            if validated_cache_key != computed_cache_key:
                raise ValueError(
                    "cache_key must be omitted or match canonical SHA-256 of key inputs"
                )
        object.__setattr__(self, "prompt_hash", computed_prompt_hash)
        object.__setattr__(self, "input_hash", computed_input_hash)
        object.__setattr__(self, "cache_key", computed_cache_key)


@dataclass(frozen=True, slots=True)
class TransportResponse:
    """Immutable raw response returned by an :class:`LLMTransport`."""

    raw_output: str
    cost_micros: int = 0
    latency_seconds: float = 0.0

    def __post_init__(self) -> None:
        if type(self.raw_output) is not str:
            raise TypeError("raw_output must be a str")
        _require_nonneg_int(self.cost_micros, name="cost_micros")
        validated_latency = _require_nonneg_seconds(
            self.latency_seconds, name="latency_seconds"
        )
        object.__setattr__(self, "latency_seconds", validated_latency)


class LLMTransport(Protocol):
    """Injectable transport protocol returning raw LLM output (offline by default)."""

    def __call__(self, request: LLMRequest) -> TransportResponse: ...


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Deterministic exponential backoff configuration for 429 and timeout errors."""

    max_retries: int = 3
    initial_backoff_seconds: float = 1.0
    backoff_multiplier: float = 2.0
    max_backoff_seconds: float = 60.0

    def __post_init__(self) -> None:
        _require_nonneg_int(self.max_retries, name="max_retries", maximum=100)
        initial = _require_pos_seconds(
            self.initial_backoff_seconds, name="initial_backoff_seconds"
        )
        multiplier = _require_pos_seconds(
            self.backoff_multiplier, name="backoff_multiplier"
        )
        if multiplier < 1.0:
            raise ValueError("backoff_multiplier must be >= 1.0")
        maximum = _require_pos_seconds(
            self.max_backoff_seconds, name="max_backoff_seconds"
        )
        if maximum < initial:
            raise ValueError("max_backoff_seconds must be >= initial_backoff_seconds")
        object.__setattr__(self, "initial_backoff_seconds", initial)
        object.__setattr__(self, "backoff_multiplier", multiplier)
        object.__setattr__(self, "max_backoff_seconds", maximum)

    def delay_for_retry(
        self,
        retry_index: int,
        *,
        retry_after_seconds: float | None = None,
    ) -> float:
        """Compute deterministic backoff delay in seconds for ``retry_index``."""
        idx = _require_nonneg_int(retry_index, name="retry_index", maximum=100)
        computed = min(
            self.max_backoff_seconds,
            self.initial_backoff_seconds * (self.backoff_multiplier**idx),
        )
        if retry_after_seconds is not None:
            hint = _require_nonneg_seconds(
                retry_after_seconds, name="retry_after_seconds"
            )
            return min(self.max_backoff_seconds, max(computed, hint))
        return computed


class OfflineMockTransport:
    """Deterministic offline transport making zero network calls.

    Supports scripted responses/exceptions, a custom offline responder callable,
    a static default response, or an auto-generated valid ``HOLD`` signal JSON.
    """

    def __init__(
        self,
        *,
        responses: Sequence[TransportResponse | Exception] | None = None,
        responder: Callable[[LLMRequest], TransportResponse] | None = None,
        default_response: TransportResponse | None = None,
        is_free: bool | None = None,
    ) -> None:
        if responder is not None and not callable(responder):
            raise TypeError("responder must be callable or None")
        if default_response is not None and not isinstance(
            default_response, TransportResponse
        ):
            raise TypeError("default_response must be a TransportResponse or None")
        if is_free is not None and type(is_free) is not bool:
            raise TypeError("is_free must be a bool or None")
        queue: list[TransportResponse | Exception] = []
        if responses is not None:
            for item in responses:
                if not isinstance(item, (TransportResponse, Exception)):
                    raise TypeError(
                        "responses entries must be TransportResponse or Exception"
                    )
                queue.append(item)
        self._queue: list[TransportResponse | Exception] = queue
        self._responder = responder
        self._default_response = default_response
        if is_free is not None:
            self._is_free = is_free
        else:
            default_is_zero = (
                default_response is None or default_response.cost_micros == 0
            )
            queue_is_zero = all(getattr(item, "cost_micros", 0) == 0 for item in queue)
            self._is_free = responder is None and default_is_zero and queue_is_zero
        self._calls: list[LLMRequest] = []

    @property
    def is_free_transport(self) -> bool:
        """Return whether this transport is explicitly zero-cost / offline-free."""
        return self._is_free

    @property
    def calls(self) -> tuple[LLMRequest, ...]:
        """Return all :class:`LLMRequest` objects received by this transport."""
        return tuple(self._calls)

    @property
    def call_count(self) -> int:
        """Return the total number of transport invocations."""
        return len(self._calls)

    def __call__(self, request: LLMRequest) -> TransportResponse:
        if not isinstance(request, LLMRequest):
            raise TypeError("request must be an LLMRequest")
        self._calls.append(request)
        if self._queue:
            item = self._queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if self._responder is not None:
            response = self._responder(request)
            if not isinstance(response, TransportResponse):
                raise TypeError("responder must return a TransportResponse")
            return response
        if self._default_response is not None:
            return self._default_response

        raw_symbol = request.input_payload.get("symbol")
        symbol = raw_symbol if type(raw_symbol) is str and raw_symbol.strip() else "SPY"
        raw_strategy = request.input_payload.get("strategy_id")
        strategy_id = (
            raw_strategy
            if type(raw_strategy) is str and raw_strategy.strip()
            else "offline-mock"
        )
        payload = {
            "symbol": symbol,
            "side": SignalSide.HOLD.value,
            "asof_ts_us": request.asof_ts_us,
            "strategy_id": strategy_id,
            "signal_id": f"mock-{request.cache_key[:16]}",
            "rationale": "Offline mock default HOLD signal",
        }
        return TransportResponse(
            raw_output=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            cost_micros=0,
            latency_seconds=0.0,
        )


@dataclass(frozen=True, slots=True)
class LLMCallResult:
    """Immutable fail-closed result of :meth:`LLMSignalClient.generate_signal`."""

    outcome: LLMOutcome
    signal: Signal | None
    raw_output: str | None
    cache_key: str
    cache_hit: bool
    attempts: int
    cost_micros: int
    latency_seconds: float
    error_message: str | None = None

    def __post_init__(self) -> None:
        if type(self.outcome) is not str or self.outcome not in LLM_OUTCOMES:
            raise ValueError(f"invalid LLM outcome: {self.outcome!r}")
        if type(self.cache_hit) is not bool:
            raise TypeError("cache_hit must be a bool")
        _require_nonneg_int(self.attempts, name="attempts")
        _require_nonneg_int(self.cost_micros, name="cost_micros")
        validated_latency = _require_nonneg_seconds(
            self.latency_seconds, name="latency_seconds"
        )
        object.__setattr__(self, "latency_seconds", validated_latency)
        if self.outcome == "ok":
            if not isinstance(self.signal, Signal):
                raise ValueError("outcome='ok' requires a validated Signal")
            if self.error_message is not None:
                raise ValueError("outcome='ok' must not include error_message")
        else:
            if self.signal is not None:
                raise ValueError(
                    f"non-ok outcome {self.outcome!r} must have signal=None"
                )
            if type(self.error_message) is not str or self.error_message.strip() == "":
                raise ValueError(
                    f"non-ok outcome {self.outcome!r} requires non-empty error_message"
                )

    @property
    def ok(self) -> bool:
        """Return ``True`` iff ``outcome == 'ok'`` and ``signal`` is present."""
        return self.outcome == "ok" and self.signal is not None


def _noop_sleep(_seconds: float) -> None:
    return None


class LLMSignalClient:
    """Strict JSON LLM signal adapter with cache, budget cap, backoff, and metrics."""

    def __init__(
        self,
        *,
        transport: LLMTransport | None = None,
        cache: ReplayCache | None = None,
        budget_enforcer: LLMBudgetEnforcer | None = None,
        exporter: MetricsExporter | None = None,
        retry_policy: RetryPolicy | None = None,
        mandate: SignalMandate | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        billing_clock: Callable[[], int] | None = None,
    ) -> None:
        if transport is None:
            resolved_transport: LLMTransport = OfflineMockTransport()
        elif callable(transport):
            resolved_transport = transport
        else:
            raise TypeError("transport must be callable or None")

        if cache is None:
            resolved_cache = ReplayCache()
        elif isinstance(cache, ReplayCache):
            resolved_cache = cache
        else:
            raise TypeError("cache must be a ReplayCache or None")

        if budget_enforcer is None:
            resolved_budget = LLMBudgetEnforcer()
        elif isinstance(budget_enforcer, LLMBudgetEnforcer):
            resolved_budget = budget_enforcer
        else:
            raise TypeError("budget_enforcer must be an LLMBudgetEnforcer or None")

        if exporter is not None and not isinstance(exporter, MetricsExporter):
            raise TypeError("exporter must be a MetricsExporter or None")

        if retry_policy is None:
            resolved_retry = RetryPolicy()
        elif isinstance(retry_policy, RetryPolicy):
            resolved_retry = retry_policy
        else:
            raise TypeError("retry_policy must be a RetryPolicy or None")

        if mandate is None:
            resolved_mandate = SignalMandate()
        elif isinstance(mandate, SignalMandate):
            resolved_mandate = mandate
        else:
            raise TypeError("mandate must be a SignalMandate or None")

        if sleep_fn is None:
            resolved_sleep: Callable[[float], None] = _noop_sleep
        elif callable(sleep_fn):
            resolved_sleep = sleep_fn
        else:
            raise TypeError("sleep_fn must be callable or None")

        if billing_clock is not None:
            if not callable(billing_clock):
                raise TypeError("billing_clock must be callable or None")
            resolved_billing_clock: Callable[[], int] = billing_clock
        elif resolved_budget.billing_clock is not None:
            resolved_billing_clock = resolved_budget.billing_clock
        else:
            resolved_billing_clock = _default_billing_clock_us

        self._transport = resolved_transport
        self._cache = resolved_cache
        self._budget_enforcer = resolved_budget
        self._exporter = exporter
        self._retry_policy = resolved_retry
        self._mandate = resolved_mandate
        self._sleep_fn = resolved_sleep
        self._billing_clock = resolved_billing_clock

    @property
    def transport(self) -> LLMTransport:
        return self._transport

    @property
    def cache(self) -> ReplayCache:
        return self._cache

    @property
    def budget_enforcer(self) -> LLMBudgetEnforcer:
        return self._budget_enforcer

    @property
    def exporter(self) -> MetricsExporter | None:
        return self._exporter

    @property
    def retry_policy(self) -> RetryPolicy:
        return self._retry_policy

    @property
    def mandate(self) -> SignalMandate:
        return self._mandate

    @property
    def billing_clock(self) -> Callable[[], int]:
        """Return the clock callable used to determine budget billing month."""
        return self._billing_clock

    def _resolve_billing_ts_us(self, billing_ts_us: int | None) -> int:
        if billing_ts_us is not None:
            return _require_positive_utc_us(billing_ts_us, name="billing_ts_us")
        return _require_positive_utc_us(self._billing_clock(), name="billing_clock()")

    def _record_transport_metrics(
        self,
        *,
        model: str,
        budget: BudgetKind,
        outcome: LLMOutcome,
        cost_micros: int,
        latency_seconds: float,
    ) -> None:
        if self._exporter is None:
            return
        self._exporter.add_llm_call(model, outcome)
        self._exporter.observe_llm_latency(model, latency_seconds)
        self._exporter.add_llm_cost_micros(model, budget, cost_micros)

    def generate_signal(
        self,
        request: LLMRequest,
        *,
        bypass_cache: bool = False,
        mandate: SignalMandate | None = None,
        billing_ts_us: int | None = None,
    ) -> LLMCallResult:
        """Execute a signal request with cache replay, budget cap, and strict parsing.

        Notes
        -----
        - A replay cache hit skips transport, bills ``$0``, and does **not**
          increment ``trader_llm_calls_total`` (nor observe
          ``trader_llm_latency_seconds`` or ``trader_llm_cost_usd_total``).
        - Budget accounting is always scoped to the billing month derived from
          ``billing_ts_us`` (or ``self.billing_clock()``), never from
          ``request.asof_ts_us``.
        - For any transport not explicitly marked ``is_free_transport = True``,
          ``request.estimated_cost_micros`` must be ``> 0`` and is reserved
          pre-call and settled against actual cost on every attempt.

        Raises
        ------
        BudgetExceededError
            Raised fail-closed **before** calling transport (or before a retry)
            when monthly spend has reached or would exceed the configured cap.
        ValueError
            Raised when a non-free transport is invoked with
            ``estimated_cost_micros == 0`` (and the cap is not yet reached).
        """
        if not isinstance(request, LLMRequest):
            raise TypeError("request must be an LLMRequest")
        if type(bypass_cache) is not bool:
            raise TypeError("bypass_cache must be a bool")
        if mandate is not None and not isinstance(mandate, SignalMandate):
            raise TypeError("mandate must be a SignalMandate or None")
        if billing_ts_us is not None:
            _require_positive_utc_us(billing_ts_us, name="billing_ts_us")

        effective_mandate = self._mandate if mandate is None else mandate
        cache_key = request.cache_key

        # 1. Content-addressed replay cache lookup (skips transport, billing, and
        #    trader_llm_calls_total metric increment).
        cached = self._cache.get(cache_key, bypass_cache=bypass_cache)
        if cached is not None:
            try:
                signal = parse_signal_json(
                    cached.raw_output,
                    mandate=effective_mandate,
                    expected_asof_ts_us=request.asof_ts_us,
                )
            except InvalidSignalJsonError as error:
                return LLMCallResult(
                    outcome="invalid_json",
                    signal=None,
                    raw_output=cached.raw_output,
                    cache_key=cache_key,
                    cache_hit=True,
                    attempts=0,
                    cost_micros=0,
                    latency_seconds=0.0,
                    error_message=str(error),
                )
            except OutOfMandateError as error:
                return LLMCallResult(
                    outcome="out_of_mandate",
                    signal=None,
                    raw_output=cached.raw_output,
                    cache_key=cache_key,
                    cache_hit=True,
                    attempts=0,
                    cost_micros=0,
                    latency_seconds=0.0,
                    error_message=str(error),
                )
            return LLMCallResult(
                outcome="ok",
                signal=signal,
                raw_output=cached.raw_output,
                cache_key=cache_key,
                cache_hit=True,
                attempts=0,
                cost_micros=0,
                latency_seconds=0.0,
            )

        # 2 & 3. Pre-call budget check/reservation before EVERY attempt (using
        #        billing_clock / billing_ts_us, never request.asof_ts_us) and
        #        transport invocation with deterministic exponential backoff.
        require_positive_estimate = (
            getattr(self._transport, "is_free_transport", False) is not True
        )
        total_cost = 0
        total_latency = 0.0
        attempts = 0
        response: TransportResponse | None = None
        last_failure_outcome: LLMOutcome = "error"
        last_billing_ts_us: int | None = None

        for attempt in range(self._retry_policy.max_retries + 1):
            attempt_billing_ts_us = self._resolve_billing_ts_us(billing_ts_us)
            try:
                reserved = self._budget_enforcer.reserve_pre_call(
                    budget=request.budget,
                    estimated_cost_micros=request.estimated_cost_micros,
                    ts_us=attempt_billing_ts_us,
                    require_positive_estimate=require_positive_estimate,
                )
            except BudgetExceededError:
                if attempts > 0:
                    self._record_transport_metrics(
                        model=request.model,
                        budget=request.budget,
                        outcome=last_failure_outcome,
                        cost_micros=total_cost,
                        latency_seconds=total_latency,
                    )
                raise

            attempts = attempt + 1
            last_billing_ts_us = attempt_billing_ts_us
            settled = False
            try:
                candidate = self._transport(request)
                if not isinstance(candidate, TransportResponse):
                    raise LLMTransportError("transport must return a TransportResponse")
                response = candidate
                total_cost += response.cost_micros
                total_latency += response.latency_seconds
                self._budget_enforcer.settle_reservation(
                    budget=request.budget,
                    reserved_micros=reserved,
                    actual_cost_micros=response.cost_micros,
                    ts_us=attempt_billing_ts_us,
                )
                settled = True
                break
            except LLMRateLimitError as error:
                total_cost += error.cost_micros
                total_latency += error.latency_seconds
                self._budget_enforcer.settle_reservation(
                    budget=request.budget,
                    reserved_micros=reserved,
                    actual_cost_micros=error.cost_micros,
                    ts_us=attempt_billing_ts_us,
                )
                settled = True
                last_failure_outcome = "rate_limited"
                if attempt < self._retry_policy.max_retries:
                    try:
                        self._budget_enforcer.check_pre_call(
                            budget=request.budget,
                            estimated_cost_micros=request.estimated_cost_micros,
                            ts_us=self._resolve_billing_ts_us(billing_ts_us),
                            require_positive_estimate=require_positive_estimate,
                        )
                    except BudgetExceededError:
                        self._record_transport_metrics(
                            model=request.model,
                            budget=request.budget,
                            outcome="rate_limited",
                            cost_micros=total_cost,
                            latency_seconds=total_latency,
                        )
                        raise
                    delay = self._retry_policy.delay_for_retry(
                        attempt,
                        retry_after_seconds=error.retry_after_seconds,
                    )
                    self._sleep_fn(delay)
                    continue
                self._record_transport_metrics(
                    model=request.model,
                    budget=request.budget,
                    outcome="rate_limited",
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                )
                return LLMCallResult(
                    outcome="rate_limited",
                    signal=None,
                    raw_output=None,
                    cache_key=cache_key,
                    cache_hit=False,
                    attempts=attempts,
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                    error_message=str(error) or "rate limited",
                )
            except LLMTimeoutError as error:
                total_cost += error.cost_micros
                total_latency += error.latency_seconds
                self._budget_enforcer.settle_reservation(
                    budget=request.budget,
                    reserved_micros=reserved,
                    actual_cost_micros=error.cost_micros,
                    ts_us=attempt_billing_ts_us,
                )
                settled = True
                last_failure_outcome = "error"
                if attempt < self._retry_policy.max_retries:
                    try:
                        self._budget_enforcer.check_pre_call(
                            budget=request.budget,
                            estimated_cost_micros=request.estimated_cost_micros,
                            ts_us=self._resolve_billing_ts_us(billing_ts_us),
                            require_positive_estimate=require_positive_estimate,
                        )
                    except BudgetExceededError:
                        self._record_transport_metrics(
                            model=request.model,
                            budget=request.budget,
                            outcome="error",
                            cost_micros=total_cost,
                            latency_seconds=total_latency,
                        )
                        raise
                    delay = self._retry_policy.delay_for_retry(attempt)
                    self._sleep_fn(delay)
                    continue
                self._record_transport_metrics(
                    model=request.model,
                    budget=request.budget,
                    outcome="error",
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                )
                return LLMCallResult(
                    outcome="error",
                    signal=None,
                    raw_output=None,
                    cache_key=cache_key,
                    cache_hit=False,
                    attempts=attempts,
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                    error_message=str(error) or "timeout",
                )
            except LLMTransportError as error:
                total_cost += error.cost_micros
                total_latency += error.latency_seconds
                self._budget_enforcer.settle_reservation(
                    budget=request.budget,
                    reserved_micros=reserved,
                    actual_cost_micros=error.cost_micros,
                    ts_us=attempt_billing_ts_us,
                )
                settled = True
                self._record_transport_metrics(
                    model=request.model,
                    budget=request.budget,
                    outcome="error",
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                )
                return LLMCallResult(
                    outcome="error",
                    signal=None,
                    raw_output=None,
                    cache_key=cache_key,
                    cache_hit=False,
                    attempts=attempts,
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                    error_message=str(error) or "transport error",
                )
            except Exception as error:
                self._budget_enforcer.settle_reservation(
                    budget=request.budget,
                    reserved_micros=reserved,
                    actual_cost_micros=0,
                    ts_us=attempt_billing_ts_us,
                )
                settled = True
                self._record_transport_metrics(
                    model=request.model,
                    budget=request.budget,
                    outcome="error",
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                )
                return LLMCallResult(
                    outcome="error",
                    signal=None,
                    raw_output=None,
                    cache_key=cache_key,
                    cache_hit=False,
                    attempts=attempts,
                    cost_micros=total_cost,
                    latency_seconds=total_latency,
                    error_message=f"{type(error).__name__}: {error}",
                )
            finally:
                if not settled:
                    self._budget_enforcer.release_reservation(
                        reserved_micros=reserved,
                        ts_us=attempt_billing_ts_us,
                    )

        assert response is not None
        assert last_billing_ts_us is not None

        # 4. Strict JSON parse, rationale normalization, asof match, and mandate.
        try:
            signal = parse_signal_json(
                response.raw_output,
                mandate=effective_mandate,
                expected_asof_ts_us=request.asof_ts_us,
            )
        except InvalidSignalJsonError as error:
            self._record_transport_metrics(
                model=request.model,
                budget=request.budget,
                outcome="invalid_json",
                cost_micros=total_cost,
                latency_seconds=total_latency,
            )
            return LLMCallResult(
                outcome="invalid_json",
                signal=None,
                raw_output=response.raw_output,
                cache_key=cache_key,
                cache_hit=False,
                attempts=attempts,
                cost_micros=total_cost,
                latency_seconds=total_latency,
                error_message=str(error),
            )
        except OutOfMandateError as error:
            self._record_transport_metrics(
                model=request.model,
                budget=request.budget,
                outcome="out_of_mandate",
                cost_micros=total_cost,
                latency_seconds=total_latency,
            )
            return LLMCallResult(
                outcome="out_of_mandate",
                signal=None,
                raw_output=response.raw_output,
                cache_key=cache_key,
                cache_hit=False,
                attempts=attempts,
                cost_micros=total_cost,
                latency_seconds=total_latency,
                error_message=str(error),
            )

        # 5. Persist validated response to replay cache (unless bypass_cache=True).
        if not bypass_cache:
            self._cache.put(
                CachedResponse.from_raw(
                    model=request.model,
                    model_version=request.model_version,
                    prompt_hash=request.prompt_hash,
                    input_hash=request.input_hash,
                    schema_version=request.schema_version,
                    raw_output=response.raw_output,
                    recorded_ts_us=last_billing_ts_us,
                    cost_micros=total_cost,
                )
            )

        self._record_transport_metrics(
            model=request.model,
            budget=request.budget,
            outcome="ok",
            cost_micros=total_cost,
            latency_seconds=total_latency,
        )
        return LLMCallResult(
            outcome="ok",
            signal=signal,
            raw_output=response.raw_output,
            cache_key=cache_key,
            cache_hit=False,
            attempts=attempts,
            cost_micros=total_cost,
            latency_seconds=total_latency,
        )
