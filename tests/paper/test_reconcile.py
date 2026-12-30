"""Position reconciliation latches HALT on mismatch."""

from __future__ import annotations

from pathlib import Path

import pytest

from jev_trading_lab.broker.adapter import Position
from jev_trading_lab.paper.halt import InMemoryHaltStore, PaperHaltController
from jev_trading_lab.paper.journal import PaperOrderEvent, fold_journal
from jev_trading_lab.paper.reconcile import reconcile_positions

NOW_US = 1_760_000_000_000_000
QTY = 1_000_000


def _filled_buy() -> tuple[PaperOrderEvent, ...]:
    common = dict(
        client_order_id="cid-1",
        symbol="AAPL",
        side="BUY",
        quantity_micros=QTY,
        mlflow_run_id="run-1",
        strategy_id="strat-1",
        signal_id="sig-1",
        asof_ts_us=NOW_US,
    )
    return (
        PaperOrderEvent(event_type="ORDER_INTENT", filled_quantity_micros=0, **common),
        PaperOrderEvent(
            event_type="FILL",
            filled_quantity_micros=QTY,
            price_micros=100_000_000,
            broker_order_id="brk-1",
            **common,
        ),
    )


class _Broker:
    def __init__(self, qty: int) -> None:
        self._qty = qty

    def list_positions(self) -> tuple[Position, ...]:
        if self._qty == 0:
            return ()
        return (
            Position(
                symbol="AAPL",
                quantity_micros=self._qty,
                market_value_micros=100_000_000,
                avg_entry_price_micros=100_000_000,
            ),
        )


def test_matching_positions_do_not_halt(tmp_path: Path) -> None:
    halt = PaperHaltController(InMemoryHaltStore(), halt_file=tmp_path / "HALT")
    result = reconcile_positions(
        journal_events=_filled_buy(),
        ledger_positions={"AAPL": QTY},
        broker=_Broker(QTY),
        halt=halt,
    )
    assert result.matched is True
    assert result.halted is False
    assert halt.is_halted() is False


def test_mismatch_persists_and_latches_halt(tmp_path: Path) -> None:
    store = InMemoryHaltStore()
    halt = PaperHaltController(store, halt_file=tmp_path / "HALT")
    result = reconcile_positions(
        journal_state=fold_journal(_filled_buy()),
        ledger_positions={"AAPL": QTY},
        broker=_Broker(0),
        halt=halt,
    )
    assert result.matched is False
    assert result.halted is True
    assert halt.is_halted() is True
    assert halt.entries_blocked() is True
    commands = store.load()
    assert commands[-1].action == "HALT"
    assert "reconcile_mismatch" in commands[-1].reason
    restarted = PaperHaltController(store, halt_file=tmp_path / "HALT")
    assert restarted.is_halted() is True
    with pytest.raises(Exception, match="ack-reconcile"):
        restarted.resume("clear")
    assert restarted.is_halted() is True
    restarted.resume("clear", ack_reconcile=True)
    assert restarted.is_halted() is False
