"""Operator and reconcile HALT latch with a HALT-file fallback."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from jev_trading_lab.broker.adapter import require_nonempty_str

HaltAction = Literal["HALT", "RESUME"]
DEFAULT_HALT_FILE: str = "/var/lib/jev-trading-lab/PAPER_HALT"


class HaltStoreError(RuntimeError):
    """Raised when halt commands cannot be loaded or persisted."""


@dataclass(frozen=True, slots=True)
class HaltCommand:
    """One append-only halt or resume command."""

    action: HaltAction
    reason: str
    source: str
    command_id: int | None = None

    def __post_init__(self) -> None:
        if self.action not in {"HALT", "RESUME"}:
            raise ValueError("action must be HALT or RESUME")
        require_nonempty_str(self.reason, name="reason")
        require_nonempty_str(self.source, name="source")
        if self.command_id is not None and (
            type(self.command_id) is not int or self.command_id < 1
        ):
            raise ValueError("command_id must be a positive int or None")


class HaltStore(Protocol):
    """Load and append halt commands."""

    def load(self) -> tuple[HaltCommand, ...]:
        """Return halt commands in append order."""

    def append(self, command: HaltCommand) -> HaltCommand:
        """Append one halt command."""


class InMemoryHaltStore:
    """Process-local halt store used by unit tests."""

    def __init__(self) -> None:
        self._commands: list[HaltCommand] = []
        self._next_id = 1
        self.fail_load = False
        self.fail_append = False

    def load(self) -> tuple[HaltCommand, ...]:
        if self.fail_load:
            raise HaltStoreError("halt store is unavailable")
        return tuple(self._commands)

    def append(self, command: HaltCommand) -> HaltCommand:
        if self.fail_append:
            raise HaltStoreError("halt store is unavailable")
        if not isinstance(command, HaltCommand):
            raise TypeError("command must be a HaltCommand")
        stored = HaltCommand(
            action=command.action,
            reason=command.reason,
            source=command.source,
            command_id=self._next_id,
        )
        self._next_id += 1
        self._commands.append(stored)
        return stored


class PostgresHaltStore:
    """Postgres-backed halt commands using trader_app SELECT + EXECUTE."""

    def __init__(self, dsn: str) -> None:
        self._dsn = require_nonempty_str(dsn, name="dsn")

    def load(self) -> tuple[HaltCommand, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    """
                    SELECT command_id, action, reason, source
                    FROM public.paper_halt_command
                    ORDER BY command_id
                    """
                )
                rows = cursor.fetchall()
            connection.commit()  # type: ignore[attr-defined]
        except HaltStoreError:
            connection.rollback()  # type: ignore[attr-defined]
            raise
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            raise HaltStoreError("halt store read failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        commands: list[HaltCommand] = []
        for row in rows:
            action = str(row[1])
            if action not in {"HALT", "RESUME"}:
                raise HaltStoreError("halt command action is invalid")
            command_id = row[0]
            if type(command_id) is not int:
                raise HaltStoreError("halt command_id is invalid")
            commands.append(
                HaltCommand(
                    command_id=command_id,
                    action=action,  # type: ignore[arg-type]
                    reason=str(row[2]),
                    source=str(row[3]),
                )
            )
        return tuple(commands)

    def append(self, command: HaltCommand) -> HaltCommand:
        if not isinstance(command, HaltCommand):
            raise TypeError("command must be a HaltCommand")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:  # type: ignore[attr-defined]
                cursor.execute("SET ROLE trader_app")
                cursor.execute(
                    "SELECT public.paper_halt_command_append(%s, %s, %s)",
                    (command.action, command.reason, command.source),
                )
                payload = cursor.fetchone()[0]
            connection.commit()  # type: ignore[attr-defined]
        except Exception as error:
            connection.rollback()  # type: ignore[attr-defined]
            raise HaltStoreError("halt store write failed") from error
        finally:
            connection.close()  # type: ignore[attr-defined]
        command_id = payload["command_id"] if isinstance(payload, dict) else None
        return HaltCommand(
            action=command.action,
            reason=command.reason,
            source=command.source,
            command_id=int(command_id) if command_id is not None else None,
        )

    def _connect(self) -> object:
        import psycopg2  # type: ignore[import-untyped]

        try:
            return psycopg2.connect(self._dsn, connect_timeout=10)
        except Exception as error:
            raise HaltStoreError("halt store connection failed") from error


def _halt_file_path(path: str | Path | None) -> Path:
    if path is None:
        raw = os.environ.get("JEV_PAPER_HALT_FILE", DEFAULT_HALT_FILE)
        return Path(raw)
    return Path(path)


def halt_file_is_set(path: str | Path | None = None) -> bool:
    """Return whether the HALT-file fallback is present."""
    target = _halt_file_path(path)
    try:
        return target.is_file()
    except OSError:
        return True


def write_halt_file(path: str | Path | None, *, reason: str) -> None:
    """Create the HALT-file fallback. Fail closed if the write cannot complete."""
    target = _halt_file_path(path)
    checked = require_nonempty_str(reason, name="reason")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(checked + "\n", encoding="utf-8")
    tmp.replace(target)


def clear_halt_file(path: str | Path | None = None) -> None:
    """Remove the HALT-file fallback if it exists."""
    target = _halt_file_path(path)
    try:
        target.unlink()
    except FileNotFoundError:
        return


class PaperHaltController:
    """Latch HALT from persisted commands and the HALT-file fallback."""

    def __init__(
        self,
        store: HaltStore,
        *,
        halt_file: str | Path | None = None,
    ) -> None:
        self._store = store
        self._halt_file = halt_file

    def is_halted(self) -> bool:
        if halt_file_is_set(self._halt_file):
            return True
        try:
            commands = self._store.load()
        except Exception:
            return True
        if not commands:
            return False
        return commands[-1].action == "HALT"

    def entries_blocked(self) -> bool:
        """New entries stay blocked while HALT is latched."""
        return self.is_halted()

    def halt(self, reason: str, *, source: str) -> HaltCommand:
        command = HaltCommand(action="HALT", reason=reason, source=source)
        try:
            stored = self._store.append(command)
        except Exception:
            write_halt_file(self._halt_file, reason=reason)
            return command
        write_halt_file(self._halt_file, reason=reason)
        return stored

    def resume(self, reason: str, *, source: str = "operator") -> HaltCommand:
        if halt_file_is_set(self._halt_file) and not self._store_says_halted():
            # File-only halt: clearing the file is the resume path.
            clear_halt_file(self._halt_file)
        command = HaltCommand(action="RESUME", reason=reason, source=source)
        stored = self._store.append(command)
        clear_halt_file(self._halt_file)
        return stored

    def _store_says_halted(self) -> bool:
        try:
            commands = self._store.load()
        except Exception:
            return True
        if not commands:
            return False
        return commands[-1].action == "HALT"
