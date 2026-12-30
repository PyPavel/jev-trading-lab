"""Offline paper-loop E2E: fake broker, fixture quotes, crash recovery."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.paper.halt import InMemoryHaltStore, PaperHaltController
from jev_trading_lab.paper.journal import InMemoryPaperJournal, fold_journal
from jev_trading_lab.paper.loop import (
    InjectedCrash,
    PaperLoop,
    PaperLoopConfig,
    read_heartbeat,
)
from jev_trading_lab.risk.layer import DeterministicRiskLayer, RiskConfig
from jev_trading_lab.stocks.calendar import XnysCalendar
from tests.paper.fakes import (
    QTY,
    FakeBroker,
    FixtureQuotes,
    MutableClock,
    StaticSignal,
    buy_signal,
)

SESSION = datetime(2026, 12, 8, tzinfo=UTC).date()
CALENDAR = XnysCalendar()
CLOSE_US = CALENDAR.official_close_us(SESSION)
NEXT_SESSION = CALENDAR.session_dates_strictly_after(SESSION, count=1)[0]
OPEN_US = CALENDAR.official_open_us(NEXT_SESSION)
AFTER_CLOSE = utc_us_to_datetime(CLOSE_US + 60_000_000)
AT_OPEN = utc_us_to_datetime(OPEN_US + 60_000_000)


def _make(
    tmp_path: Path,
    clock: MutableClock,
    *,
    broker: FakeBroker | None = None,
    journal: InMemoryPaperJournal | None = None,
    halt: PaperHaltController | None = None,
    crash_at: str | None = None,
    signals: object | None = None,
) -> tuple[PaperLoop, FakeBroker, InMemoryPaperJournal, PaperHaltController]:
    resolved_broker = broker if broker is not None else FakeBroker()
    resolved_journal = journal if journal is not None else InMemoryPaperJournal()
    resolved_halt = (
        halt
        if halt is not None
        else PaperHaltController(InMemoryHaltStore(), halt_file=tmp_path / "HALT")
    )
    loop = PaperLoop(
        config=PaperLoopConfig(
            symbols=("AAPL",),
            strategy_id="strat-1",
            mlflow_run_id="mlflow-e2e",
            heartbeat_path=tmp_path / "heartbeat.json",
            crash_at=crash_at,  # type: ignore[arg-type]
            poll_interval_s=0,
        ),
        clock=clock,
        quotes=FixtureQuotes(clock),
        signals=(
            signals
            if signals is not None
            else StaticSignal(buy_signal(asof_ts_us=CLOSE_US))
        ),  # type: ignore[arg-type]
        broker=resolved_broker,
        journal=resolved_journal,
        halt=resolved_halt,
        risk=DeterministicRiskLayer(RiskConfig()),
        calendar=CALENDAR,
        sleeper=lambda _seconds: None,
    )
    return loop, resolved_broker, resolved_journal, resolved_halt


def _signal_then_fill(loop: PaperLoop, clock: MutableClock) -> None:
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()


def test_e2e_happy_path(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, _halt = _make(tmp_path, clock)
    _signal_then_fill(loop, clock)
    state = fold_journal(journal.load())
    assert state.positions_quantity_micros["AAPL"] == QTY
    assert loop.ledger.get_position("AAPL").qty_units == QTY
    assert len(broker.orders) == 1
    assert {event.mlflow_run_id for event in journal.load()} == {"mlflow-e2e"}


def test_e2e_partial_fill(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = FakeBroker()
    broker.partial_fill_qty = 400_000
    loop, broker, journal, _halt = _make(tmp_path, clock, broker=broker)
    _signal_then_fill(loop, clock)
    state = fold_journal(journal.load())
    order = next(iter(state.orders.values()))
    assert order.filled_quantity_micros == 400_000
    assert order.status == "FILL"
    assert loop.ledger.get_position("AAPL").qty_units == 400_000


def test_e2e_broker_reject(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = FakeBroker()
    broker.reject_next = True
    loop, broker, journal, _halt = _make(tmp_path, clock, broker=broker)
    _signal_then_fill(loop, clock)
    types = [event.event_type for event in journal.load()]
    assert "REJECT" in types
    assert loop.ledger.get_position("AAPL").qty_units == 0


def test_e2e_duplicate_signal(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    signal = buy_signal(asof_ts_us=CLOSE_US)
    loop, broker, journal, halt = _make(tmp_path, clock, signals=StaticSignal(signal))
    loop.start()
    loop.run_once()
    loop2, broker, journal, _halt = _make(
        tmp_path,
        clock,
        broker=broker,
        journal=journal,
        halt=halt,
        signals=StaticSignal(signal),
    )
    loop2.start()
    loop2.run_once()
    intents = [event for event in journal.load() if event.event_type == "ORDER_INTENT"]
    assert len(intents) == 1
    clock.now = AT_OPEN
    loop2.run_once()
    assert len(broker.orders) == 1


@pytest.mark.parametrize(
    "crash_at",
    ("after_intent_before_send", "after_send_before_ack", "after_ack"),
)
def test_e2e_crash_restart_has_zero_duplicate_client_order_ids(
    tmp_path: Path, crash_at: str
) -> None:
    clock = MutableClock(AFTER_CLOSE)
    journal = InMemoryPaperJournal()
    broker = FakeBroker()
    halt = PaperHaltController(InMemoryHaltStore(), halt_file=tmp_path / "HALT")
    loop, broker, journal, halt = _make(
        tmp_path,
        clock,
        broker=broker,
        journal=journal,
        halt=halt,
        crash_at=crash_at,
    )
    loop.start()
    if crash_at == "after_intent_before_send":
        with pytest.raises(InjectedCrash):
            loop.run_once()
        clock.now = AT_OPEN
    else:
        loop.run_once()
        clock.now = AT_OPEN
        with pytest.raises(InjectedCrash):
            loop.run_once()
    restarted, broker, journal, _halt = _make(
        tmp_path,
        clock,
        broker=broker,
        journal=journal,
        halt=halt,
        signals=StaticSignal(buy_signal(asof_ts_us=CLOSE_US)),
    )
    restarted.start()
    restarted.run_once()
    assert len(broker.submit_ids) == len(set(broker.submit_ids))
    assert len(broker.orders) == 1
    assert len(broker.submit_ids) <= 1 or len(set(broker.submit_ids)) == 1


def test_e2e_mismatch_halts(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, halt = _make(tmp_path, clock)
    _signal_then_fill(loop, clock)
    broker.positions["AAPL"] = 0
    clock.now = utc_us_to_datetime(OPEN_US + 400_000_000)
    with pytest.raises(Exception, match="reconciliation"):
        loop.run_once()
    assert halt.is_halted() is True
    assert halt.entries_blocked() is True


def test_e2e_operator_halt_and_resume(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, halt = _make(tmp_path, clock)
    loop.start()
    halt.halt("stop", source="operator")
    loop.run_once()
    assert journal.load() == ()
    halt.resume("go")
    loop.run_once()
    assert journal.load()[0].event_type == "ORDER_INTENT"
    clock.now = AT_OPEN
    loop.run_once()
    assert len(broker.orders) == 1


def test_e2e_heartbeat_advances(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, _broker, _journal, _halt = _make(tmp_path, clock)
    loop.start()
    first = read_heartbeat(tmp_path / "heartbeat.json")
    loop.run_once()
    second = read_heartbeat(tmp_path / "heartbeat.json")
    assert int(second["heartbeat_seq"]) > int(first["heartbeat_seq"])
    assert second["mlflow_run_id"] == "mlflow-e2e"
