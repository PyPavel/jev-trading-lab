"""Deterministic integer-micros portfolio ledger core (P2-2a).

All monetary amounts, quantities, rates, and timestamps use strict built-in
``int`` arithmetic (zero ``float`` or ``Decimal`` in ledger state or hashed
events):

- Money: integer micros (``1 USD = 1_000_000``).
- Quantities: integer micro-units (``1 share = 1_000_000``).
- Ratios / bps: integer ppm (``1.0 = 1_000_000``, ``1 bps = 100 ppm``).
- Timestamps: UTC integer microseconds since Unix epoch (``core/time.py``).

Scope is strictly P2-2a core accounting: next-open market fills, adverse
spread/slippage, conservative round-up fees, no shorting / no negative cash,
total-cost basis with half-to-even partial-sell rounding and zero residual on
close, explicit LLM cost tracking, exact net and gross conservation identities,
and canonical-hashable deterministic event logging.

Internal order-selection, pricing, fill-application, and event-emission hooks
are structured so P2-2b (stops, horizon exits, partial fills / participation
cap) and P2-2c (splits, dividends, delisting) extend the core without rewriting
accounting invariants.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import validate_utc_us

MICRO: Final[int] = 1_000_000
MIN_INT64: Final[int] = -(2**63)
MAX_INT64: Final[int] = 2**63 - 1

Side = Literal["BUY", "SELL"]
OrderType = Literal["MKT_NEXT_OPEN"]
Liquidity = Literal["taker", "maker"]
RoundingMode = Literal["ceil"]
LedgerEventType = Literal[
    "ORDER_ACCEPTED",
    "ORDER_REJECTED",
    "FILL",
    "BAR_MARKED",
    "LLM_COST",
]

_VALID_SIDES: Final[frozenset[str]] = frozenset({"BUY", "SELL"})
_VALID_ORDER_TYPES: Final[frozenset[str]] = frozenset({"MKT_NEXT_OPEN"})
_VALID_LIQUIDITIES: Final[frozenset[str]] = frozenset({"taker", "maker"})
_VALID_ROUNDING_MODES: Final[frozenset[str]] = frozenset({"ceil"})
_VALID_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "ORDER_ACCEPTED",
        "ORDER_REJECTED",
        "FILL",
        "BAR_MARKED",
        "LLM_COST",
    }
)


class ConservationError(RuntimeError):
    """Raised when an exact micro-level ledger conservation identity fails."""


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


def _require_bool(value: object, *, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _require_choice(value: object, *, name: str, allowed: frozenset[str]) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{name} must be one of: {choices}")
    return value


def _require_ts(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int timestamp in UTC microseconds")
    return validate_utc_us(value)


def ceil_div(numerator: int, denominator: int) -> int:
    """Return exact ceiling of ``numerator / denominator`` for non-negative integer."""
    if type(numerator) is not int or type(denominator) is not int:
        raise TypeError("ceil_div requires built-in int arguments")
    if numerator < 0:
        raise ValueError("numerator must be non-negative")
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return (numerator + denominator - 1) // denominator


def round_half_to_even(numerator: int, denominator: int) -> int:
    """Return exact half-to-even integer quotient of ``numerator / denominator``."""
    if type(numerator) is not int or type(denominator) is not int:
        raise TypeError("round_half_to_even requires built-in int arguments")
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    sign = -1 if numerator < 0 else 1
    abs_num = -numerator if numerator < 0 else numerator
    quotient, remainder = divmod(abs_num, denominator)
    twice_remainder = remainder * 2
    if twice_remainder > denominator or (
        twice_remainder == denominator and (quotient & 1) == 1
    ):
        quotient += 1
    return sign * quotient


def _notional_micros(qty_units: int, px_micros: int) -> int:
    """Return exact notional value in micros for micro-unit quantity and micro price."""
    value = round_half_to_even(qty_units * px_micros, MICRO)
    return _require_int(value, name="notional_micros", minimum=0, maximum=MAX_INT64)


def _freeze_canonical_value(value: object) -> CanonicalValue:
    if type(value) is int:
        _require_int(value, name="canonical int")
        return value
    if value is None or type(value) is bool or type(value) is str:
        return value
    if type(value) is list or type(value) is tuple:
        return [_freeze_canonical_value(item) for item in value]
    if isinstance(value, Mapping):
        result: dict[str, CanonicalValue] = {}
        for key, item in sorted(value.items()):
            if type(key) is not str:
                raise TypeError("canonical mapping keys must be str")
            result[key] = _freeze_canonical_value(item)
        return result
    raise TypeError(
        "canonical payload values must be None, bool, built-in int, "
        "str, list, or mapping"
    )


def _copy_canonical(value: CanonicalValue) -> CanonicalValue:
    if type(value) is list:
        return [_copy_canonical(item) for item in value]
    if type(value) is dict:
        return {key: _copy_canonical(item) for key, item in value.items()}
    return value


@dataclass(frozen=True, slots=True)
class CostModel:
    """Immutable integer-micros execution cost configuration."""

    cost_model_version: str = "v1"
    commission_per_order_micros: int = 0
    commission_per_unit_micros: int = 0
    commission_bps_ppm: int = 0
    half_spread_bps_ppm: int = 0
    slippage_bps_ppm: int = 0
    impact_coeff_ppm: int = 0
    reg_fee_bps_ppm: int = 0
    rounding: RoundingMode = "ceil"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.cost_model_version, name="cost_model_version")
        _require_int(
            self.commission_per_order_micros,
            name="commission_per_order_micros",
            minimum=0,
        )
        _require_int(
            self.commission_per_unit_micros,
            name="commission_per_unit_micros",
            minimum=0,
        )
        _require_int(self.commission_bps_ppm, name="commission_bps_ppm", minimum=0)
        _require_int(self.half_spread_bps_ppm, name="half_spread_bps_ppm", minimum=0)
        _require_int(self.slippage_bps_ppm, name="slippage_bps_ppm", minimum=0)
        _require_int(self.impact_coeff_ppm, name="impact_coeff_ppm", minimum=0)
        _require_int(self.reg_fee_bps_ppm, name="reg_fee_bps_ppm", minimum=0)
        _require_choice(self.rounding, name="rounding", allowed=_VALID_ROUNDING_MODES)

    @classmethod
    def zero(cls, cost_model_version: str = "zero") -> CostModel:
        """Return a zero-cost frictionless CostModel."""
        return cls(cost_model_version=cost_model_version)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "commission_bps_ppm": self.commission_bps_ppm,
            "commission_per_order_micros": self.commission_per_order_micros,
            "commission_per_unit_micros": self.commission_per_unit_micros,
            "cost_model_version": self.cost_model_version,
            "half_spread_bps_ppm": self.half_spread_bps_ppm,
            "impact_coeff_ppm": self.impact_coeff_ppm,
            "reg_fee_bps_ppm": self.reg_fee_bps_ppm,
            "rounding": self.rounding,
            "slippage_bps_ppm": self.slippage_bps_ppm,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("cost_model", self.to_canonical())


@dataclass(frozen=True, slots=True)
class MarketBar:
    """Immutable OHLCV market bar in strict integer micros and UTC microseconds."""

    instrument_id: str
    bar_ts_open: int
    bar_ts_close: int
    available_ts: int
    open_micros: int
    high_micros: int
    low_micros: int
    close_micros: int
    volume_units: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        bar_open = _require_ts(self.bar_ts_open, name="bar_ts_open")
        bar_close = _require_ts(self.bar_ts_close, name="bar_ts_close")
        avail = _require_ts(self.available_ts, name="available_ts")
        if bar_close < bar_open:
            raise ValueError("bar_ts_close must be >= bar_ts_open")
        if avail < bar_close:
            raise ValueError("available_ts must be >= bar_ts_close")
        op = _require_int(self.open_micros, name="open_micros", minimum=1)
        hi = _require_int(self.high_micros, name="high_micros", minimum=1)
        lo = _require_int(self.low_micros, name="low_micros", minimum=1)
        cl = _require_int(self.close_micros, name="close_micros", minimum=1)
        if not (lo <= op <= hi and lo <= cl <= hi):
            raise ValueError("OHLC prices must satisfy low <= open/close <= high")
        if self.volume_units is not None:
            _require_int(self.volume_units, name="volume_units", minimum=0)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "available_ts": self.available_ts,
            "bar_ts_close": self.bar_ts_close,
            "bar_ts_open": self.bar_ts_open,
            "close_micros": self.close_micros,
            "high_micros": self.high_micros,
            "instrument_id": self.instrument_id,
            "low_micros": self.low_micros,
            "open_micros": self.open_micros,
            "volume_units": self.volume_units,
        }


Bar = MarketBar


@dataclass(frozen=True, slots=True)
class Order:
    """Immutable order enforcing strictly future earliest fill timestamp (T2)."""

    client_order_id: str
    signal_id: str
    instrument_id: str
    side: Side
    qty_units: int
    order_type: OrderType
    created_asof_ts: int
    earliest_fill_bar_ts: int

    def __post_init__(self) -> None:
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.signal_id, name="signal_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_int(self.qty_units, name="qty_units", minimum=1)
        _require_choice(self.order_type, name="order_type", allowed=_VALID_ORDER_TYPES)
        created = _require_ts(self.created_asof_ts, name="created_asof_ts")
        earliest = _require_ts(self.earliest_fill_bar_ts, name="earliest_fill_bar_ts")
        if earliest <= created:
            raise ValueError(
                "earliest_fill_bar_ts must be strictly greater than created_asof_ts"
            )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "client_order_id": self.client_order_id,
            "created_asof_ts": self.created_asof_ts,
            "earliest_fill_bar_ts": self.earliest_fill_bar_ts,
            "instrument_id": self.instrument_id,
            "order_type": self.order_type,
            "qty_units": self.qty_units,
            "side": self.side,
            "signal_id": self.signal_id,
        }


@dataclass(frozen=True, slots=True)
class Fill:
    """Immutable executed fill recording reference price, execution price, and fees."""

    fill_id: str
    client_order_id: str
    instrument_id: str
    side: Side
    bar_ts: int
    qty_units: int
    ref_px_micros: int
    px_micros: int
    notional_micros: int
    commission_micros: int
    reg_fee_micros: int
    slippage_micros: int
    partial: bool = False
    liquidity: Liquidity = "taker"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.fill_id, name="fill_id")
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_ts(self.bar_ts, name="bar_ts")
        qty = _require_int(self.qty_units, name="qty_units", minimum=1)
        ref_px = _require_int(self.ref_px_micros, name="ref_px_micros", minimum=1)
        px = _require_int(self.px_micros, name="px_micros", minimum=0)
        notional = _require_int(self.notional_micros, name="notional_micros", minimum=0)
        _require_int(self.commission_micros, name="commission_micros", minimum=0)
        reg_fee = _require_int(self.reg_fee_micros, name="reg_fee_micros", minimum=0)
        _require_int(self.slippage_micros, name="slippage_micros", minimum=0)
        _require_bool(self.partial, name="partial")
        _require_choice(self.liquidity, name="liquidity", allowed=_VALID_LIQUIDITIES)
        if self.side == "BUY":
            if px < ref_px:
                raise ValueError("BUY fill px_micros must be >= ref_px_micros")
            if reg_fee != 0:
                raise ValueError("BUY fill reg_fee_micros must be 0")
        elif px > ref_px:
            raise ValueError("SELL fill px_micros must be <= ref_px_micros")
        expected_notional = _notional_micros(qty, px)
        if notional != expected_notional:
            raise ValueError(
                "fill notional_micros must equal qty_units * px_micros / 1e6"
            )

    @property
    def total_fee_micros(self) -> int:
        return self.commission_micros + self.reg_fee_micros

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "bar_ts": self.bar_ts,
            "client_order_id": self.client_order_id,
            "commission_micros": self.commission_micros,
            "fill_id": self.fill_id,
            "instrument_id": self.instrument_id,
            "liquidity": self.liquidity,
            "notional_micros": self.notional_micros,
            "partial": self.partial,
            "px_micros": self.px_micros,
            "qty_units": self.qty_units,
            "ref_px_micros": self.ref_px_micros,
            "reg_fee_micros": self.reg_fee_micros,
            "side": self.side,
            "slippage_micros": self.slippage_micros,
        }


@dataclass(frozen=True, slots=True)
class Position:
    """Immutable long-only position with net (total-cost) and gross cost bases."""

    instrument_id: str
    qty_units: int
    cost_basis_micros: int
    gross_cost_basis_micros: int

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        qty = _require_int(self.qty_units, name="qty_units", minimum=0)
        basis = _require_int(
            self.cost_basis_micros, name="cost_basis_micros", minimum=0
        )
        gross_basis = _require_int(
            self.gross_cost_basis_micros,
            name="gross_cost_basis_micros",
            minimum=0,
        )
        if qty == 0 and (basis != 0 or gross_basis != 0):
            raise ValueError("flat position must have zero cost basis")
        if basis < gross_basis:
            raise ValueError("cost_basis_micros must be >= gross_cost_basis_micros")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "cost_basis_micros": self.cost_basis_micros,
            "gross_cost_basis_micros": self.gross_cost_basis_micros,
            "instrument_id": self.instrument_id,
            "qty_units": self.qty_units,
        }


@dataclass(frozen=True, slots=True)
class OrderReject:
    """Immutable record of a rejected order."""

    client_order_id: str
    signal_id: str
    instrument_id: str
    side: Side
    qty_units: int
    asof_ts: int
    reason: str
    detail: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.signal_id, name="signal_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_int(self.qty_units, name="qty_units", minimum=1)
        _require_ts(self.asof_ts, name="asof_ts")
        _require_nonempty_str(self.reason, name="reason")
        _require_str(self.detail, name="detail")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "client_order_id": self.client_order_id,
            "detail": self.detail,
            "instrument_id": self.instrument_id,
            "qty_units": self.qty_units,
            "reason": self.reason,
            "side": self.side,
            "signal_id": self.signal_id,
        }


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    """Immutable append-only ledger event entry."""

    event_seq: int
    event_type: LedgerEventType
    asof_ts: int
    instrument_id: str | None
    payload: Mapping[str, CanonicalValue]

    def __post_init__(self) -> None:
        _require_int(self.event_seq, name="event_seq", minimum=1)
        _require_choice(self.event_type, name="event_type", allowed=_VALID_EVENT_TYPES)
        _require_ts(self.asof_ts, name="asof_ts")
        if self.instrument_id is not None:
            _require_nonempty_str(self.instrument_id, name="instrument_id")
        if not isinstance(self.payload, Mapping):
            raise TypeError("event payload must be a mapping")
        normalized = _freeze_canonical_value(self.payload)
        if type(normalized) is not dict:
            raise TypeError("event payload must be a mapping")
        object.__setattr__(self, "payload", MappingProxyType(normalized))

    def to_canonical(self) -> dict[str, CanonicalValue]:
        payload_copy = _copy_canonical(dict(self.payload))
        return {
            "asof_ts": self.asof_ts,
            "event_seq": self.event_seq,
            "event_type": self.event_type,
            "instrument_id": self.instrument_id,
            "payload": payload_copy,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("ledger_event", self.to_canonical())


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    """Immutable point-in-time snapshot of ledger balances and positions."""

    asof_ts: int | None
    event_seq: int
    initial_cash_micros: int
    cash_micros: int
    positions_value_micros: int
    equity_micros: int
    realized_pnl_micros: int
    unrealized_pnl_micros: int
    gross_realized_pnl_micros: int
    gross_unrealized_pnl_micros: int
    fees_total_micros: int
    slippage_total_micros: int
    llm_cost_total_micros: int
    positions: tuple[Position, ...]
    open_orders: tuple[Order, ...]
    last_mark_micros: Mapping[str, int]

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "cash_micros": self.cash_micros,
            "equity_micros": self.equity_micros,
            "event_seq": self.event_seq,
            "fees_total_micros": self.fees_total_micros,
            "gross_realized_pnl_micros": self.gross_realized_pnl_micros,
            "gross_unrealized_pnl_micros": self.gross_unrealized_pnl_micros,
            "initial_cash_micros": self.initial_cash_micros,
            "last_mark_micros": {
                instrument_id: self.last_mark_micros[instrument_id]
                for instrument_id in sorted(self.last_mark_micros)
            },
            "llm_cost_total_micros": self.llm_cost_total_micros,
            "open_orders": [order.to_canonical() for order in self.open_orders],
            "positions": [position.to_canonical() for position in self.positions],
            "positions_value_micros": self.positions_value_micros,
            "realized_pnl_micros": self.realized_pnl_micros,
            "slippage_total_micros": self.slippage_total_micros,
            "unrealized_pnl_micros": self.unrealized_pnl_micros,
        }

    def state_hash(self) -> str:
        return canonical_hash("ledger_snapshot", self.to_canonical())


@dataclass(frozen=True, slots=True)
class BarResult:
    """Deterministic outcome of processing one market bar."""

    bar: MarketBar
    asof_ts: int
    fills: tuple[Fill, ...]
    rejects: tuple[OrderReject, ...]


class PortfolioLedger:
    """Persistent integer-micros portfolio ledger enforcing T2, T5, and T6."""

    def __init__(
        self,
        initial_cash_micros: int,
        cost_model: CostModel | None = None,
    ) -> None:
        initial_cash = _require_int(
            initial_cash_micros, name="initial_cash_micros", minimum=0
        )
        if cost_model is None:
            resolved_cost_model = CostModel.zero()
        elif isinstance(cost_model, CostModel):
            resolved_cost_model = cost_model
        else:
            raise TypeError("cost_model must be a CostModel or None")

        self._initial_cash_micros: int = initial_cash
        self._cost_model: CostModel = resolved_cost_model
        self._cash_micros: int = initial_cash
        self._positions: dict[str, Position] = {}
        self._realized_pnl_micros: int = 0
        self._gross_realized_pnl_micros: int = 0
        self._fees_total_micros: int = 0
        self._slippage_total_micros: int = 0
        self._llm_cost_total_micros: int = 0
        self._open_orders: list[Order] = []
        self._seen_order_ids: set[str] = set()
        self._last_mark_micros: dict[str, int] = {}
        self._last_bar_ts_open: dict[str, int] = {}
        self._last_bar_ts_close: dict[str, int] = {}
        self._asof_ts: int | None = None
        self._event_seq: int = 0
        self._events: list[LedgerEvent] = []
        self._fills: list[Fill] = []
        self._rejects: list[OrderReject] = []

    @property
    def initial_cash_micros(self) -> int:
        return self._initial_cash_micros

    @property
    def cost_model(self) -> CostModel:
        return self._cost_model

    @property
    def cash_micros(self) -> int:
        return self._cash_micros

    @property
    def positions(self) -> Mapping[str, Position]:
        return MappingProxyType(
            {
                instrument_id: self._positions[instrument_id]
                for instrument_id in sorted(self._positions)
            }
        )

    @property
    def realized_pnl_micros(self) -> int:
        return self._realized_pnl_micros

    @property
    def gross_realized_pnl_micros(self) -> int:
        return self._gross_realized_pnl_micros

    @property
    def positions_value_micros(self) -> int:
        total = 0
        for instrument_id in sorted(self._positions):
            position = self._positions[instrument_id]
            mark_px = self._last_mark_micros[instrument_id]
            total += _notional_micros(position.qty_units, mark_px)
        return _require_int(total, name="positions_value_micros", minimum=0)

    @property
    def equity_micros(self) -> int:
        return _require_int(
            self._cash_micros + self.positions_value_micros,
            name="equity_micros",
        )

    @property
    def unrealized_pnl_micros(self) -> int:
        total = 0
        for instrument_id in sorted(self._positions):
            position = self._positions[instrument_id]
            mark_px = self._last_mark_micros[instrument_id]
            total += (
                _notional_micros(position.qty_units, mark_px)
                - position.cost_basis_micros
            )
        return _require_int(total, name="unrealized_pnl_micros")

    @property
    def gross_unrealized_pnl_micros(self) -> int:
        total = 0
        for instrument_id in sorted(self._positions):
            position = self._positions[instrument_id]
            mark_px = self._last_mark_micros[instrument_id]
            total += (
                _notional_micros(position.qty_units, mark_px)
                - position.gross_cost_basis_micros
            )
        return _require_int(total, name="gross_unrealized_pnl_micros")

    @property
    def fees_total_micros(self) -> int:
        return self._fees_total_micros

    @property
    def slippage_total_micros(self) -> int:
        return self._slippage_total_micros

    @property
    def llm_cost_total_micros(self) -> int:
        return self._llm_cost_total_micros

    @property
    def open_orders(self) -> tuple[Order, ...]:
        return tuple(self._open_orders)

    @property
    def last_mark_micros(self) -> Mapping[str, int]:
        return MappingProxyType(
            {
                instrument_id: self._last_mark_micros[instrument_id]
                for instrument_id in sorted(self._last_mark_micros)
            }
        )

    @property
    def asof_ts(self) -> int | None:
        return self._asof_ts

    @property
    def event_seq(self) -> int:
        return self._event_seq

    @property
    def events(self) -> tuple[LedgerEvent, ...]:
        return tuple(self._events)

    @property
    def fills(self) -> tuple[Fill, ...]:
        return tuple(self._fills)

    @property
    def rejects(self) -> tuple[OrderReject, ...]:
        return tuple(self._rejects)

    def get_position(self, instrument_id: str) -> Position:
        """Return the open Position for ``instrument_id`` or a zero flat Position."""
        _require_nonempty_str(instrument_id, name="instrument_id")
        existing = self._positions.get(instrument_id)
        if existing is not None:
            return existing
        return Position(
            instrument_id=instrument_id,
            qty_units=0,
            cost_basis_micros=0,
            gross_cost_basis_micros=0,
        )

    def submit_order(self, order: Order) -> LedgerEvent:
        """Accept a pending order for future execution (strictly next-bar open)."""
        if not isinstance(order, Order):
            raise TypeError("order must be an Order instance")
        if self._asof_ts is not None and order.created_asof_ts < self._asof_ts:
            raise ValueError(
                "order created_asof_ts cannot move backwards relative to ledger asof_ts"
            )
        if order.client_order_id in self._seen_order_ids:
            raise ValueError(f"duplicate client_order_id: {order.client_order_id}")
        prev_open = self._last_bar_ts_open.get(order.instrument_id)
        if prev_open is not None and order.earliest_fill_bar_ts <= prev_open:
            raise ValueError(
                "order earliest_fill_bar_ts must be after the latest processed bar open"
            )
        self._asof_ts = order.created_asof_ts
        self._seen_order_ids.add(order.client_order_id)
        self._open_orders.append(order)
        return self._append_event(
            event_type="ORDER_ACCEPTED",
            asof_ts=order.created_asof_ts,
            instrument_id=order.instrument_id,
            payload=order.to_canonical(),
        )

    def on_bar(self, bar: MarketBar, *, asof_ts: int | None = None) -> BarResult:
        """Process one bar: execute eligible next-open orders, mark, verify T6."""
        effective_asof_ts = self._validate_bar_arrival(bar, asof_ts=asof_ts)
        self._asof_ts = effective_asof_ts
        self._last_bar_ts_open[bar.instrument_id] = bar.bar_ts_open
        self._last_bar_ts_close[bar.instrument_id] = bar.bar_ts_close
        self._last_mark_micros[bar.instrument_id] = bar.open_micros

        eligible = self._select_fill_orders(bar)
        fills: list[Fill] = []
        rejects: list[OrderReject] = []
        if eligible:
            eligible_ids = {order.client_order_id for order in eligible}
            self._open_orders = [
                order
                for order in self._open_orders
                if order.client_order_id not in eligible_ids
            ]
            for order in eligible:
                outcome = self._apply_fill(
                    order,
                    bar,
                    ref_px_micros=bar.open_micros,
                    fill_qty_units=order.qty_units,
                    partial=False,
                    liquidity="taker",
                )
                if isinstance(outcome, Fill):
                    fills.append(outcome)
                else:
                    rejects.append(outcome)

        self._last_mark_micros[bar.instrument_id] = bar.close_micros
        self._append_event(
            event_type="BAR_MARKED",
            asof_ts=effective_asof_ts,
            instrument_id=bar.instrument_id,
            payload={
                "bar_ts_close": bar.bar_ts_close,
                "bar_ts_open": bar.bar_ts_open,
                "close_micros": bar.close_micros,
                "open_micros": bar.open_micros,
            },
        )
        self.check_conservation()
        return BarResult(
            bar=bar,
            asof_ts=effective_asof_ts,
            fills=tuple(fills),
            rejects=tuple(rejects),
        )

    def process_bars(
        self,
        bars: Sequence[MarketBar],
        *,
        asof_ts: int | None = None,
    ) -> tuple[BarResult, ...]:
        """Process a bar batch deterministically in sorted ``instrument_id`` order."""
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
            raise TypeError("bars must be a sequence of MarketBar")
        seen_instruments: set[str] = set()
        validated_pairs: list[tuple[MarketBar, int]] = []
        for bar in bars:
            effective_asof_ts = self._validate_bar_arrival(bar, asof_ts=asof_ts)
            if bar.instrument_id in seen_instruments:
                raise ValueError(
                    f"duplicate instrument_id in bar batch: {bar.instrument_id}"
                )
            seen_instruments.add(bar.instrument_id)
            validated_pairs.append((bar, effective_asof_ts))

        validated_pairs.sort(key=lambda pair: pair[0].instrument_id)
        if asof_ts is None:
            for index in range(1, len(validated_pairs)):
                if validated_pairs[index][1] < validated_pairs[index - 1][1]:
                    raise ValueError(
                        "sorted bar batch has decreasing available_ts; "
                        "pass explicit asof_ts"
                    )

        results: list[BarResult] = []
        for bar, effective_asof_ts in validated_pairs:
            results.append(self.on_bar(bar, asof_ts=effective_asof_ts))
        return tuple(results)

    def record_llm_cost(
        self,
        cost_micros: int,
        asof_ts: int,
        *,
        model: str = "",
        detail: str = "",
    ) -> LedgerEvent:
        """Record an explicit LLM cost line item (deducts cash, never a trade)."""
        cost = _require_int(cost_micros, name="cost_micros", minimum=0)
        ts = _require_ts(asof_ts, name="asof_ts")
        _require_str(model, name="model")
        _require_str(detail, name="detail")
        if self._asof_ts is not None and ts < self._asof_ts:
            raise ValueError(
                "llm cost asof_ts cannot move backwards relative to ledger asof_ts"
            )
        new_cash = _require_int(self._cash_micros - cost, name="cash_micros")
        new_llm_total = _require_int(
            self._llm_cost_total_micros + cost,
            name="llm_cost_total_micros",
            minimum=0,
        )
        self._asof_ts = ts
        self._cash_micros = new_cash
        self._llm_cost_total_micros = new_llm_total
        event = self._append_event(
            event_type="LLM_COST",
            asof_ts=ts,
            instrument_id=None,
            payload={
                "cost_micros": cost,
                "detail": detail,
                "model": model,
            },
        )
        self.check_conservation()
        return event

    def snapshot(self) -> LedgerSnapshot:
        """Return an immutable, canonically ordered point-in-time snapshot."""
        positions_sorted = tuple(
            self._positions[instrument_id] for instrument_id in sorted(self._positions)
        )
        positions_value = 0
        unrealized_net = 0
        unrealized_gross = 0
        for position in positions_sorted:
            mark_px = self._last_mark_micros[position.instrument_id]
            mark_val = _notional_micros(position.qty_units, mark_px)
            positions_value += mark_val
            unrealized_net += mark_val - position.cost_basis_micros
            unrealized_gross += mark_val - position.gross_cost_basis_micros
        positions_value = _require_int(
            positions_value, name="positions_value_micros", minimum=0
        )
        equity = _require_int(self._cash_micros + positions_value, name="equity_micros")
        unrealized_net = _require_int(unrealized_net, name="unrealized_pnl_micros")
        unrealized_gross = _require_int(
            unrealized_gross, name="gross_unrealized_pnl_micros"
        )
        marks_sorted = MappingProxyType(
            {
                instrument_id: self._last_mark_micros[instrument_id]
                for instrument_id in sorted(self._last_mark_micros)
            }
        )
        return LedgerSnapshot(
            asof_ts=self._asof_ts,
            event_seq=self._event_seq,
            initial_cash_micros=self._initial_cash_micros,
            cash_micros=self._cash_micros,
            positions_value_micros=positions_value,
            equity_micros=equity,
            realized_pnl_micros=self._realized_pnl_micros,
            unrealized_pnl_micros=unrealized_net,
            gross_realized_pnl_micros=self._gross_realized_pnl_micros,
            gross_unrealized_pnl_micros=unrealized_gross,
            fees_total_micros=self._fees_total_micros,
            slippage_total_micros=self._slippage_total_micros,
            llm_cost_total_micros=self._llm_cost_total_micros,
            positions=positions_sorted,
            open_orders=tuple(self._open_orders),
            last_mark_micros=marks_sorted,
        )

    def check_conservation(self) -> LedgerSnapshot:
        """Assert both exact net and gross conservation identities (0 tolerance)."""
        snap = self.snapshot()
        lhs = snap.cash_micros + snap.positions_value_micros - snap.initial_cash_micros
        rhs_net = (
            snap.realized_pnl_micros
            + snap.unrealized_pnl_micros
            - snap.llm_cost_total_micros
        )
        if lhs != rhs_net:
            raise ConservationError(
                f"net conservation violated: lhs={lhs} != rhs_net={rhs_net}"
            )
        rhs_gross = (
            snap.gross_realized_pnl_micros
            + snap.gross_unrealized_pnl_micros
            - snap.fees_total_micros
            - snap.llm_cost_total_micros
        )
        if lhs != rhs_gross:
            raise ConservationError(
                f"gross conservation violated: lhs={lhs} != rhs_gross={rhs_gross}"
            )
        return snap

    def events_hash(self) -> str:
        """Return canonical SHA-256 hash over the entire ordered event log."""
        return canonical_hash(
            "ledger_events", [event.to_canonical() for event in self._events]
        )

    def state_hash(self) -> str:
        """Return canonical SHA-256 hash over snapshot, config, and event log."""
        return canonical_hash(
            "ledger_state",
            {
                "cost_model": self._cost_model.to_canonical(),
                "events": [event.to_canonical() for event in self._events],
                "snapshot": self.snapshot().to_canonical(),
            },
        )

    def _validate_bar_arrival(self, bar: MarketBar, *, asof_ts: int | None) -> int:
        if not isinstance(bar, MarketBar):
            raise TypeError("bar must be a MarketBar instance")
        effective_asof_ts = (
            bar.available_ts
            if asof_ts is None
            else _require_ts(asof_ts, name="asof_ts")
        )
        if bar.available_ts > effective_asof_ts:
            raise ValueError("future bar rejected: bar.available_ts exceeds asof_ts")
        if self._asof_ts is not None and effective_asof_ts < self._asof_ts:
            raise ValueError("asof_ts must be monotonically non-decreasing across bars")
        prev_open = self._last_bar_ts_open.get(bar.instrument_id)
        if prev_open is not None and bar.bar_ts_open <= prev_open:
            raise ValueError(
                f"out-of-order or duplicate bar_ts_open for {bar.instrument_id}"
            )
        prev_close = self._last_bar_ts_close.get(bar.instrument_id)
        if prev_close is not None and bar.bar_ts_close < prev_close:
            raise ValueError(f"out-of-order bar_ts_close for {bar.instrument_id}")
        return effective_asof_ts

    def _select_fill_orders(self, bar: MarketBar) -> tuple[Order, ...]:
        """Select pending orders eligible to fill on ``bar`` (P2-2b extension hook)."""
        return tuple(
            order
            for order in self._open_orders
            if order.instrument_id == bar.instrument_id
            and order.order_type == "MKT_NEXT_OPEN"
            and bar.bar_ts_open >= order.earliest_fill_bar_ts
            and bar.bar_ts_open > order.created_asof_ts
        )

    def _compute_fill_price(
        self,
        side: Side,
        ref_px_micros: int,
        qty_units: int,
        bar: MarketBar,
    ) -> int | None:
        """Apply conservative adverse spread + slippage (P2-2b extension hook)."""
        del qty_units, bar
        adverse_ppm = (
            self._cost_model.half_spread_bps_ppm + self._cost_model.slippage_bps_ppm
        )
        adverse_cost_per_unit = ceil_div(ref_px_micros * adverse_ppm, MICRO)
        if side == "BUY":
            return _require_int(
                ref_px_micros + adverse_cost_per_unit,
                name="px_micros",
                minimum=1,
            )
        px = ref_px_micros - adverse_cost_per_unit
        if px < 0:
            return None
        return _require_int(px, name="px_micros", minimum=0)

    def _compute_fees(
        self,
        side: Side,
        qty_units: int,
        notional_micros: int,
    ) -> tuple[int, int]:
        """Compute conservative round-up ``(commission_micros, reg_fee_micros)``."""
        commission_numerator = (
            self._cost_model.commission_per_order_micros * MICRO
            + self._cost_model.commission_per_unit_micros * qty_units
            + self._cost_model.commission_bps_ppm * notional_micros
        )
        commission_micros = _require_int(
            ceil_div(commission_numerator, MICRO),
            name="commission_micros",
            minimum=0,
        )
        if side == "SELL":
            reg_fee_micros = _require_int(
                ceil_div(
                    self._cost_model.reg_fee_bps_ppm * notional_micros,
                    MICRO,
                ),
                name="reg_fee_micros",
                minimum=0,
            )
        else:
            reg_fee_micros = 0
        return commission_micros, reg_fee_micros

    def _apply_fill(
        self,
        order: Order,
        bar: MarketBar,
        *,
        ref_px_micros: int,
        fill_qty_units: int,
        partial: bool = False,
        liquidity: Liquidity = "taker",
    ) -> Fill | OrderReject:
        """Execute one order against cash/positions or reject fail-closed."""
        px_micros = self._compute_fill_price(
            order.side, ref_px_micros, fill_qty_units, bar
        )
        if px_micros is None:
            return self._record_reject(
                order,
                asof_ts=bar.bar_ts_open,
                reason="invalid_fill_price",
                detail="adverse spread and slippage produced negative sell price",
            )

        notional_micros = _notional_micros(fill_qty_units, px_micros)
        ref_notional_micros = _notional_micros(fill_qty_units, ref_px_micros)
        commission_micros, reg_fee_micros = self._compute_fees(
            order.side, fill_qty_units, notional_micros
        )
        total_fee_micros = _require_int(
            commission_micros + reg_fee_micros,
            name="total_fee_micros",
            minimum=0,
        )

        if order.side == "BUY":
            slippage_micros = _require_int(
                notional_micros - ref_notional_micros,
                name="slippage_micros",
                minimum=0,
            )
            total_debit = notional_micros + total_fee_micros
            if total_debit > self._cash_micros:
                return self._record_reject(
                    order,
                    asof_ts=bar.bar_ts_open,
                    reason="insufficient_cash",
                    detail=(f"required={total_debit} available={self._cash_micros}"),
                )
            new_cash = _require_int(
                self._cash_micros - total_debit,
                name="cash_micros",
                minimum=0,
            )
            existing = self.get_position(order.instrument_id)
            new_qty = _require_int(
                existing.qty_units + fill_qty_units,
                name="qty_units",
                minimum=1,
            )
            new_basis = _require_int(
                existing.cost_basis_micros + total_debit,
                name="cost_basis_micros",
                minimum=0,
            )
            new_gross_basis = _require_int(
                existing.gross_cost_basis_micros + notional_micros,
                name="gross_cost_basis_micros",
                minimum=0,
            )
            new_fees = _require_int(
                self._fees_total_micros + total_fee_micros,
                name="fees_total_micros",
                minimum=0,
            )
            new_slippage = _require_int(
                self._slippage_total_micros + slippage_micros,
                name="slippage_total_micros",
                minimum=0,
            )

            self._cash_micros = new_cash
            self._positions[order.instrument_id] = Position(
                instrument_id=order.instrument_id,
                qty_units=new_qty,
                cost_basis_micros=new_basis,
                gross_cost_basis_micros=new_gross_basis,
            )
            self._fees_total_micros = new_fees
            self._slippage_total_micros = new_slippage
        else:
            slippage_micros = _require_int(
                ref_notional_micros - notional_micros,
                name="slippage_micros",
                minimum=0,
            )
            existing = self.get_position(order.instrument_id)
            if fill_qty_units > existing.qty_units:
                return self._record_reject(
                    order,
                    asof_ts=bar.bar_ts_open,
                    reason="insufficient_position",
                    detail=(f"requested={fill_qty_units} held={existing.qty_units}"),
                )
            net_cash_delta = notional_micros - total_fee_micros
            if net_cash_delta < 0 and self._cash_micros + net_cash_delta < 0:
                return self._record_reject(
                    order,
                    asof_ts=bar.bar_ts_open,
                    reason="insufficient_cash",
                    detail=(
                        f"exit_fees={total_fee_micros} "
                        f"proceeds={notional_micros} "
                        f"cash={self._cash_micros}"
                    ),
                )
            if fill_qty_units == existing.qty_units:
                removed_basis = existing.cost_basis_micros
                removed_gross_basis = existing.gross_cost_basis_micros
                remaining_qty = 0
                remaining_basis = 0
                remaining_gross_basis = 0
            else:
                removed_basis = round_half_to_even(
                    existing.cost_basis_micros * fill_qty_units,
                    existing.qty_units,
                )
                removed_gross_basis = round_half_to_even(
                    existing.gross_cost_basis_micros * fill_qty_units,
                    existing.qty_units,
                )
                remaining_qty = existing.qty_units - fill_qty_units
                remaining_basis = existing.cost_basis_micros - removed_basis
                remaining_gross_basis = (
                    existing.gross_cost_basis_micros - removed_gross_basis
                )

            new_cash = _require_int(
                self._cash_micros + net_cash_delta, name="cash_micros"
            )
            realized_delta = notional_micros - removed_basis - total_fee_micros
            gross_realized_delta = notional_micros - removed_gross_basis
            new_realized = _require_int(
                self._realized_pnl_micros + realized_delta,
                name="realized_pnl_micros",
            )
            new_gross_realized = _require_int(
                self._gross_realized_pnl_micros + gross_realized_delta,
                name="gross_realized_pnl_micros",
            )
            new_fees = _require_int(
                self._fees_total_micros + total_fee_micros,
                name="fees_total_micros",
                minimum=0,
            )
            new_slippage = _require_int(
                self._slippage_total_micros + slippage_micros,
                name="slippage_total_micros",
                minimum=0,
            )

            self._cash_micros = new_cash
            self._realized_pnl_micros = new_realized
            self._gross_realized_pnl_micros = new_gross_realized
            self._fees_total_micros = new_fees
            self._slippage_total_micros = new_slippage
            if remaining_qty == 0:
                self._positions.pop(order.instrument_id, None)
            else:
                self._positions[order.instrument_id] = Position(
                    instrument_id=order.instrument_id,
                    qty_units=remaining_qty,
                    cost_basis_micros=remaining_basis,
                    gross_cost_basis_micros=remaining_gross_basis,
                )

        next_seq = self._event_seq + 1
        fill_digest = canonical_hash(
            "ledger_fill",
            {
                "bar_ts": bar.bar_ts_open,
                "client_order_id": order.client_order_id,
                "event_seq": next_seq,
                "instrument_id": order.instrument_id,
                "px_micros": px_micros,
                "qty_units": fill_qty_units,
                "side": order.side,
            },
        )
        fill = Fill(
            fill_id=f"fill-{fill_digest[:16]}",
            client_order_id=order.client_order_id,
            instrument_id=order.instrument_id,
            side=order.side,
            bar_ts=bar.bar_ts_open,
            qty_units=fill_qty_units,
            ref_px_micros=ref_px_micros,
            px_micros=px_micros,
            notional_micros=notional_micros,
            commission_micros=commission_micros,
            reg_fee_micros=reg_fee_micros,
            slippage_micros=slippage_micros,
            partial=partial,
            liquidity=liquidity,
        )
        self._fills.append(fill)
        self._append_event(
            event_type="FILL",
            asof_ts=bar.bar_ts_open,
            instrument_id=order.instrument_id,
            payload=fill.to_canonical(),
        )
        return fill

    def _record_reject(
        self,
        order: Order,
        *,
        asof_ts: int,
        reason: str,
        detail: str,
    ) -> OrderReject:
        reject = OrderReject(
            client_order_id=order.client_order_id,
            signal_id=order.signal_id,
            instrument_id=order.instrument_id,
            side=order.side,
            qty_units=order.qty_units,
            asof_ts=asof_ts,
            reason=reason,
            detail=detail,
        )
        self._rejects.append(reject)
        self._append_event(
            event_type="ORDER_REJECTED",
            asof_ts=asof_ts,
            instrument_id=order.instrument_id,
            payload=reject.to_canonical(),
        )
        return reject

    def _append_event(
        self,
        *,
        event_type: LedgerEventType,
        asof_ts: int,
        instrument_id: str | None,
        payload: Mapping[str, CanonicalValue],
    ) -> LedgerEvent:
        self._event_seq += 1
        event = LedgerEvent(
            event_seq=self._event_seq,
            event_type=event_type,
            asof_ts=asof_ts,
            instrument_id=instrument_id,
            payload=payload,
        )
        self._events.append(event)
        return event
