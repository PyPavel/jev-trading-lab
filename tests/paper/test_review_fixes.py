"""Regression tests for P4-4b review must-fix items."""

from __future__ import annotations

import stat
from datetime import UTC, datetime
from pathlib import Path

from jev_trading_lab.broker.adapter import BrokerRejectReason
from jev_trading_lab.broker.alpaca_paper import (
    BrokerOrderAbsentError,
    BrokerRejectError,
)
from jev_trading_lab.broker.http import BrokerTimeoutError
from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.ledger import PortfolioLedger
from jev_trading_lab.paper.halt import InMemoryHaltStore, PaperHaltController
from jev_trading_lab.paper.journal import InMemoryPaperJournal
from jev_trading_lab.paper.loop import PaperLoop, PaperLoopConfig
from jev_trading_lab.risk.contracts import Signal, SignalSide
from jev_trading_lab.risk.layer import DeterministicRiskLayer, RiskConfig
from jev_trading_lab.stocks.calendar import XnysCalendar
from tests.paper.fakes import (
    PRICE,
    QTY,
    FakeBroker,
    FixtureQuotes,
    MutableClock,
    StaticSignal,
)

SESSION = datetime(2026, 12, 8, tzinfo=UTC).date()
CALENDAR = XnysCalendar()
CLOSE_US = CALENDAR.official_close_us(SESSION)
NEXT_SESSION = CALENDAR.session_dates_strictly_after(SESSION, count=1)[0]
OPEN_US = CALENDAR.official_open_us(NEXT_SESSION)
DAY2_CLOSE_US = CALENDAR.official_close_us(NEXT_SESSION)
DAY3 = CALENDAR.session_dates_strictly_after(NEXT_SESSION, count=1)[0]
DAY3_OPEN_US = CALENDAR.official_open_us(DAY3)
AFTER_CLOSE = utc_us_to_datetime(CLOSE_US + 60_000_000)
AT_OPEN = utc_us_to_datetime(OPEN_US + 60_000_000)
AFTER_DAY2_CLOSE = utc_us_to_datetime(DAY2_CLOSE_US + 60_000_000)
AT_DAY3_OPEN = utc_us_to_datetime(DAY3_OPEN_US + 60_000_000)


class TimeoutAfterFillBroker(FakeBroker):
    def submit_order(self, request):  # type: ignore[no-untyped-def]
        super().submit_order(request)
        raise BrokerTimeoutError("submit timed out")


class AbsentSubmitBroker(FakeBroker):
    def submit_order(self, request):  # type: ignore[no-untyped-def]
        self._ready()
        self.submit_ids.append(request.client_order_id)
        raise BrokerOrderAbsentError(request.client_order_id)


class SteppingFillBroker(FakeBroker):
    def __init__(self) -> None:
        super().__init__()
        self.fill_on_submit = False
        self._steps = [
            (QTY, 100_000_000),
            (2 * QTY, 105_000_000),
        ]

    def submit_order(self, request):  # type: ignore[no-untyped-def]
        super().submit_order(request)
        return self._advance(request.client_order_id)

    def get_order_by_client_id(self, client_order_id: str):  # type: ignore[no-untyped-def]
        self._ready()
        order = self.orders.get(client_order_id)
        if order is None:
            raise BrokerRejectError(BrokerRejectReason.NOT_FOUND, status_code=404)
        return order

    def advance(self) -> None:
        if not self.orders:
            return
        client_order_id = next(iter(self.orders))
        self._advance(client_order_id)

    def _advance(self, client_order_id: str):  # type: ignore[no-untyped-def]
        from jev_trading_lab.broker.adapter import (
            BrokerOrder,
            BrokerOrderStatus,
            Fill,
        )

        current = self.orders[client_order_id]
        if not self._steps:
            return current
        filled, avg = self._steps.pop(0)
        delta = filled - current.filled_quantity_micros
        if delta > 0:
            signed = delta
            self.positions[current.symbol] = (
                self.positions.get(current.symbol, 0) + signed
            )
        status = (
            BrokerOrderStatus.FILLED
            if filled == current.quantity_micros
            else BrokerOrderStatus.PARTIALLY_FILLED
        )
        order = BrokerOrder(
            broker_order_id=current.broker_order_id,
            client_order_id=current.client_order_id,
            symbol=current.symbol,
            side=current.side,
            status=status,
            quantity_micros=current.quantity_micros,
            filled_quantity_micros=filled,
            avg_fill_price_micros=avg,
            fills=(Fill(quantity_micros=filled, price_micros=avg),),
        )
        self.orders[client_order_id] = order
        return order


