"""Paper loop invariants, cadence, halt, clock, and risk exits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.paper.halt import InMemoryHaltStore, PaperHaltController
from jev_trading_lab.paper.journal import InMemoryPaperJournal, fold_journal
from jev_trading_lab.paper.loop import (
    InjectedCrash,
    PaperLoop,
    PaperLoopConfig,
    PaperLoopError,
    require_utc_clock,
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
    sell_signal,
)

SESSION = datetime(2026, 12, 8, tzinfo=UTC).date()
CALENDAR = XnysCalendar()
CLOSE_US = CALENDAR.official_close_us(SESSION)
NEXT_SESSION = CALENDAR.session_dates_strictly_after(SESSION, count=1)[0]
OPEN_US = CALENDAR.official_open_us(NEXT_SESSION)
AFTER_CLOSE = utc_us_to_datetime(CLOSE_US + 60_000_000)
AT_OPEN = utc_us_to_datetime(OPEN_US + 60_000_000)
RUN_ID = "mlflow-run-loop"


def _loop(
    tmp_path: Path,
    *,
    clock: MutableClock,
    broker: FakeBroker | None = None,
    quotes: FixtureQuotes | None = None,
    signals: object | None = None,
    journal: InMemoryPaperJournal | None = None,
    halt: PaperHaltController | None = None,
    crash_at: str | None = None,
    risk: DeterministicRiskLayer | None = None,
    reconcile_interval_s: int = 300,
) -> tuple[PaperLoop, FakeBroker, InMemoryPaperJournal, PaperHaltController]:
    resolved_broker = broker if broker is not None else FakeBroker()
    resolved_journal = journal if journal is not None else InMemoryPaperJournal()
    resolved_halt = (
        halt
        if halt is not None
        else PaperHaltController(InMemoryHaltStore(), halt_file=tmp_path / "HALT")
    )
    resolved_quotes = quotes if quotes is not None else FixtureQuotes(clock)
    resolved_signals = (
        signals
        if signals is not None
        else StaticSignal(buy_signal(asof_ts_us=CLOSE_US))
    )
    loop = PaperLoop(
        config=PaperLoopConfig(
            symbols=("AAPL",),
            strategy_id="strat-1",
            mlflow_run_id=RUN_ID,
            heartbeat_path=tmp_path / "heartbeat.json",
            crash_at=crash_at,  # type: ignore[arg-type]
            poll_interval_s=0,
            reconcile_interval_s=reconcile_interval_s,
        ),
        clock=clock,
        quotes=resolved_quotes,
        signals=resolved_signals,  # type: ignore[arg-type]
        broker=resolved_broker,
        journal=resolved_journal,
        halt=resolved_halt,
        risk=risk if risk is not None else DeterministicRiskLayer(RiskConfig()),
        calendar=CALENDAR,
        sleeper=lambda _seconds: None,
    )
    return loop, resolved_broker, resolved_journal, resolved_halt


def test_non_utc_clock_is_rejected() -> None:
    eastern = timezone(timedelta(hours=-5))
    with pytest.raises(ValueError, match="UTC"):
        require_utc_clock(lambda: datetime(2026, 12, 8, 16, 0, tzinfo=eastern))


def test_shared_clock_is_used_by_quotes(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    quotes = FixtureQuotes(clock)
    loop, _broker, _journal, _halt = _loop(tmp_path, clock=clock, quotes=quotes)
    loop.start()
    loop.run_once()
    assert quotes.clock_ids
    assert all(clock_id == id(clock) for clock_id in quotes.clock_ids)


def test_start_refuses_unreachable_broker(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = FakeBroker()
    broker.unreachable = True
    loop, _broker, _journal, _halt = _loop(tmp_path, clock=clock, broker=broker)
    with pytest.raises(PaperLoopError, match="unreachable"):
        loop.start()


def test_start_refuses_reconcile_mismatch(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = FakeBroker()
    broker.positions["AAPL"] = QTY
    loop, _broker, _journal, halt = _loop(tmp_path, clock=clock, broker=broker)
    with pytest.raises(PaperLoopError, match="reconciliation"):
        loop.start()
    assert halt.is_halted() is True


def test_client_order_id_is_journaled_before_submit(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, _halt = _loop(
        tmp_path, clock=clock, crash_at="after_intent_before_send"
    )
    loop.start()
    with pytest.raises(InjectedCrash):
        loop.run_once()
    events = journal.load()
    assert events[0].event_type == "ORDER_INTENT"
    assert events[0].client_order_id
    assert events[0].mlflow_run_id == RUN_ID
    assert broker.submit_ids == []
    clock.now = AT_OPEN
    restarted, broker, journal, _halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        signals=StaticSignal(buy_signal(asof_ts_us=CLOSE_US)),
    )
    restarted.start()
    restarted.run_once()
    assert broker.submit_ids == [events[0].client_order_id]
    assert len(set(broker.submit_ids)) == 1


def test_unresolved_intent_is_looked_up_never_blindly_resent(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    journal = InMemoryPaperJournal()
    broker = FakeBroker()
    loop, broker, journal, halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        crash_at="after_send_before_ack",
    )
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    with pytest.raises(InjectedCrash):
        loop.run_once()
    assert len(broker.submit_ids) == 1
    restarted, broker, journal, _halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        halt=halt,
        signals=StaticSignal(buy_signal(asof_ts_us=CLOSE_US)),
    )
    restarted.start()
    restarted.run_once()
    assert broker.submit_ids == [broker.submit_ids[0]]
    assert len(broker.orders) == 1


def test_approved_sell_cannot_exceed_sellable_qty(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, _halt = _loop(tmp_path, clock=clock)
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    assert fold_journal(journal.load()).positions_quantity_micros["AAPL"] == QTY

    clock.now = utc_us_to_datetime(
        CALENDAR.official_close_us(NEXT_SESSION) + 60_000_000
    )
    sell = sell_signal(
        asof_ts_us=CALENDAR.official_close_us(NEXT_SESSION), signal_id="sig-sell-1"
    )
    loop2, broker, journal, halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        signals=StaticSignal(sell),
    )
    loop2.start()
    loop2.run_once()
    pending = fold_journal(journal.load())
    sell_orders = [order for order in pending.orders.values() if order.side == "SELL"]
    assert sell_orders
    assert sell_orders[0].quantity_micros <= QTY

    oversized = sell_signal(
        asof_ts_us=CALENDAR.official_close_us(NEXT_SESSION), signal_id="sig-sell-2"
    )
    loop3, _broker, journal, _halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        halt=halt,
        signals=StaticSignal(oversized),
    )
    loop3.start()
    loop3.run_once()
    state = fold_journal(journal.load())
    pending_sells = [
        order
        for order in state.orders.values()
        if order.side == "SELL" and order.remaining_quantity_micros
    ]
    reserved = sum(order.remaining_quantity_micros for order in pending_sells)
    held = state.positions_quantity_micros.get("AAPL", 0)
    assert reserved <= held


def test_stale_quote_allows_risk_reducing_sell_and_blocks_buy(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, halt = _loop(tmp_path, clock=clock)
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()

    clock.now = utc_us_to_datetime(
        CALENDAR.official_close_us(NEXT_SESSION) + 60_000_000
    )
    stale_quotes = FixtureQuotes(clock, stale=True)
    sell_loop, broker, journal, halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        halt=halt,
        quotes=stale_quotes,
        signals=StaticSignal(
            sell_signal(asof_ts_us=CALENDAR.official_close_us(NEXT_SESSION))
        ),
    )
    sell_loop.start()
    sell_loop.run_once()
    sells = [
        event
        for event in journal.load()
        if event.event_type == "ORDER_INTENT" and event.side == "SELL"
    ]
    assert sells

    buy_loop, _broker, journal, _halt = _loop(
        tmp_path,
        clock=clock,
        broker=broker,
        journal=journal,
        halt=halt,
        quotes=FixtureQuotes(clock, stale=True),
        signals=StaticSignal(
            buy_signal(
                asof_ts_us=CALENDAR.official_close_us(NEXT_SESSION),
                signal_id="sig-buy-stale",
            )
        ),
    )
    before = len(
        [event for event in journal.load() if event.event_type == "ORDER_INTENT"]
    )
    buy_loop.start()
    buy_loop.run_once()
    after = len(
        [event for event in journal.load() if event.event_type == "ORDER_INTENT"]
    )
    assert after == before


def test_operator_halt_blocks_entries_within_one_poll(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, halt = _loop(tmp_path, clock=clock)
    loop.start()
    halt.halt("operator", source="operator")
    loop.run_once()
    assert journal.load() == ()
    assert broker.submit_ids == []
    halt.resume("resume")
    loop.run_once()
    assert journal.load()[0].event_type == "ORDER_INTENT"


def test_resume_reconciles_before_first_entry(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, halt = _loop(
        tmp_path, clock=clock, reconcile_interval_s=3600
    )
    loop.start()
    halt.halt("operator", source="operator")
    loop.run_once()
    halt.resume("resume")
    broker.positions["AAPL"] = QTY
    with pytest.raises(PaperLoopError, match="reconciliation"):
        loop.run_once()
    assert halt.is_halted() is True
    assert journal.load() == ()
    assert broker.submit_ids == []


def test_loop_treats_identical_journal_append_as_success(tmp_path: Path) -> None:
    from jev_trading_lab.paper.journal import PaperOrderEvent

    class IdempotentJournal(InMemoryPaperJournal):
        def append(self, event: PaperOrderEvent) -> PaperOrderEvent:
            loaded = self.load()
            if loaded:
                last = loaded[-1]
                if (
                    last.event_type == event.event_type
                    and last.client_order_id == event.client_order_id
                    and last.filled_quantity_micros == event.filled_quantity_micros
                    and last.quantity_micros == event.quantity_micros
                    and last.symbol == event.symbol
                    and last.side == event.side
                ):
                    return last
            return super().append(event)

    clock = MutableClock(AFTER_CLOSE)
    journal = IdempotentJournal()
    loop, broker, _journal, _halt = _loop(tmp_path, clock=clock, journal=journal)
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    filled = journal.load()
    assert any(event.event_type == "FILL" for event in filled)
    assert broker.submit_ids
    loop.run_once()
    assert fold_journal(journal.load()).orders
