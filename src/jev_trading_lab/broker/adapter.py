"""Broker-neutral paper trading contracts with integer-micros quantities.

All prices and quantities are strict built-in ``int`` micros
(``1_000_000`` = ``$1.00`` or ``1.0`` share). Broker decimal strings are
parsed exactly; ``float`` values are rejected.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from enum import StrEnum
from typing import Final, Protocol

MICRO: Final[int] = 1_000_000
MIN_INT64: Final[int] = -(2**63)
MAX_INT64: Final[int] = 2**63 - 1
MAX_CLIENT_ORDER_ID_LENGTH: Final[int] = 128
MAX_SYMBOL_LENGTH: Final[int] = 16
MAX_DECIMAL_CHARS: Final[int] = 64


class OrderSide(StrEnum):
    """Order direction accepted by :class:`BrokerAdapter`."""

    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    """Supported paper order types."""

    MARKET = "MARKET"
    LIMIT = "LIMIT"


class TimeInForce(StrEnum):
    """Supported paper time-in-force values."""

    DAY = "DAY"
    GTC = "GTC"


class BrokerOrderStatus(StrEnum):
    """Normalized broker order lifecycle status."""

    NEW = "NEW"
    ACCEPTED = "ACCEPTED"
    PENDING = "PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"
    REPLACED = "REPLACED"
    UNKNOWN = "UNKNOWN"


class BrokerRejectReason(StrEnum):
    """Mapped broker reject / error reasons. Never includes secret material."""

    INSUFFICIENT_BUYING_POWER = "INSUFFICIENT_BUYING_POWER"
    INVALID_ORDER = "INVALID_ORDER"
    DUPLICATE_CLIENT_ORDER_ID = "DUPLICATE_CLIENT_ORDER_ID"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    RATE_LIMITED = "RATE_LIMITED"
    BROKER_UNAVAILABLE = "BROKER_UNAVAILABLE"
    MARKET_CLOSED = "MARKET_CLOSED"
    UNKNOWN = "UNKNOWN"


def require_int(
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


def require_nonempty_str(
    value: object,
    *,
    name: str,
    max_length: int | None = None,
) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} must not contain control characters or NUL bytes")
    if value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{name} must not have leading or trailing whitespace")
    if max_length is not None and len(value) > max_length:
        raise ValueError(f"{name} must be at most {max_length} characters")
    return value


def normalize_symbol(value: object, *, name: str = "symbol") -> str:
    checked = require_nonempty_str(value, name=name, max_length=MAX_SYMBOL_LENGTH)
    if any(ch.isspace() for ch in checked):
        raise ValueError(f"{name} must not contain whitespace")
    return checked.upper()


def _parse_decimal_string(value: object, *, name: str) -> Decimal:
    if type(value) is not str:
        raise TypeError(f"{name} must be a decimal string")
    if value == "" or value != value.strip() or len(value) > MAX_DECIMAL_CHARS:
        raise ValueError(f"{name} is not a valid decimal string")
    if "e" in value.casefold() or "_" in value:
        raise ValueError(f"{name} is not a valid decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{name} is not a valid decimal string") from error
    if not parsed.is_finite():
        raise ValueError(f"{name} must be finite")
    return parsed


def _fractional_digit_count(value: str) -> int:
    if "." not in value:
        return 0
    return len(value.split(".", 1)[1])


def parse_decimal_string_to_micros(
    value: object,
    *,
    name: str,
    allow_negative: bool = False,
) -> int:
    """Parse a broker decimal string into exact integer micros.

    Rejects ``float``, ``bool``, non-string JSON numbers, scientific notation
    that cannot be represented exactly at micro scale, and extra fractional
    digits beyond 6 that are not trailing zeros.
    """
    parsed = _parse_decimal_string(value, name=name)
    scaled = parsed * MICRO
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{name} is not an exact integer micro quantity")
    micros = int(scaled)
    if not allow_negative and micros < 0:
        raise ValueError(f"{name} must be non-negative")
    return require_int(micros, name=name)


def parse_quantity_string_to_micros(
    value: object,
    *,
    name: str,
    allow_negative: bool = False,
) -> int:
    """Parse a share quantity. More than 6 decimal places is fail-closed."""
    if type(value) is str and _fractional_digit_count(value) > 6:
        raise ValueError(f"{name} exceeds micro quantity precision")
    return parse_decimal_string_to_micros(
        value, name=name, allow_negative=allow_negative
    )


def parse_price_string_to_micros(
    value: object,
    *,
    name: str,
    allow_negative: bool = False,
) -> int:
    """Parse a price, rounding sub-micro fractions with ROUND_HALF_EVEN."""
    parsed = _parse_decimal_string(value, name=name)
    scaled = parsed * MICRO
    micros = int(scaled.to_integral_value(rounding=ROUND_HALF_EVEN))
    if not allow_negative and micros < 0:
        raise ValueError(f"{name} must be non-negative")
    return require_int(micros, name=name)


def micros_to_decimal_string(micros: int) -> str:
    """Render integer micros as a canonical decimal string without floats."""
    value = require_int(micros, name="micros")
    sign = "-" if value < 0 else ""
    whole, frac = divmod(abs(value), MICRO)
    if frac == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac:06d}".rstrip("0")


def _coerce_side(value: object) -> OrderSide:
    if isinstance(value, OrderSide):
        return value
    if type(value) is str:
        try:
            return OrderSide(value)
        except ValueError as error:
            raise ValueError("side must be BUY or SELL") from error
    raise TypeError("side must be an OrderSide or str")


def _coerce_order_type(value: object) -> OrderType:
    if isinstance(value, OrderType):
        return value
    if type(value) is str:
        try:
            return OrderType(value)
        except ValueError as error:
            raise ValueError("order_type must be MARKET or LIMIT") from error
    raise TypeError("order_type must be an OrderType or str")


def _coerce_tif(value: object) -> TimeInForce:
    if isinstance(value, TimeInForce):
        return value
    if type(value) is str:
        try:
            return TimeInForce(value)
        except ValueError as error:
            raise ValueError("time_in_force must be DAY or GTC") from error
    raise TypeError("time_in_force must be a TimeInForce or str")


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """Immutable paper order request. ``client_order_id`` is the idempotency key."""

    client_order_id: str
    symbol: str
    side: OrderSide
    quantity_micros: int
    order_type: OrderType = OrderType.MARKET
    limit_price_micros: int | None = None
    time_in_force: TimeInForce = TimeInForce.DAY

    def __post_init__(self) -> None:
        client_order_id = require_nonempty_str(
            self.client_order_id,
            name="client_order_id",
            max_length=MAX_CLIENT_ORDER_ID_LENGTH,
        )
        symbol = normalize_symbol(self.symbol)
        side = _coerce_side(self.side)
        quantity = require_int(self.quantity_micros, name="quantity_micros", minimum=1)
        order_type = _coerce_order_type(self.order_type)
        time_in_force = _coerce_tif(self.time_in_force)
        limit_price = self.limit_price_micros
        if order_type is OrderType.LIMIT:
            if limit_price is None:
                raise ValueError("LIMIT orders require limit_price_micros")
            require_int(limit_price, name="limit_price_micros", minimum=1)
        elif limit_price is not None:
            raise ValueError("MARKET orders must not specify limit_price_micros")
        object.__setattr__(self, "client_order_id", client_order_id)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "quantity_micros", quantity)
        object.__setattr__(self, "order_type", order_type)
        object.__setattr__(self, "time_in_force", time_in_force)


@dataclass(frozen=True, slots=True)
class Fill:
    """One partial or complete fill in integer micros."""

    quantity_micros: int
    price_micros: int

    def __post_init__(self) -> None:
        require_int(self.quantity_micros, name="quantity_micros", minimum=1)
        require_int(self.price_micros, name="price_micros", minimum=1)


@dataclass(frozen=True, slots=True)
class BrokerOrder:
    """Immutable broker order snapshot with fill progress in integer micros."""

    broker_order_id: str
    client_order_id: str
    symbol: str
    side: OrderSide
    status: BrokerOrderStatus
    quantity_micros: int
    filled_quantity_micros: int
    avg_fill_price_micros: int | None
    fills: tuple[Fill, ...] = ()
    reject_reason: BrokerRejectReason | None = None

    def __post_init__(self) -> None:
        require_nonempty_str(self.broker_order_id, name="broker_order_id")
        require_nonempty_str(
            self.client_order_id,
            name="client_order_id",
            max_length=MAX_CLIENT_ORDER_ID_LENGTH,
        )
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        object.__setattr__(self, "side", _coerce_side(self.side))
        if not isinstance(self.status, BrokerOrderStatus):
            raise TypeError("status must be a BrokerOrderStatus")
        quantity = require_int(self.quantity_micros, name="quantity_micros", minimum=1)
        filled = require_int(
            self.filled_quantity_micros, name="filled_quantity_micros", minimum=0
        )
        if filled > quantity:
            raise ValueError("filled_quantity_micros cannot exceed quantity_micros")
        if self.avg_fill_price_micros is not None:
            require_int(
                self.avg_fill_price_micros, name="avg_fill_price_micros", minimum=1
            )
        if filled == 0 and self.avg_fill_price_micros is not None:
            raise ValueError("avg_fill_price_micros requires a positive fill")
        if filled > 0 and self.avg_fill_price_micros is None:
            raise ValueError("filled orders require avg_fill_price_micros")
        if type(self.fills) is not tuple:
            raise TypeError("fills must be a tuple of Fill")
        for fill in self.fills:
            if not isinstance(fill, Fill):
                raise TypeError("fills must contain Fill values")
        if self.reject_reason is not None and not isinstance(
            self.reject_reason, BrokerRejectReason
        ):
            raise TypeError("reject_reason must be a BrokerRejectReason or None")
        object.__setattr__(self, "quantity_micros", quantity)
        object.__setattr__(self, "filled_quantity_micros", filled)


@dataclass(frozen=True, slots=True)
class Position:
    """Immutable broker position. Quantity is signed micro-shares."""

    symbol: str
    quantity_micros: int
    market_value_micros: int
    avg_entry_price_micros: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        require_int(self.quantity_micros, name="quantity_micros")
        require_int(self.market_value_micros, name="market_value_micros")
        require_int(
            self.avg_entry_price_micros, name="avg_entry_price_micros", minimum=0
        )


@dataclass(frozen=True, slots=True)
class Account:
    """Immutable broker account cash, equity, and buying power in micros."""

    cash_micros: int
    equity_micros: int
    buying_power_micros: int

    def __post_init__(self) -> None:
        require_int(self.cash_micros, name="cash_micros")
        require_int(self.equity_micros, name="equity_micros")
        require_int(self.buying_power_micros, name="buying_power_micros")


class BrokerAdapter(Protocol):
    """Paper broker port used by later execution loops. Never a live venue."""

    def submit_order(self, request: OrderRequest) -> BrokerOrder: ...

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder: ...

    def list_open_orders(self) -> tuple[BrokerOrder, ...]: ...

    def list_positions(self) -> tuple[Position, ...]: ...

    def get_account(self) -> Account: ...

    def cancel_order(self, broker_order_id: str) -> BrokerOrder: ...
