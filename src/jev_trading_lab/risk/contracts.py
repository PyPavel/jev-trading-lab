"""Strict immutable contracts for signals, quotes, portfolio risk state, and verdicts.

Implements the ADR-2 boundary for Phase 3 (P3-2):

- :class:`Signal` represents a strategy or LLM trading signal **only** — never
  an order or broker call.
- All monetary values, quantities, basis points, and timestamps use strict
  built-in ``int`` arithmetic (``1_000_000`` micros = ``$1.00`` or ``1.0``
  share, ``10_000`` bps = ``100%``; ``type(x) is int``, never ``bool`` or
  ``float``).
- Every contract is deeply immutable (``frozen=True, slots=True``) and
  provides deterministic canonical serialization (``to_canonical`` /
  ``canonical_hash``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import datetime_to_utc_us, validate_utc_us

MICRO: Final[int] = 1_000_000
BPS_SCALE: Final[int] = 10_000
MAX_FUTURE_SKEW_US: Final[int] = 2_000_000
MIN_INT64: Final[int] = -(2**63)
MAX_INT64: Final[int] = 2**63 - 1
MAX_RATIONALE_LENGTH: Final[int] = 2_000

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


def _require_int(
    value: object,
    *,
    name: str,
    minimum: int = MIN_INT64,
    maximum: int = MAX_INT64,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _require_positive_utc_us(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    validated = validate_utc_us(value)
    if validated <= 0:
        raise ValueError(f"{name} must be > 0")
    return validated


def _require_nonempty_str(
    value: object,
    *,
    name: str,
    max_length: int | None = None,
    allow_edge_whitespace: bool = False,
) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} must not contain control characters or NUL bytes")
    if value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    if not allow_edge_whitespace and value != value.strip():
        raise ValueError(f"{name} must not have leading or trailing whitespace")
    if max_length is not None and len(value) > max_length:
        raise ValueError(f"{name} must be at most {max_length} characters")
    return value


def normalize_symbol(value: object, *, name: str = "symbol") -> str:
    """Validate and normalize a ticker symbol to uppercase without spaces."""
    checked = _require_nonempty_str(value, name=name)
    if any(ch.isspace() for ch in checked):
        raise ValueError(f"{name} must not contain whitespace")
    return checked.upper()


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-finite JSON constant is forbidden: {token!r}")


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


class SignalSide(StrEnum):
    """Explicit trading signal direction (ADR-2: signal only, never an order)."""

    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class RiskStatus(StrEnum):
    """Outcome status of deterministic risk evaluation."""

    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    HALTED = "HALTED"


class RiskRejectionReason(StrEnum):
    """Structured rejection/halt reasons for every deterministic risk gate."""

    HALTED_DRAWDOWN = "HALTED_DRAWDOWN"
    DAILY_LOSS_LIMIT = "DAILY_LOSS_LIMIT"
    MAX_POSITION_SIZE = "MAX_POSITION_SIZE"
    MAX_GROSS_EXPOSURE = "MAX_GROSS_EXPOSURE"
    STALE_QUOTE = "STALE_QUOTE"
    MISSING_QUOTE = "MISSING_QUOTE"
    FUTURE_QUOTE = "FUTURE_QUOTE"
    INVALID_QUOTE_PRICE = "INVALID_QUOTE_PRICE"
    QUOTE_SYMBOL_MISMATCH = "QUOTE_SYMBOL_MISMATCH"
    DUPLICATE_SIGNAL = "DUPLICATE_SIGNAL"
    INVALID_SIGNAL = "INVALID_SIGNAL"
    NON_POSITIVE_EQUITY = "NON_POSITIVE_EQUITY"
    ZERO_APPROVED_QUANTITY = "ZERO_APPROVED_QUANTITY"
    SHORT_SELLING_NOT_ALLOWED = "SHORT_SELLING_NOT_ALLOWED"
    RISK_STATE_UNAVAILABLE = "RISK_STATE_UNAVAILABLE"


def _coerce_signal_side(value: object) -> SignalSide:
    if isinstance(value, SignalSide):
        return value
    if type(value) is str:
        try:
            return SignalSide(value)
        except ValueError as error:
            choices = ", ".join(member.value for member in SignalSide)
            raise ValueError(f"side must be one of: {choices}") from error
    raise TypeError("side must be a SignalSide or str")


@dataclass(frozen=True, slots=True)
class Signal:
    """Immutable trading signal emitted by a strategy or LLM adapter (ADR-2).

    A ``Signal`` expresses directional intent and sizing in strict integer
    micros or basis points; it is **not** an order and carries no broker or
    execution semantics.

    Sizing contract:
    - For ``BUY`` and ``SELL`` signals, **exactly one** of
      ``target_notional_micros``, ``quantity_micros``, or
      ``target_weight_bps`` must be set (and ``> 0``).
    - For ``HOLD`` signals, all sizing fields (as well as ``horizon_bars`` and
      ``stop_loss_bps``) must be ``None``.
    """

    symbol: str
    side: SignalSide
    asof_ts_us: int
    strategy_id: str
    signal_id: str
    target_notional_micros: int | None = None
    quantity_micros: int | None = None
    target_weight_bps: int | None = None
    confidence_bps: int | None = None
    horizon_bars: int | None = None
    stop_loss_bps: int | None = None
    rationale: str | None = None

    def __post_init__(self) -> None:
        normalized_symbol = normalize_symbol(self.symbol, name="symbol")
        resolved_side = _coerce_signal_side(self.side)
        validated_asof = _require_positive_utc_us(self.asof_ts_us, name="asof_ts_us")
        _require_nonempty_str(self.strategy_id, name="strategy_id")
        _require_nonempty_str(self.signal_id, name="signal_id")

        if self.target_notional_micros is not None:
            _require_int(
                self.target_notional_micros,
                name="target_notional_micros",
                minimum=1,
            )
        if self.quantity_micros is not None:
            _require_int(
                self.quantity_micros,
                name="quantity_micros",
                minimum=1,
            )
        if self.target_weight_bps is not None:
            _require_int(
                self.target_weight_bps,
                name="target_weight_bps",
                minimum=1,
            )

        sizing_count = sum(
            field is not None
            for field in (
                self.target_notional_micros,
                self.quantity_micros,
                self.target_weight_bps,
            )
        )
        if resolved_side is SignalSide.HOLD:
            if sizing_count != 0:
                raise ValueError("HOLD signal must not specify sizing fields")
        elif sizing_count != 1:
            raise ValueError(
                "BUY/SELL signal must specify exactly one of "
                "target_notional_micros, quantity_micros, or target_weight_bps"
            )

        if self.confidence_bps is not None:
            _require_int(
                self.confidence_bps,
                name="confidence_bps",
                minimum=0,
                maximum=BPS_SCALE,
            )

        if self.horizon_bars is not None:
            if resolved_side is not SignalSide.BUY:
                raise ValueError("only BUY signals may specify horizon_bars")
            _require_int(self.horizon_bars, name="horizon_bars", minimum=1)

        if self.stop_loss_bps is not None:
            if resolved_side is not SignalSide.BUY:
                raise ValueError("only BUY signals may specify stop_loss_bps")
            _require_int(
                self.stop_loss_bps,
                name="stop_loss_bps",
                minimum=1,
                maximum=BPS_SCALE - 1,
            )

        if self.rationale is not None:
            _require_nonempty_str(
                self.rationale,
                name="rationale",
                max_length=MAX_RATIONALE_LENGTH,
            )

        object.__setattr__(self, "symbol", normalized_symbol)
        object.__setattr__(self, "side", resolved_side)
        object.__setattr__(self, "asof_ts_us", validated_asof)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        """Return a deterministic canonical mapping suitable for hashing."""
        return {
            "asof_ts_us": self.asof_ts_us,
            "confidence_bps": self.confidence_bps,
            "horizon_bars": self.horizon_bars,
            "quantity_micros": self.quantity_micros,
            "rationale": self.rationale,
            "side": self.side.value,
            "signal_id": self.signal_id,
            "stop_loss_bps": self.stop_loss_bps,
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
            "target_notional_micros": self.target_notional_micros,
            "target_weight_bps": self.target_weight_bps,
        }

    def canonical_hash(self) -> str:
        """Return the namespace-separated SHA-256 hash of this signal."""
        return canonical_hash("risk_signal", self.to_canonical())

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Signal:
        """Parse and validate a :class:`Signal` from a strict mapping.

        Rejects unknown/extra keys, missing required keys, ``float``, ``bool``,
        naive datetimes, empty strings, and out-of-range values fail-closed.
        """
        if not isinstance(data, Mapping):
            raise TypeError("signal payload must be a mapping")
        keys = set(data.keys())
        for key in keys:
            if type(key) is not str:
                raise TypeError("signal payload keys must be str")
        unknown = keys - _ALL_SIGNAL_FIELDS
        if unknown:
            raise ValueError(f"unknown signal fields: {', '.join(sorted(unknown))}")
        missing = _REQUIRED_SIGNAL_FIELDS - keys
        if missing:
            raise ValueError(
                f"missing required signal fields: {', '.join(sorted(missing))}"
            )
        return cls(
            symbol=data["symbol"],  # type: ignore[arg-type]
            side=data["side"],  # type: ignore[arg-type]
            asof_ts_us=data["asof_ts_us"],  # type: ignore[arg-type]
            strategy_id=data["strategy_id"],  # type: ignore[arg-type]
            signal_id=data["signal_id"],  # type: ignore[arg-type]
            target_notional_micros=data.get("target_notional_micros"),  # type: ignore[arg-type]
            quantity_micros=data.get("quantity_micros"),  # type: ignore[arg-type]
            target_weight_bps=data.get("target_weight_bps"),  # type: ignore[arg-type]
            confidence_bps=data.get("confidence_bps"),  # type: ignore[arg-type]
            horizon_bars=data.get("horizon_bars"),  # type: ignore[arg-type]
            stop_loss_bps=data.get("stop_loss_bps"),  # type: ignore[arg-type]
            rationale=data.get("rationale"),  # type: ignore[arg-type]
        )

    @classmethod
    def from_json(cls, raw: str | bytes | bytearray) -> Signal:
        """Parse and validate a :class:`Signal` from strict UTF-8 JSON.

        Rejects ``NaN``/``Infinity`` constants, duplicate JSON keys, extra
        fields, floats, booleans in numeric fields, and non-object roots.
        """
        if isinstance(raw, (bytes, bytearray)):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError("signal JSON must be valid UTF-8") from error
        elif type(raw) is str:
            text = raw
        else:
            raise TypeError("signal JSON input must be str or bytes")
        try:
            parsed = json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid signal JSON: {error}") from error
        if not isinstance(parsed, dict):
            raise ValueError("signal JSON root must be a JSON object")
        return cls.from_dict(parsed)


def derive_client_order_id(signal: Signal) -> str:
    """Derive a deterministic, idempotent SHA-256 ``client_order_id`` from a signal."""
    if not isinstance(signal, Signal):
        raise TypeError("signal must be a Signal")
    return canonical_hash(
        "risk_client_order_id",
        {
            "asof_ts_us": signal.asof_ts_us,
            "side": signal.side.value,
            "signal_id": signal.signal_id,
            "strategy_id": signal.strategy_id,
            "symbol": signal.symbol,
        },
    )


@dataclass(frozen=True, slots=True)
class QuoteSnapshot:
    """Strict integer-micros quote snapshot for order-time freshness checks (C4).

    ``price_micros`` is validated as a strict signed 64-bit ``int`` (never
    ``float`` or ``bool``). Non-positive prices are representable so the risk
    layer can emit a structured :attr:`RiskRejectionReason.INVALID_QUOTE_PRICE`
    verdict fail-closed.
    """

    symbol: str
    price_micros: int
    quote_ts_us: int
    source: str | None = None

    def __post_init__(self) -> None:
        normalized_symbol = normalize_symbol(self.symbol, name="symbol")
        _require_int(self.price_micros, name="price_micros")
        validated_ts = _require_positive_utc_us(self.quote_ts_us, name="quote_ts_us")
        if self.source is not None:
            _require_nonempty_str(self.source, name="source")
        object.__setattr__(self, "symbol", normalized_symbol)
        object.__setattr__(self, "quote_ts_us", validated_ts)

    @property
    def is_valid_price(self) -> bool:
        """Return whether ``price_micros`` is strictly positive."""
        return self.price_micros > 0

    @classmethod
    def from_datetime(
        cls,
        *,
        symbol: str,
        price_micros: int,
        quote_ts_utc: datetime,
        source: str | None = None,
    ) -> QuoteSnapshot:
        """Construct a :class:`QuoteSnapshot` from a strict UTC-aware ``datetime``."""
        ts_us = datetime_to_utc_us(quote_ts_utc)
        return cls(
            symbol=symbol,
            price_micros=price_micros,
            quote_ts_us=ts_us,
            source=source,
        )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "price_micros": self.price_micros,
            "quote_ts_us": self.quote_ts_us,
            "source": self.source,
            "symbol": self.symbol,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("risk_quote_snapshot", self.to_canonical())


@dataclass(frozen=True, slots=True)
class PortfolioRiskState:
    """Immutable integer-micros portfolio state snapshot for risk evaluation.

    ``positions_notional_micros`` maps each normalized symbol to its signed
    position notional in integer micros (positive for long, negative for short,
    ``0`` for flat). ``gross_exposure_micros`` is derived as the sum of
    absolute position notionals across all symbols.
    """

    equity_micros: int
    peak_equity_micros: int
    day_start_equity_micros: int
    positions_notional_micros: Mapping[str, int] = MappingProxyType({})
    positions_quantity_micros: Mapping[str, int] = MappingProxyType({})

    def __post_init__(self) -> None:
        _require_int(self.equity_micros, name="equity_micros")
        _require_int(self.peak_equity_micros, name="peak_equity_micros")
        _require_int(self.day_start_equity_micros, name="day_start_equity_micros")
        if not isinstance(self.positions_notional_micros, Mapping):
            raise TypeError("positions_notional_micros must be a mapping")
        normalized: dict[str, int] = {}
        for raw_symbol, raw_notional in self.positions_notional_micros.items():
            sym = normalize_symbol(raw_symbol, name="position symbol")
            if sym in normalized:
                raise ValueError(
                    f"duplicate normalized symbol in positions_notional_micros: {sym!r}"
                )
            val = _require_int(raw_notional, name=f"positions_notional_micros[{sym!r}]")
            normalized[sym] = val
        gross = sum(abs(v) for v in normalized.values())
        if gross > MAX_INT64:
            raise ValueError("gross exposure exceeds signed 64-bit integer range")
        ordered = {sym: normalized[sym] for sym in sorted(normalized)}
        object.__setattr__(self, "positions_notional_micros", MappingProxyType(ordered))
        if not isinstance(self.positions_quantity_micros, Mapping):
            raise TypeError("positions_quantity_micros must be a mapping")
        quantities: dict[str, int] = {}
        for raw_symbol, raw_qty in self.positions_quantity_micros.items():
            sym = normalize_symbol(raw_symbol, name="position quantity symbol")
            if sym in quantities:
                raise ValueError(
                    f"duplicate normalized symbol in positions_quantity_micros: {sym!r}"
                )
            qty = _require_int(
                raw_qty,
                name=f"positions_quantity_micros[{sym!r}]",
            )
            quantities[sym] = qty
        ordered_qty = {sym: quantities[sym] for sym in sorted(quantities)}
        object.__setattr__(
            self, "positions_quantity_micros", MappingProxyType(ordered_qty)
        )

    @property
    def gross_exposure_micros(self) -> int:
        """Return current gross exposure across all symbols in integer micros."""
        return sum(abs(v) for v in self.positions_notional_micros.values())

    def position_notional_micros(self, symbol: str) -> int:
        """Return signed position notional in micros for ``symbol`` (``0`` if flat)."""
        return self.positions_notional_micros.get(normalize_symbol(symbol), 0)

    def position_quantity_micros(self, symbol: str) -> int:
        """Return signed held quantity in micro-units for ``symbol`` (``0`` if flat)."""
        return self.positions_quantity_micros.get(normalize_symbol(symbol), 0)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "day_start_equity_micros": self.day_start_equity_micros,
            "equity_micros": self.equity_micros,
            "gross_exposure_micros": self.gross_exposure_micros,
            "peak_equity_micros": self.peak_equity_micros,
            "positions_notional_micros": {
                sym: self.positions_notional_micros[sym]
                for sym in sorted(self.positions_notional_micros)
            },
            "positions_quantity_micros": {
                sym: self.positions_quantity_micros[sym]
                for sym in sorted(self.positions_quantity_micros)
            },
        }

    def canonical_hash(self) -> str:
        return canonical_hash("portfolio_risk_state", self.to_canonical())


@dataclass(frozen=True, slots=True)
class RiskVerdict:
    """Immutable verdict emitted by :class:`DeterministicRiskLayer`."""

    status: RiskStatus
    reasons: tuple[RiskRejectionReason, ...]
    client_order_id: str
    approved_quantity_micros: int
    approved_notional_micros: int
    asof_ts_us: int

    def __post_init__(self) -> None:
        if not isinstance(self.status, RiskStatus):
            raise TypeError("status must be a RiskStatus")
        if type(self.reasons) is not tuple:
            raise TypeError("reasons must be a tuple of RiskRejectionReason")
        seen: set[RiskRejectionReason] = set()
        for reason in self.reasons:
            if not isinstance(reason, RiskRejectionReason):
                raise TypeError("reasons must contain RiskRejectionReason values")
            if reason in seen:
                raise ValueError(f"duplicate reason in RiskVerdict: {reason.value!r}")
            seen.add(reason)
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        qty = _require_int(
            self.approved_quantity_micros,
            name="approved_quantity_micros",
            minimum=0,
        )
        notional = _require_int(
            self.approved_notional_micros,
            name="approved_notional_micros",
            minimum=0,
        )
        validated_asof = _require_positive_utc_us(self.asof_ts_us, name="asof_ts_us")

        if self.status is RiskStatus.APPROVED:
            if self.reasons:
                raise ValueError("APPROVED verdict must have empty reasons")
        else:
            if not self.reasons:
                raise ValueError(
                    f"{self.status.value} verdict must include at least one reason"
                )
            if qty != 0 or notional != 0:
                raise ValueError(
                    f"{self.status.value} verdict must have zero approved "
                    "quantity and notional"
                )
            if (
                self.status is RiskStatus.HALTED
                and RiskRejectionReason.HALTED_DRAWDOWN not in seen
            ):
                raise ValueError(
                    "HALTED verdict must include RiskRejectionReason.HALTED_DRAWDOWN"
                )

        object.__setattr__(self, "asof_ts_us", validated_asof)

    @property
    def approved(self) -> bool:
        """Return ``True`` iff ``status is RiskStatus.APPROVED``."""
        return self.status is RiskStatus.APPROVED

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "approved": self.approved,
            "approved_notional_micros": self.approved_notional_micros,
            "approved_quantity_micros": self.approved_quantity_micros,
            "asof_ts_us": self.asof_ts_us,
            "client_order_id": self.client_order_id,
            "reasons": [reason.value for reason in self.reasons],
            "status": self.status.value,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("risk_verdict", self.to_canonical())