def _loop(
    tmp_path: Path,
    clock: MutableClock,
    *,
    broker: FakeBroker | None = None,
    quotes: FixtureQuotes | None = None,
    journal: InMemoryPaperJournal | None = None,
    halt: PaperHaltController | None = None,
    equity_store: object | None = None,
    alerts: list[str] | None = None,
    quantity_micros: int = QTY,
) -> tuple[
    PaperLoop, FakeBroker, InMemoryPaperJournal, PaperHaltController, FixtureQuotes
]:
    resolved_broker = broker if broker is not None else FakeBroker()
    resolved_journal = journal if journal is not None else InMemoryPaperJournal()
    resolved_halt = (
        halt
        if halt is not None
        else PaperHaltController(InMemoryHaltStore(), halt_file=tmp_path / "HALT")
    )
    resolved_quotes = quotes if quotes is not None else FixtureQuotes(clock)
    loop = PaperLoop(
        config=PaperLoopConfig(
            symbols=("AAPL",),
            strategy_id="strat-1",
            mlflow_run_id="mlflow-review",
            heartbeat_path=tmp_path / "heartbeat.json",
            poll_interval_s=0,
        ),
        clock=clock,
        quotes=resolved_quotes,
        signals=StaticSignal(
            Signal(
                symbol="AAPL",
                side=SignalSide.BUY,
                asof_ts_us=CLOSE_US,
                strategy_id="strat-1",
                signal_id="sig-buy",
                quantity_micros=quantity_micros,
            )
        ),
        broker=resolved_broker,
        journal=resolved_journal,
        halt=resolved_halt,
        risk=DeterministicRiskLayer(RiskConfig()),
        calendar=CALENDAR,
        sleeper=lambda _seconds: None,
        equity_store=equity_store,  # type: ignore[arg-type]
        alert_hook=(alerts.append if alerts is not None else None),
    )
    return loop, resolved_broker, resolved_journal, resolved_halt, resolved_quotes


