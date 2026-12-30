"""Fail-closed paper schema check. Never applies migrations."""

from __future__ import annotations

from typing import Final

from jev_trading_lab.broker.adapter import require_nonempty_str

PAPER_SCHEMA_VERSION: Final[int] = 4
_ORDER_EVENT_COLUMNS: Final[tuple[str, ...]] = (
    "event_id",
    "recorded_at",
    "event_type",
    "client_order_id",
    "symbol",
    "side",
    "quantity_micros",
    "filled_quantity_micros",
    "price_micros",
    "broker_order_id",
    "mlflow_run_id",
    "strategy_id",
    "signal_id",
    "asof_ts_us",
    "reason",
)
_HALT_COMMAND_COLUMNS: Final[tuple[str, ...]] = (
    "command_id",
    "recorded_at",
    "action",
    "reason",
    "source",
)
_EQUITY_COLUMNS: Final[tuple[str, ...]] = (
    "event_id",
    "recorded_at",
    "peak_equity_micros",
    "day_start_equity_micros",
    "session_date",
    "asof_ts_us",
)
_REQUIRED_TABLES: Final[tuple[str, ...]] = (
    "paper_order_event",
    "paper_halt_command",
    "paper_equity_state",
)
_REQUIRED_FUNCTIONS: Final[tuple[str, ...]] = (
    "paper_order_event_append",
    "paper_halt_command_append",
    "paper_equity_state_append",
)


class PaperSchemaError(RuntimeError):
    """Raised when the paper Postgres schema is missing or mismatched."""


def require_paper_schema(dsn: str) -> None:
    """Refuse to proceed unless migrations 003 and 004 match the expected schema."""
    checked = require_nonempty_str(dsn, name="dsn")
    connection = _connect(checked)
    try:
        tables = _public_tables(connection)
        missing_003 = [
            name
            for name in ("paper_order_event", "paper_halt_command")
            if name not in tables
        ]
        if missing_003:
            raise PaperSchemaError("migration 003 is not applied")
        if "paper_equity_state" not in tables:
            raise PaperSchemaError("migration 004 is not applied")
        if (
            _table_columns(connection, "paper_order_event") != _ORDER_EVENT_COLUMNS
            or _table_columns(connection, "paper_halt_command") != _HALT_COMMAND_COLUMNS
            or _table_columns(connection, "paper_equity_state") != _EQUITY_COLUMNS
            or not _functions_present(connection)
        ):
            raise PaperSchemaError(
                f"paper schema version mismatch: expected {PAPER_SCHEMA_VERSION}"
            )
        connection.commit()  # type: ignore[attr-defined]
    except PaperSchemaError:
        connection.rollback()  # type: ignore[attr-defined]
        raise
    except Exception as error:
        connection.rollback()  # type: ignore[attr-defined]
        raise PaperSchemaError("paper schema check failed") from error
    finally:
        connection.close()  # type: ignore[attr-defined]


def _connect(dsn: str) -> object:
    import psycopg2  # type: ignore[import-untyped]

    try:
        return psycopg2.connect(dsn, connect_timeout=10)
    except Exception as error:
        raise PaperSchemaError("paper schema connection failed") from error


def _public_tables(connection: object) -> frozenset[str]:
    with connection.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute(
            """
            SELECT tablename
            FROM pg_catalog.pg_tables
            WHERE schemaname = 'public'
            """
        )
        rows = cursor.fetchall()
    return frozenset(str(row[0]) for row in rows)


def _table_columns(connection: object, table: str) -> tuple[str, ...]:
    with connection.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            (table,),
        )
        rows = cursor.fetchall()
    return tuple(str(row[0]) for row in rows)


def _functions_present(connection: object) -> bool:
    with connection.cursor() as cursor:  # type: ignore[attr-defined]
        cursor.execute(
            """
            SELECT p.proname
            FROM pg_catalog.pg_proc AS p
            JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.proname = ANY(%s)
            """,
            (list(_REQUIRED_FUNCTIONS),),
        )
        rows = cursor.fetchall()
    found = {str(row[0]) for row in rows}
    return found == set(_REQUIRED_FUNCTIONS)
