"""Paper execution journal, halt latch, and position reconciliation (P4-4)."""

from __future__ import annotations

from jev_trading_lab.paper.halt import (
    HaltCommand,
    InMemoryHaltStore,
    PaperHaltController,
    PostgresHaltStore,
)
from jev_trading_lab.paper.journal import (
    EVENT_TYPES,
    InMemoryPaperJournal,
    JournalState,
    PaperJournalError,
    PaperOrderEvent,
    PostgresPaperJournal,
    derive_intent_client_order_id,
    fold_journal,
    replay_hash,
    sellable_quantity_micros,
)
from jev_trading_lab.paper.loop import (
    BaselineSignalProvider,
    PaperLoop,
    PaperLoopConfig,
    PaperLoopError,
)
from jev_trading_lab.paper.reconcile import (
    PositionMismatch,
    ReconcileResult,
    reconcile_positions,
)

__all__ = [
    "EVENT_TYPES",
    "HaltCommand",
    "InMemoryHaltStore",
    "InMemoryPaperJournal",
    "JournalState",
    "BaselineSignalProvider",
    "PaperHaltController",
    "PaperJournalError",
    "PaperLoop",
    "PaperLoopConfig",
    "PaperLoopError",
    "PaperOrderEvent",
    "PositionMismatch",
    "PostgresHaltStore",
    "PostgresPaperJournal",
    "ReconcileResult",
    "derive_intent_client_order_id",
    "fold_journal",
    "reconcile_positions",
    "replay_hash",
    "sellable_quantity_micros",
]
