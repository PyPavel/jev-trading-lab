"""Hold a session-level Postgres advisory lock for one paper-loop process."""

from __future__ import annotations

from jev_trading_lab.broker.adapter import require_nonempty_str

PAPER_LOOP_LOCK_KEY = 814271301


class PaperLoopLockError(RuntimeError):
    """Raised when another paper-loop instance already holds the lock."""


class PaperLoopLock:
    """Dedicated connection that holds ``pg_try_advisory_lock`` until release."""

    def __init__(self, dsn: str) -> None:
        self._dsn = require_nonempty_str(dsn, name="dsn")
        self._connection: object | None = None

    def acquire(self) -> None:
        if self._connection is not None:
            return
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s)", (PAPER_LOOP_LOCK_KEY,)
                )
                row = cursor.fetchone()
            connection.commit()  # type: ignore[attr-defined]
        except Exception as error:
            connection.close()  # type: ignore[attr-defined]
            raise PaperLoopLockError("paper loop lock is unavailable") from error
        held = bool(row[0]) if row is not None else False
        if not held:
            connection.close()  # type: ignore[attr-defined]
            raise PaperLoopLockError("paper loop is already running")
        self._connection = connection

    def release(self) -> None:
        connection = self._connection
        if connection is None:
            return
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SELECT pg_advisory_unlock(%s)", (PAPER_LOOP_LOCK_KEY,))
            connection.commit()  # type: ignore[attr-defined]
        finally:
            connection.close()  # type: ignore[attr-defined]
            self._connection = None

    def _connect(self) -> object:
        import psycopg2  # type: ignore[import-untyped]

        try:
            return psycopg2.connect(self._dsn, connect_timeout=10)
        except Exception as error:
            raise PaperLoopLockError("paper loop lock connection failed") from error
