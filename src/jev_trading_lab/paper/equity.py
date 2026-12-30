"""Persisted paper peak equity and day-start equity."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from jev_trading_lab.broker.adapter import require_int, require_nonempty_str


class EquityStoreError(RuntimeError):
    """Raised when equity snapshots cannot be loaded or persisted."""


@dataclass(frozen=True, slots=True)
class EquitySnapshot:
    """One append-only peak / day-start equity snapshot."""

    peak_equity_micros: int
    day_start_equity_micros: int
    session_date: str
    asof_ts_us: int

    def __post_init__(self) -> None:
        require_int(self.peak_equity_micros, name="peak_equity_micros", minimum=0)
        require_int(
            self.day_start_equity_micros, name="day_start_equity_micros", minimum=0
        )
        require_nonempty_str(self.session_date, name="session_date")
        require_int(self.asof_ts_us, name="asof_ts_us", minimum=1)


class EquityStore(Protocol):
    """Load and append equity snapshots."""

    def load(self) -> EquitySnapshot | None:
        """Return the latest snapshot, or ``None`` when empty."""

    def append(self, snapshot: EquitySnapshot) -> EquitySnapshot:
        """Append one snapshot."""


class InMemoryEquityStore:
    """Process-local equity store used by unit tests."""

    def __init__(self) -> None:
        self._latest: EquitySnapshot | None = None

    def load(self) -> EquitySnapshot | None:
        return self._latest

    def append(self, snapshot: EquitySnapshot) -> EquitySnapshot:
        if not isinstance(snapshot, EquitySnapshot):
            raise TypeError("snapshot must be an EquitySnapshot")
        self._latest = snapshot
        return snapshot


class PostgresEquityStore:
    """Postgres-backed equity snapshots using trader_app SELECT + EXECUTE."""

    def __init__(self, dsn: str) -> None:
        self._dsn = require_nonempty_str(dsn, name="dsn")

    def load(self) -> EquitySnapshot | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    """
                    SELECT peak_equity_micros, day_start_equity_micros,
                           session_date, asof_ts_us
                    FROM public.paper_equity_state
                    ORDER BY event_id DESC
                    LIMIT 1
                    """
                )
                row = cursor.fetchone()
            connection.commit()  # type: ignore[attr-defined]
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            raise EquityStoreError("equity store read failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        if row is None:
            return None
        return EquitySnapshot(
            peak_equity_micros=int(row[0]),
            day_start_equity_micros=int(row[1]),
            session_date=str(row[2]),
            asof_ts_us=int(row[3]),
        )

    def append(self, snapshot: EquitySnapshot) -> EquitySnapshot:
        if not isinstance(snapshot, EquitySnapshot):
            raise TypeError("snapshot must be an EquitySnapshot")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    """
                    SELECT public.paper_equity_state_append(%s, %s, %s, %s)
                    """,
                    (
                        snapshot.peak_equity_micros,
                        snapshot.day_start_equity_micros,
                        snapshot.session_date,
                        snapshot.asof_ts_us,
                    ),
                )
            connection.commit()  # type: ignore[attr-defined]
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            raise EquityStoreError("equity store write failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        return snapshot

    def _connect(self) -> object:
        import psycopg2  # type: ignore[import-untyped]

        try:
            return psycopg2.connect(self._dsn, connect_timeout=10)
        except Exception as error:
            raise EquityStoreError("equity store connection failed") from error
