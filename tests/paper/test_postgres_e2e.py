"""Postgres-backed paper-loop crash recovery against a fake broker."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.broker.alpaca_paper import BrokerRejectError
from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.paper.halt import PaperHaltController, PostgresHaltStore
from jev_trading_lab.paper.journal import PostgresPaperJournal, fold_journal
from jev_trading_lab.paper.loop import InjectedCrash, PaperLoop, PaperLoopConfig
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

DSN = os.environ.get("TRADER_PG_DSN")
SQL_001 = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
SQL_002 = Path(__file__).parents[2] / "migrations" / "002_paper_risk_state.sql"
SQL_003 = Path(__file__).parents[2] / "migrations" / "003_paper_journal.sql"
SQL_004 = Path(__file__).parents[2] / "migrations" / "004_paper_equity_state.sql"
SESSION = datetime(2026, 12, 8, tzinfo=UTC).date()
CALENDAR = XnysCalendar()
CLOSE_US = CALENDAR.official_close_us(SESSION)
NEXT_SESSION = CALENDAR.session_dates_strictly_after(SESSION, count=1)[0]
OPEN_US = CALENDAR.official_open_us(NEXT_SESSION)
AFTER_CLOSE = utc_us_to_datetime(CLOSE_US + 60_000_000)
AT_OPEN = utc_us_to_datetime(OPEN_US + 60_000_000)


class RecordingBroker(FakeBroker):
    """Fake broker that records client_order_id lookups across restarts."""

    def __init__(self) -> None:
        super().__init__()
        self.lookups: list[tuple[str, bool]] = []

    def get_order_by_client_id(self, client_order_id: str):  # type: ignore[no-untyped-def]
        try:
            order = super().get_order_by_client_id(client_order_id)
        except BrokerRejectError:
            self.lookups.append((client_order_id, False))
            raise
        self.lookups.append((client_order_id, True))
        return order


def _target(database: str) -> str:
    assert DSN is not None
    head, _slash, _database = DSN.rpartition("/")
    return f"{head}/{database}"


def _psql(database: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", _target(database), "-v", "ON_ERROR_STOP=1", "-tAc", sql],
        check=False,
        capture_output=True,
        text=True,
    )


def _apply(database: str, sql_path: Path) -> None:
    applied = subprocess.run(
        ["psql", _target(database), "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr


@pytest.fixture
def database() -> str:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = "paper_loop_e2e"
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    for sql_path in (SQL_001, SQL_002, SQL_003, SQL_004):
        _apply(name, sql_path)
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _loop(
    tmp_path: Path,
    clock: MutableClock,
    database: str,
    broker: RecordingBroker,
    *,
    crash_at: str | None = None,
) -> PaperLoop:
    dsn = _target(database)
    return PaperLoop(
        config=PaperLoopConfig(
            symbols=("AAPL",),
            strategy_id="strat-1",
            mlflow_run_id="mlflow-pg-e2e",
            heartbeat_path=tmp_path / "heartbeat.json",
            crash_at=crash_at,  # type: ignore[arg-type]
            poll_interval_s=0,
        ),
        clock=clock,
        quotes=FixtureQuotes(clock),
        signals=StaticSignal(buy_signal(asof_ts_us=CLOSE_US)),
        broker=broker,
        journal=PostgresPaperJournal(dsn),
        halt=PaperHaltController(PostgresHaltStore(dsn), halt_file=tmp_path / "HALT"),
        risk=DeterministicRiskLayer(RiskConfig()),
        calendar=CALENDAR,
        sleeper=lambda _seconds: None,
    )


def _assert_journal_matches_broker(database: str, broker: RecordingBroker) -> None:
    events = PostgresPaperJournal(_target(database)).load()
    event_ids = [event.event_id for event in events]
    assert event_ids == list(range(1, len(events) + 1))
    for event in events:
        assert event.client_order_id
        assert event.mlflow_run_id == "mlflow-pg-e2e"
        assert event.quantity_micros > 0
    state = fold_journal(events)
    broker_positions = {symbol: qty for symbol, qty in broker.positions.items() if qty}
    assert dict(state.positions_quantity_micros) == broker_positions
    for client_order_id, order in state.orders.items():
        broker_order = broker.orders.get(client_order_id)
        if order.status == "ORDER_INTENT":
            assert broker_order is None
            continue
        assert broker_order is not None
        assert order.filled_quantity_micros == broker_order.filled_quantity_micros


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_crash_after_intent_before_send_looks_up_and_does_not_duplicate(
    database: str, tmp_path: Path
) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = RecordingBroker()
    loop = _loop(tmp_path, clock, database, broker, crash_at="after_intent_before_send")
    loop.start()
    with pytest.raises(InjectedCrash):
        loop.run_once()
    crashed = PostgresPaperJournal(_target(database)).load()
    assert [event.event_type for event in crashed] == ["ORDER_INTENT"]
    client_order_id = crashed[0].client_order_id
    assert broker.orders == {}
    assert broker.submit_ids == []

    clock.now = AT_OPEN
    restarted = _loop(tmp_path, clock, database, broker)
    restarted.start()
    restarted.run_once()

    assert (client_order_id, False) in broker.lookups
    assert broker.submit_ids == [client_order_id]
    assert list(broker.orders) == [client_order_id]
    recovered = PostgresPaperJournal(_target(database)).load()
    assert recovered[0].client_order_id == client_order_id
    assert {event.client_order_id for event in recovered} == {client_order_id}
    assert "ORDER_ACK" in {event.event_type for event in recovered}
    assert "FILL" in {event.event_type for event in recovered}
    _assert_journal_matches_broker(database, broker)
    assert fold_journal(recovered).positions_quantity_micros["AAPL"] == QTY


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_crash_after_send_before_ack_recovers_via_lookup(
    database: str, tmp_path: Path
) -> None:
    clock = MutableClock(AFTER_CLOSE)
    broker = RecordingBroker()
    loop = _loop(tmp_path, clock, database, broker)
    loop.start()
    loop.run_once()
    clock.now = AT_OPEN
    crashing = _loop(
        tmp_path, clock, database, broker, crash_at="after_send_before_ack"
    )
    with pytest.raises(InjectedCrash):
        crashing.run_once()
    crashed = PostgresPaperJournal(_target(database)).load()
    assert [event.event_type for event in crashed] == ["ORDER_INTENT"]
    client_order_id = crashed[0].client_order_id
    assert broker.submit_ids == [client_order_id]
    assert client_order_id in broker.orders

    restarted = _loop(tmp_path, clock, database, broker)
    restarted.start()
    restarted.run_once()

    assert (client_order_id, True) in broker.lookups
    assert broker.submit_ids == [client_order_id]
    recovered = PostgresPaperJournal(_target(database)).load()
    types = [event.event_type for event in recovered]
    assert types[0] == "ORDER_INTENT"
    assert "ORDER_ACK" in types
    assert "FILL" in types
    assert {event.client_order_id for event in recovered} == {client_order_id}
    _assert_journal_matches_broker(database, broker)
    assert fold_journal(recovered).positions_quantity_micros["AAPL"] == QTY