def test_halt_blocks_queued_buy_at_next_open(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, broker, journal, halt, _quotes = _loop(tmp_path, clock)
    loop.start()
    loop.run_once()
    assert journal.load()[0].event_type == "ORDER_INTENT"
    halt.halt("overnight", source="operator")
    clock.now = AT_OPEN
    loop.run_once()
    assert broker.submit_ids == []
    assert broker.orders == {}


def test_timeout_after_fill_recovers_via_lookup_without_halt(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = TimeoutAfterFillBroker()
    alerts: list[str] = []
    loop, broker, journal, halt, _quotes = _loop(
        tmp_path, clock, broker=broker, alerts=alerts
    )
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    types = [event.event_type for event in journal.load()]
    assert "REJECT" not in types
    assert "ORDER_ACK" in types
    assert "FILL" in types
    assert halt.is_halted() is False
    assert alerts == []
    assert loop.ledger.get_position("AAPL").qty_units == QTY
    assert broker.positions["AAPL"] == QTY
    assert len(broker.submit_ids) == 1


def test_absent_submit_latches_halt_and_does_not_resend(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = AbsentSubmitBroker()
    alerts: list[str] = []
    loop, broker, journal, halt, _quotes = _loop(
        tmp_path, clock, broker=broker, alerts=alerts
    )
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    assert halt.is_halted() is True
    assert alerts
    assert len(broker.submit_ids) == 1
    loop.run_once()
    assert len(broker.submit_ids) == 1
    assert "REJECT" not in [event.event_type for event in journal.load()]


def test_partial_fill_uses_marginal_price_for_cost_basis(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = SteppingFillBroker()
    loop, broker, journal, _halt, _quotes = _loop(
        tmp_path, clock, broker=broker, quantity_micros=2 * QTY
    )
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    assert loop.ledger.get_position("AAPL").qty_units == QTY
    assert loop.ledger.get_position("AAPL").cost_basis_micros == 100_000_000
    broker.advance()
    loop.run_once()
    position = loop.ledger.get_position("AAPL")
    assert position.qty_units == 2 * QTY
    assert position.cost_basis_micros == 210_000_000
    fills = [event for event in journal.load() if event.event_type == "FILL"]
    assert fills[-1].price_micros == 110_000_000


def test_apply_broker_fill_replay_is_noop() -> None:
    ledger = PortfolioLedger(1_000_000_000)
    first = ledger.apply_broker_fill(
        client_order_id="cid-1",
        instrument_id="AAPL",
        side="BUY",
        qty_units=QTY,
        px_micros=PRICE,
        asof_ts=1_760_000_000_000_000,
        cum_filled_units=QTY,
    )
    cash = ledger.cash_micros
    replay = ledger.apply_broker_fill(
        client_order_id="cid-1",
        instrument_id="AAPL",
        side="BUY",
        qty_units=QTY,
        px_micros=PRICE,
        asof_ts=1_760_000_000_000_000,
        cum_filled_units=QTY,
    )
    assert replay.fill_id == first.fill_id
    assert ledger.cash_micros == cash
    assert ledger.get_position("AAPL").qty_units == QTY


def test_restart_restores_peak_and_day_start_equity(tmp_path: Path) -> None:
    from jev_trading_lab.paper.equity import InMemoryEquityStore

    clock = MutableClock(AFTER_CLOSE)
    store = InMemoryEquityStore()
    loop, broker, journal, halt, quotes = _loop(tmp_path, clock, equity_store=store)
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    loop._peak_equity_micros = 200_000_000_000
    loop._day_start_equity_micros = 150_000_000_000
    loop._persist_equity(loop.now_us())
    restarted, _broker, _journal, _halt, _quotes = _loop(
        tmp_path,
        clock,
        broker=broker,
        journal=journal,
        halt=halt,
        quotes=quotes,
        equity_store=store,
    )
    restarted.start()
    assert restarted.peak_equity_micros == 200_000_000_000
    assert restarted.day_start_equity_micros == 150_000_000_000
    state = restarted._risk_state(quotes.get_snapshot("AAPL"))
    assert state.peak_equity_micros == 200_000_000_000
    assert state.day_start_equity_micros == 150_000_000_000


def test_new_session_rolls_day_start_equity(tmp_path: Path) -> None:
    from jev_trading_lab.paper.equity import InMemoryEquityStore

    clock = MutableClock(AFTER_CLOSE)
    store = InMemoryEquityStore()
    loop, _broker, _journal, _halt, quotes = _loop(tmp_path, clock, equity_store=store)
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    loop.run_once()
    loop._day_start_equity_micros = 150_000_000_000
    loop._persist_equity(loop.now_us())
    clock.now = AT_DAY3_OPEN
    loop.run_once()
    current = loop._risk_state(quotes.get_snapshot("AAPL")).equity_micros
    assert loop.day_start_equity_micros == current
    assert loop.day_start_equity_micros != 150_000_000_000


def test_halt_after_close_does_not_requote_every_tick(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    quotes = FixtureQuotes(clock)
    loop, _broker, _journal, halt, quotes = _loop(tmp_path, clock, quotes=quotes)
    loop.start()
    halt.halt("stop", source="operator")
    loop.run_once()
    first = quotes.calls
    loop.run_once()
    assert quotes.calls == first


def test_heartbeat_is_private_atomic_replace(tmp_path: Path) -> None:
    clock = MutableClock(AFTER_CLOSE)
    loop, _broker, _journal, _halt, _quotes = _loop(tmp_path, clock)
    loop.start()
    path = tmp_path / "heartbeat.json"
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600
    assert path.is_file()
    assert not path.is_symlink()
