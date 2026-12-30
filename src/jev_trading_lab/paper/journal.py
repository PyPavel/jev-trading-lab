"""Append-only paper order journal. State is a deterministic fold of events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, Protocol

from jev_trading_lab.broker.adapter import (
    MAX_CLIENT_ORDER_ID_LENGTH,
    normalize_symbol,
    require_int,
    require_nonempty_str,
)
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import validate_utc_us
from jev_trading_lab.risk.contracts import Signal, derive_client_order_id

EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {"ORDER_INTENT", "ORDER_ACK", "FILL", "REJECT", "CANCEL"}
)
EventType = Literal["ORDER_INTENT", "ORDER_ACK", "FILL", "REJECT", "CANCEL"]
OrderSide = Literal["BUY", "SELL"]
_TERMINAL: Final[frozenset[str]] = frozenset({"REJECT", "CANCEL"})
_OPEN: Final[frozenset[str]] = frozenset({"ORDER_INTENT", "ORDER_ACK", "FILL"})


class PaperJournalError(RuntimeError):
    """Raised when the paper journal cannot be loaded or appended."""


class DuplicateIntentError(PaperJournalError):
    """Raised when ORDER_INTENT is appended twice for one client_order_id."""


def _require_positive_utc_us(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    validated = validate_utc_us(value)
    if validated <= 0:
        raise ValueError(f"{name} must be > 0")
    return validated


def derive_intent_client_order_id(signal: Signal) -> str:
    """Return the deterministic broker id derived from a validated signal."""
    return derive_client_order_id(signal)


@dataclass(frozen=True, slots=True)
class PaperOrderEvent:
    """One append-only paper order lifecycle event."""

    event_type: EventType
    client_order_id: str
    symbol: str
    side: OrderSide
    quantity_micros: int
    filled_quantity_micros: int
    mlflow_run_id: str
    strategy_id: str
    signal_id: str
    asof_ts_us: int
    price_micros: int | None = None
    broker_order_id: str | None = None
    reason: str | None = None
    event_id: int | None = None

    def __post_init__(self) -> None:
        if self.event_type not in EVENT_TYPES:
            raise ValueError("event_type is invalid")
        object.__setattr__(
            self,
            "client_order_id",
            require_nonempty_str(
                self.client_order_id,
                name="client_order_id",
                max_length=MAX_CLIENT_ORDER_ID_LENGTH,
            ),
        )
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        require_int(self.quantity_micros, name="quantity_micros", minimum=1)
        filled = require_int(
            self.filled_quantity_micros, name="filled_quantity_micros", minimum=0
        )
        if filled > self.quantity_micros:
            raise ValueError("filled_quantity_micros cannot exceed quantity_micros")
        if self.price_micros is not None:
            require_int(self.price_micros, name="price_micros", minimum=1)
        if self.event_type == "FILL" and self.price_micros is None:
            raise ValueError("FILL requires price_micros")
        if self.broker_order_id is not None:
            require_nonempty_str(self.broker_order_id, name="broker_order_id")
        require_nonempty_str(self.mlflow_run_id, name="mlflow_run_id")
        require_nonempty_str(self.strategy_id, name="strategy_id")
        require_nonempty_str(self.signal_id, name="signal_id")
        object.__setattr__(
            self,
            "asof_ts_us",
            _require_positive_utc_us(self.asof_ts_us, name="asof_ts_us"),
        )
        if self.reason is not None:
            require_nonempty_str(self.reason, name="reason")
        if self.event_id is not None:
            require_int(self.event_id, name="event_id", minimum=1)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts_us": self.asof_ts_us,
            "broker_order_id": self.broker_order_id,
            "client_order_id": self.client_order_id,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "filled_quantity_micros": self.filled_quantity_micros,
            "mlflow_run_id": self.mlflow_run_id,
            "price_micros": self.price_micros,
            "quantity_micros": self.quantity_micros,
            "reason": self.reason,
            "side": self.side,
            "signal_id": self.signal_id,
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
        }


@dataclass(frozen=True, slots=True)
class FoldedOrder:
    """Latest folded state of one client_order_id."""

    client_order_id: str
    symbol: str
    side: OrderSide
    quantity_micros: int
    filled_quantity_micros: int
    status: str
    mlflow_run_id: str
    strategy_id: str
    signal_id: str
    broker_order_id: str | None
    last_asof_ts_us: int

    @property
    def remaining_quantity_micros(self) -> int:
        if self.status in _TERMINAL or self.status == "FILLED":
            return 0
        remaining = self.quantity_micros - self.filled_quantity_micros
        return remaining if remaining > 0 else 0

    @property
    def unresolved(self) -> bool:
        return self.status == "ORDER_INTENT"

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "broker_order_id": self.broker_order_id,
            "client_order_id": self.client_order_id,
            "filled_quantity_micros": self.filled_quantity_micros,
            "last_asof_ts_us": self.last_asof_ts_us,
            "mlflow_run_id": self.mlflow_run_id,
            "quantity_micros": self.quantity_micros,
            "side": self.side,
            "signal_id": self.signal_id,
            "status": self.status,
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
        }


@dataclass(frozen=True, slots=True)
class JournalState:
    """Deterministic fold of the paper order journal."""

    orders: Mapping[str, FoldedOrder]
    positions_quantity_micros: Mapping[str, int]
    event_count: int

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "event_count": self.event_count,
            "orders": {
                client_order_id: self.orders[client_order_id].to_canonical()
                for client_order_id in sorted(self.orders)
            },
            "positions_quantity_micros": {
                symbol: self.positions_quantity_micros[symbol]
                for symbol in sorted(self.positions_quantity_micros)
            },
        }


def fold_journal(events: Sequence[PaperOrderEvent]) -> JournalState:
    """Fold journal events into orders and signed long-only positions."""
    if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
        raise TypeError("events must be a sequence of PaperOrderEvent")
    orders: dict[str, FoldedOrder] = {}
    positions: dict[str, int] = {}
    seen_intents: set[str] = set()
    last_events: dict[str, PaperOrderEvent] = {}
    applied = 0
    for event in events:
        if not isinstance(event, PaperOrderEvent):
            raise TypeError("events must contain PaperOrderEvent values")
        previous_event = last_events.get(event.client_order_id)
        if previous_event is not None and _same_event_payload(previous_event, event):
            continue
        applied += 1
        last_events[event.client_order_id] = event
        current = orders.get(event.client_order_id)
        if event.event_type == "ORDER_INTENT":
            if event.client_order_id in seen_intents:
                raise DuplicateIntentError("duplicate ORDER_INTENT")
            seen_intents.add(event.client_order_id)
            orders[event.client_order_id] = FoldedOrder(
                client_order_id=event.client_order_id,
                symbol=event.symbol,
                side=event.side,
                quantity_micros=event.quantity_micros,
                filled_quantity_micros=0,
                status="ORDER_INTENT",
                mlflow_run_id=event.mlflow_run_id,
                strategy_id=event.strategy_id,
                signal_id=event.signal_id,
                broker_order_id=event.broker_order_id,
                last_asof_ts_us=event.asof_ts_us,
            )
            continue
        if current is None:
            raise PaperJournalError("journal event has no matching ORDER_INTENT")
        if current.status in _TERMINAL or current.status == "FILLED":
            raise PaperJournalError("journal event follows a terminal order state")
        filled = current.filled_quantity_micros
        status = current.status
        broker_order_id = current.broker_order_id
        if event.event_type == "ORDER_ACK":
            status = "ORDER_ACK"
            if event.broker_order_id is not None:
                broker_order_id = event.broker_order_id
        elif event.event_type == "FILL":
            filled = event.filled_quantity_micros
            if filled < current.filled_quantity_micros:
                raise PaperJournalError("FILL filled_quantity_micros moved backwards")
            delta = filled - current.filled_quantity_micros
            if delta <= 0:
                raise PaperJournalError("FILL must increase filled quantity")
            signed = delta if current.side == "BUY" else -delta
            positions[current.symbol] = positions.get(current.symbol, 0) + signed
            if positions[current.symbol] == 0:
                positions.pop(current.symbol, None)
            if positions.get(current.symbol, 0) < 0:
                raise PaperJournalError("FILL would create a short position")
            status = "FILLED" if filled == current.quantity_micros else "FILL"
            if event.broker_order_id is not None:
                broker_order_id = event.broker_order_id
        elif event.event_type == "REJECT":
            status = "REJECT"
        elif event.event_type == "CANCEL":
            status = "CANCEL"
        orders[event.client_order_id] = FoldedOrder(
            client_order_id=current.client_order_id,
            symbol=current.symbol,
            side=current.side,
            quantity_micros=current.quantity_micros,
            filled_quantity_micros=filled,
            status=status,
            mlflow_run_id=current.mlflow_run_id,
            strategy_id=current.strategy_id,
            signal_id=current.signal_id,
            broker_order_id=broker_order_id,
            last_asof_ts_us=event.asof_ts_us,
        )
    ordered_positions = {
        symbol: positions[symbol] for symbol in sorted(positions) if positions[symbol]
    }
    ordered_orders = {key: orders[key] for key in sorted(orders)}
    return JournalState(
        orders=MappingProxyType(ordered_orders),
        positions_quantity_micros=MappingProxyType(ordered_positions),
        event_count=applied,
    )


def _same_event_payload(left: PaperOrderEvent, right: PaperOrderEvent) -> bool:
    """Return whether two events match on every column except event_id."""
    return (
        left.event_type == right.event_type
        and left.client_order_id == right.client_order_id
        and left.symbol == right.symbol
        and left.side == right.side
        and left.quantity_micros == right.quantity_micros
        and left.filled_quantity_micros == right.filled_quantity_micros
        and left.price_micros == right.price_micros
        and left.broker_order_id == right.broker_order_id
        and left.mlflow_run_id == right.mlflow_run_id
        and left.strategy_id == right.strategy_id
        and left.signal_id == right.signal_id
        and left.asof_ts_us == right.asof_ts_us
        and left.reason == right.reason
    )


def replay_hash(events: Sequence[PaperOrderEvent]) -> str:
    """Return the deterministic replay hash of folded journal state."""
    return canonical_hash("paper_journal_replay", fold_journal(events).to_canonical())


def pending_quantity_micros(
    state: JournalState, *, symbol: str, side: OrderSide
) -> int:
    """Return unfilled remaining quantity for open orders on ``symbol``."""
    checked = normalize_symbol(symbol)
    total = 0
    for order in state.orders.values():
        if order.symbol != checked or order.side != side:
            continue
        if order.status not in _OPEN:
            continue
        total += order.remaining_quantity_micros
    return total


def sellable_quantity_micros(state: JournalState, symbol: str) -> int:
    """Return ledger qty that an approved SELL may use.

    Pending SELLs reserve inventory. Pending BUYs are not yet held, so they do
    not increase sellable quantity.
    """
    checked = normalize_symbol(symbol)
    held = int(state.positions_quantity_micros.get(checked, 0))
    pending_sells = pending_quantity_micros(state, symbol=checked, side="SELL")
    sellable = held - pending_sells
    return sellable if sellable > 0 else 0


class PaperJournal(Protocol):
    """Load and append paper order events."""

    def load(self) -> tuple[PaperOrderEvent, ...]:
        """Return events in append order."""

    def append(self, event: PaperOrderEvent) -> PaperOrderEvent:
        """Append one event and return the stored row."""


class InMemoryPaperJournal:
    """Process-local journal used by unit tests."""

    def __init__(self) -> None:
        self._events: list[PaperOrderEvent] = []
        self._next_id = 1
        self.fail_load = False
        self.fail_append = False

    def load(self) -> tuple[PaperOrderEvent, ...]:
        if self.fail_load:
            raise PaperJournalError("paper journal is unavailable")
        return tuple(self._events)

    def append(self, event: PaperOrderEvent) -> PaperOrderEvent:
        if self.fail_append:
            raise PaperJournalError("paper journal is unavailable")
        if not isinstance(event, PaperOrderEvent):
            raise TypeError("event must be a PaperOrderEvent")
        if event.event_type == "ORDER_INTENT":
            for existing in self._events:
                if (
                    existing.event_type == "ORDER_INTENT"
                    and existing.client_order_id == event.client_order_id
                ):
                    raise DuplicateIntentError("duplicate ORDER_INTENT")
        stored = PaperOrderEvent(
            event_type=event.event_type,
            client_order_id=event.client_order_id,
            symbol=event.symbol,
            side=event.side,
            quantity_micros=event.quantity_micros,
            filled_quantity_micros=event.filled_quantity_micros,
            mlflow_run_id=event.mlflow_run_id,
            strategy_id=event.strategy_id,
            signal_id=event.signal_id,
            asof_ts_us=event.asof_ts_us,
            price_micros=event.price_micros,
            broker_order_id=event.broker_order_id,
            reason=event.reason,
            event_id=self._next_id,
        )
        self._next_id += 1
        self._events.append(stored)
        return stored


class PostgresPaperJournal:
    """Postgres-backed journal using trader_app SELECT + EXECUTE grants."""

    def __init__(self, dsn: str) -> None:
        self._dsn = require_nonempty_str(dsn, name="dsn")

    def load(self) -> tuple[PaperOrderEvent, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    """
                    SELECT event_id, event_type, client_order_id, symbol, side,
                           quantity_micros, filled_quantity_micros, price_micros,
                           broker_order_id, mlflow_run_id, strategy_id, signal_id,
                           asof_ts_us, reason
                    FROM public.paper_order_event
                    ORDER BY event_id
                    """
                )
                rows = cursor.fetchall()
            connection.commit()  # type: ignore[attr-defined]
        except PaperJournalError:
            connection.rollback()  # type: ignore[attr-defined]
            raise
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            raise PaperJournalError("paper journal read failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        return tuple(_event_from_row(row) for row in rows)

    def append(self, event: PaperOrderEvent) -> PaperOrderEvent:
        if not isinstance(event, PaperOrderEvent):
            raise TypeError("event must be a PaperOrderEvent")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    """
                    SELECT public.paper_order_event_append(
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        event.event_type,
                        event.client_order_id,
                        event.symbol,
                        event.side,
                        event.quantity_micros,
                        event.filled_quantity_micros,
                        event.price_micros,
                        event.broker_order_id,
                        event.mlflow_run_id,
                        event.strategy_id,
                        event.signal_id,
                        event.asof_ts_us,
                        event.reason,
                    ),
                )
                payload = cursor.fetchone()[0]
            connection.commit()  # type: ignore[attr-defined]
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            pgcode = getattr(error, "pgcode", None)
            if pgcode == "23505":
                raise DuplicateIntentError("duplicate ORDER_INTENT") from error
            raise PaperJournalError("paper journal write failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        event_id = payload["event_id"] if isinstance(payload, dict) else None
        return PaperOrderEvent(
            event_type=event.event_type,
            client_order_id=event.client_order_id,
            symbol=event.symbol,
            side=event.side,
            quantity_micros=event.quantity_micros,
            filled_quantity_micros=event.filled_quantity_micros,
            mlflow_run_id=event.mlflow_run_id,
            strategy_id=event.strategy_id,
            signal_id=event.signal_id,
            asof_ts_us=event.asof_ts_us,
            price_micros=event.price_micros,
            broker_order_id=event.broker_order_id,
            reason=event.reason,
            event_id=int(event_id) if event_id is not None else None,
        )

    def _connect(self) -> object:
        import psycopg2  # type: ignore[import-untyped]

        try:
            return psycopg2.connect(self._dsn, connect_timeout=10)
        except Exception as error:
            raise PaperJournalError("paper journal connection failed") from error


def _as_int(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise PaperJournalError(f"{name} is invalid")
    return value


def _event_from_row(row: tuple[object, ...]) -> PaperOrderEvent:
    event_type = str(row[1])
    if event_type not in EVENT_TYPES:
        raise PaperJournalError("paper journal event_type is invalid")
    side = str(row[4])
    if side not in {"BUY", "SELL"}:
        raise PaperJournalError("paper journal side is invalid")
    price = row[7]
    broker_order_id = row[8]
    reason = row[13]
    return PaperOrderEvent(
        event_id=_as_int(row[0], name="event_id"),
        event_type=event_type,  # type: ignore[arg-type]
        client_order_id=str(row[2]),
        symbol=str(row[3]),
        side=side,  # type: ignore[arg-type]
        quantity_micros=_as_int(row[5], name="quantity_micros"),
        filled_quantity_micros=_as_int(row[6], name="filled_quantity_micros"),
        price_micros=None if price is None else _as_int(price, name="price_micros"),
        broker_order_id=None if broker_order_id is None else str(broker_order_id),
        mlflow_run_id=str(row[9]),
        strategy_id=str(row[10]),
        signal_id=str(row[11]),
        asof_ts_us=_as_int(row[12], name="asof_ts_us"),
        reason=None if reason is None else str(reason),
    )
