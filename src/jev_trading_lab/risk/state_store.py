"""Persistent HALT latch and approved ``client_order_id`` store (P4-1).

Writes go through owner ``SECURITY DEFINER`` functions. The in-memory store is
for unit tests. ``PostgresRiskStateStore`` talks to Postgres with ``psycopg2``
and never opens a broker or LLM connection.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from jev_trading_lab.risk.contracts import (
    _require_nonempty_str,
    _require_positive_utc_us,
)

HaltAction = Literal["HALT_TRIGGERED", "HALT_RESET"]


@dataclass(frozen=True, slots=True)
class StoredHaltEvent:
    """Persisted HALT trigger or operator reset."""

    action: HaltAction
    reason: str
    ts_us: int | None
    equity_micros: int | None = None
    peak_equity_micros: int | None = None


class RiskStateStoreError(RuntimeError):
    """Raised when risk state cannot be loaded or persisted."""


class DuplicateClientOrderIdError(RiskStateStoreError):
    """Raised when ``client_order_id`` was already persisted."""


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise RiskStateStoreError("risk halt event integer field is invalid")
    return value


@dataclass(frozen=True, slots=True)
class RiskPersistentState:
    """Snapshot of latched HALT state and previously approved order ids."""

    halted: bool
    halt_history: tuple[StoredHaltEvent, ...]
    approved_client_order_ids: frozenset[str]


class RiskStateStore(Protocol):
    """Load and persist latching HALT events and approved order ids."""

    def load(self) -> RiskPersistentState:
        """Return the current persisted risk state."""

    def persist_halt_event(self, event: StoredHaltEvent) -> None:
        """Append one HALT trigger or operator reset."""

    def persist_approved_order(
        self,
        client_order_id: str,
        *,
        approved_quantity_micros: int,
        approved_notional_micros: int,
        asof_ts_us: int,
    ) -> None:
        """Append one approved ``client_order_id`` before the verdict is returned."""


class InMemoryRiskStateStore:
    """Process-local store used by unit tests and default layer construction."""

    def __init__(self) -> None:
        self._halt_history: list[StoredHaltEvent] = []
        self._approved: dict[str, tuple[int, int, int]] = {}
        self.fail_load = False
        self.fail_persist = False

    def load(self) -> RiskPersistentState:
        if self.fail_load:
            raise RiskStateStoreError("risk state store is unavailable")
        halted = False
        if self._halt_history:
            halted = self._halt_history[-1].action == "HALT_TRIGGERED"
        return RiskPersistentState(
            halted=halted,
            halt_history=tuple(self._halt_history),
            approved_client_order_ids=frozenset(self._approved),
        )

    def persist_halt_event(self, event: StoredHaltEvent) -> None:
        if self.fail_persist:
            raise RiskStateStoreError("risk state store is unavailable")
        if not isinstance(event, StoredHaltEvent):
            raise TypeError("event must be a StoredHaltEvent")
        self._halt_history.append(event)

    def persist_approved_order(
        self,
        client_order_id: str,
        *,
        approved_quantity_micros: int,
        approved_notional_micros: int,
        asof_ts_us: int,
    ) -> None:
        if self.fail_persist:
            raise RiskStateStoreError("risk state store is unavailable")
        order_id = _require_nonempty_str(client_order_id, name="client_order_id")
        if order_id in self._approved:
            raise DuplicateClientOrderIdError("duplicate client_order_id")
        self._approved[order_id] = (
            approved_quantity_micros,
            approved_notional_micros,
            asof_ts_us,
        )


class PostgresRiskStateStore:
    """Postgres-backed store using ``trader_app`` SELECT + EXECUTE grants."""

    def __init__(self, dsn: str) -> None:
        self._dsn = _require_nonempty_str(dsn, name="dsn")

    def load(self) -> RiskPersistentState:
        halt_rows, approved_rows = self._load_rows()
        history: list[StoredHaltEvent] = []
        for row in halt_rows:
            action = row[0]
            if action not in {"HALT_TRIGGERED", "HALT_RESET"}:
                raise RiskStateStoreError("risk halt event action is invalid")
            history.append(
                StoredHaltEvent(
                    action=action,  # type: ignore[arg-type]
                    reason=str(row[1]),
                    ts_us=_optional_int(row[2]),
                    equity_micros=_optional_int(row[3]),
                    peak_equity_micros=_optional_int(row[4]),
                )
            )
        approved = frozenset(str(row[0]) for row in approved_rows)
        halted = bool(history) and history[-1].action == "HALT_TRIGGERED"
        return RiskPersistentState(
            halted=halted,
            halt_history=tuple(history),
            approved_client_order_ids=approved,
        )

    def persist_halt_event(self, event: StoredHaltEvent) -> None:
        if not isinstance(event, StoredHaltEvent):
            raise TypeError("event must be a StoredHaltEvent")
        action: HaltAction = event.action
        self._execute(
            """
            SELECT public.risk_halt_event_append(%s, %s, %s, %s, %s)
            """,
            (
                action,
                event.reason,
                event.ts_us,
                event.equity_micros,
                event.peak_equity_micros,
            ),
        )

    def persist_approved_order(
        self,
        client_order_id: str,
        *,
        approved_quantity_micros: int,
        approved_notional_micros: int,
        asof_ts_us: int,
    ) -> None:
        order_id = _require_nonempty_str(client_order_id, name="client_order_id")
        _require_positive_utc_us(asof_ts_us, name="asof_ts_us")
        self._execute(
            """
            SELECT public.risk_approved_order_append(%s, %s, %s, %s)
            """,
            (
                order_id,
                approved_quantity_micros,
                approved_notional_micros,
                asof_ts_us,
            ),
        )

    def _connect(self) -> object:
        import psycopg2  # type: ignore[import-untyped]

        try:
            connection = psycopg2.connect(self._dsn, connect_timeout=10)
        except Exception as error:
            raise RiskStateStoreError("risk state store connection failed") from error
        return connection

    def _load_rows(
        self,
    ) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    """
                    SELECT action, reason, ts_us, equity_micros, peak_equity_micros
                    FROM public.risk_halt_event
                    ORDER BY event_id
                    """
                )
                halt_rows = [tuple(row) for row in cursor.fetchall()]
                cursor.execute(
                    """
                    SELECT client_order_id
                    FROM public.risk_approved_order
                    ORDER BY order_id
                    """
                )
                approved_rows = [tuple(row) for row in cursor.fetchall()]
            connection.commit()  # type: ignore[attr-defined]
        except RiskStateStoreError:
            connection.rollback()  # type: ignore[attr-defined]
            raise
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            raise RiskStateStoreError("risk state store read failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        return halt_rows, approved_rows

    def _execute(self, sql: str, params: tuple[object, ...]) -> None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(sql, params)
            connection.commit()  # type: ignore[attr-defined]
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            pgcode = getattr(error, "pgcode", None)
            if pgcode == "23505":
                raise DuplicateClientOrderIdError(
                    "duplicate client_order_id"
                ) from error
            raise RiskStateStoreError("risk state store write failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
