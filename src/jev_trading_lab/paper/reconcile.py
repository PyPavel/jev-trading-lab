"""Compare journal/ledger positions with the paper broker and latch HALT."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from jev_trading_lab.broker.adapter import BrokerAdapter, Position, normalize_symbol
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.paper.halt import PaperHaltController
from jev_trading_lab.paper.journal import JournalState, PaperOrderEvent, fold_journal


@dataclass(frozen=True, slots=True)
class PositionMismatch:
    """One symbol whose journal, ledger, or broker quantity disagrees."""

    symbol: str
    journal_quantity_micros: int
    ledger_quantity_micros: int
    broker_quantity_micros: int

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "broker_quantity_micros": self.broker_quantity_micros,
            "journal_quantity_micros": self.journal_quantity_micros,
            "ledger_quantity_micros": self.ledger_quantity_micros,
            "symbol": self.symbol,
        }


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """Outcome of one position reconciliation pass."""

    matched: bool
    mismatches: tuple[PositionMismatch, ...]
    halted: bool

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "halted": self.halted,
            "matched": self.matched,
            "mismatches": [item.to_canonical() for item in self.mismatches],
        }

    def canonical_hash(self) -> str:
        return canonical_hash("paper_reconcile", self.to_canonical())


def _qty_map(values: Mapping[str, int], *, name: str) -> dict[str, int]:
    if not isinstance(values, Mapping):
        raise TypeError(f"{name} must be a mapping")
    normalized: dict[str, int] = {}
    for raw_symbol, raw_qty in values.items():
        symbol = normalize_symbol(raw_symbol, name=f"{name} symbol")
        if type(raw_qty) is not int:
            raise TypeError(f"{name} quantity must be a built-in int")
        if symbol in normalized:
            raise ValueError(f"duplicate symbol in {name}: {symbol}")
        if raw_qty != 0:
            normalized[symbol] = raw_qty
    return normalized


def broker_positions_to_map(positions: Sequence[Position]) -> dict[str, int]:
    """Convert broker positions into a symbol -> signed micro-share map."""
    mapped: dict[str, int] = {}
    for position in positions:
        if not isinstance(position, Position):
            raise TypeError("positions must contain Position values")
        if position.quantity_micros != 0:
            mapped[position.symbol] = position.quantity_micros
    return mapped


def compare_positions(
    *,
    journal_positions: Mapping[str, int],
    ledger_positions: Mapping[str, int],
    broker_positions: Mapping[str, int],
) -> tuple[PositionMismatch, ...]:
    """Return mismatches across journal, ledger, and broker quantities."""
    journal = _qty_map(journal_positions, name="journal_positions")
    ledger = _qty_map(ledger_positions, name="ledger_positions")
    broker = _qty_map(broker_positions, name="broker_positions")
    symbols = sorted(set(journal) | set(ledger) | set(broker))
    mismatches: list[PositionMismatch] = []
    for symbol in symbols:
        journal_qty = journal.get(symbol, 0)
        ledger_qty = ledger.get(symbol, 0)
        broker_qty = broker.get(symbol, 0)
        if journal_qty != ledger_qty or journal_qty != broker_qty:
            mismatches.append(
                PositionMismatch(
                    symbol=symbol,
                    journal_quantity_micros=journal_qty,
                    ledger_quantity_micros=ledger_qty,
                    broker_quantity_micros=broker_qty,
                )
            )
    return tuple(mismatches)


def reconcile_positions(
    *,
    journal_events: Sequence[PaperOrderEvent] | None = None,
    journal_state: JournalState | None = None,
    ledger_positions: Mapping[str, int],
    broker: BrokerAdapter | None = None,
    broker_positions: Mapping[str, int] | None = None,
    halt: PaperHaltController,
) -> ReconcileResult:
    """Reconcile positions. A mismatch is persisted and HALT is latched."""
    if journal_state is None:
        if journal_events is None:
            raise TypeError("journal_events or journal_state is required")
        journal_state = fold_journal(journal_events)
    if broker_positions is None:
        if broker is None:
            raise TypeError("broker or broker_positions is required")
        broker_positions = broker_positions_to_map(broker.list_positions())
    mismatches = compare_positions(
        journal_positions=journal_state.positions_quantity_micros,
        ledger_positions=ledger_positions,
        broker_positions=broker_positions,
    )
    if mismatches:
        detail = ",".join(
            (
                f"{item.symbol}:journal={item.journal_quantity_micros}"
                f":ledger={item.ledger_quantity_micros}"
                f":broker={item.broker_quantity_micros}"
            )
            for item in mismatches
        )
        halt.halt(f"reconcile_mismatch:{detail}", source="reconcile")
        return ReconcileResult(matched=False, mismatches=mismatches, halted=True)
    return ReconcileResult(matched=True, mismatches=(), halted=halt.is_halted())
