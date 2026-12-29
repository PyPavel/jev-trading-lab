from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from jev_trading_lab.risk import (
    MICRO,
    DeterministicRiskLayer,
    PortfolioRiskState,
    QuoteSnapshot,
    RiskRejectionReason,
    RiskStatus,
    Signal,
    SignalSide,
)
from jev_trading_lab.risk.state_store import (
    DuplicateClientOrderIdError,
    InMemoryRiskStateStore,
    PostgresRiskStateStore,
    StoredHaltEvent,
)

NOW_US = 1_760_000_000_000_000
EQUITY_100K = 100_000 * MICRO
PRICE_100 = 100 * MICRO
DSN = os.environ.get("TRADER_PG_DSN")
SQL_001 = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
SQL_002 = Path(__file__).parents[2] / "migrations" / "002_paper_risk_state.sql"


def _state(
    *,
    equity_micros: int = EQUITY_100K,
    peak_equity_micros: int | None = None,
    day_start_equity_micros: int | None = None,
    positions: dict[str, int] | None = None,
    quantities: dict[str, int] | None = None,
) -> PortfolioRiskState:
    return PortfolioRiskState(
        equity_micros=equity_micros,
        peak_equity_micros=(
            equity_micros if peak_equity_micros is None else peak_equity_micros
        ),
        day_start_equity_micros=(
            equity_micros
            if day_start_equity_micros is None
            else day_start_equity_micros
        ),
        positions_notional_micros={} if positions is None else positions,
        positions_quantity_micros={} if quantities is None else quantities,
    )


def _quote(
    *, quote_ts_us: int = NOW_US, price_micros: int = PRICE_100
) -> QuoteSnapshot:
    return QuoteSnapshot(
        symbol="AAPL",
        price_micros=price_micros,
        quote_ts_us=quote_ts_us,
        source="test_feed",
    )


def _signal(
    *,
    side: SignalSide = SignalSide.BUY,
    signal_id: str = "sig-001",
    target_notional_micros: int | None = 5_000 * MICRO,
    quantity_micros: int | None = None,
) -> Signal:
    return Signal(
        symbol="AAPL",
        side=side,
        asof_ts_us=NOW_US,
        strategy_id="strat-1",
        signal_id=signal_id,
        target_notional_micros=target_notional_micros,
        quantity_micros=quantity_micros,
    )


def _halted_state() -> PortfolioRiskState:
    return _state(
        equity_micros=90_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=90_000 * MICRO,
        positions={"AAPL": 8_000 * MICRO},
        quantities={"AAPL": 80 * MICRO},
    )


def test_in_memory_restart_keeps_latched_halt_until_reset() -> None:
    store = InMemoryRiskStateStore()
    layer = DeterministicRiskLayer(store=store)
    verdict = layer.evaluate(
        _signal(signal_id="halt-1"),
        _halted_state(),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert verdict.status is RiskStatus.HALTED
    restarted = DeterministicRiskLayer(store=store)
    assert restarted.is_halted is True
    blocked = restarted.evaluate(
        _signal(signal_id="halt-2"),
        _state(equity_micros=99_000 * MICRO, peak_equity_micros=EQUITY_100K),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert blocked.status is RiskStatus.HALTED
    restarted.reset_halt("operator review", reset_ts_us=NOW_US + 1)
    cleared = DeterministicRiskLayer(store=store)
    assert cleared.is_halted is False


def test_in_memory_restart_dedups_approved_client_order_id() -> None:
    store = InMemoryRiskStateStore()
    layer = DeterministicRiskLayer(store=store)
    signal = _signal(signal_id="dup-restart")
    first = layer.evaluate(signal, _state(), _quote(), now_ts_us=NOW_US)
    assert first.status is RiskStatus.APPROVED
    restarted = DeterministicRiskLayer(store=store)
    second = restarted.evaluate(signal, _state(), _quote(), now_ts_us=NOW_US)
    assert second.status is RiskStatus.REJECTED
    assert second.reasons == (RiskRejectionReason.DUPLICATE_SIGNAL,)


def test_store_failure_never_approves() -> None:
    store = InMemoryRiskStateStore()
    store.fail_persist = True
    layer = DeterministicRiskLayer(store=store)
    verdict = layer.evaluate(
        _signal(signal_id="store-fail"),
        _state(),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.approved is False
    assert verdict.reasons == (RiskRejectionReason.RISK_STATE_UNAVAILABLE,)
    assert layer.has_approved_client_order_id(verdict.client_order_id) is False


def _race_two_workers(store: InMemoryRiskStateStore | PostgresRiskStateStore) -> None:
    first = DeterministicRiskLayer(store=store)
    second = DeterministicRiskLayer(store=store)
    signal = _signal(signal_id="race-dup")
    approved = first.evaluate(signal, _state(), _quote(), now_ts_us=NOW_US)
    assert approved.status is RiskStatus.APPROVED
    duplicate = second.evaluate(signal, _state(), _quote(), now_ts_us=NOW_US)
    assert duplicate.status is RiskStatus.REJECTED
    assert duplicate.reasons == (RiskRejectionReason.DUPLICATE_SIGNAL,)
    later = second.evaluate(
        _signal(signal_id="race-later"),
        _state(),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert later.status is RiskStatus.APPROVED


def test_in_memory_duplicate_persist_race_returns_duplicate_signal() -> None:
    store = InMemoryRiskStateStore()
    _race_two_workers(store)
    with pytest.raises(DuplicateClientOrderIdError):
        store.persist_approved_order(
            next(iter(store.load().approved_client_order_ids)),
            approved_quantity_micros=1,
            approved_notional_micros=1,
            asof_ts_us=NOW_US,
        )


def test_store_load_failure_never_approves() -> None:
    store = InMemoryRiskStateStore()
    store.fail_load = True
    layer = DeterministicRiskLayer(store=store)
    verdict = layer.evaluate(
        _signal(signal_id="store-load-fail"),
        _state(),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert verdict.status is RiskStatus.REJECTED
    assert verdict.reasons == (RiskRejectionReason.RISK_STATE_UNAVAILABLE,)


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


def _fail(database: str, sql: str, match: str) -> None:
    result = _psql(database, sql)
    assert result.returncode != 0, result.stdout
    assert match in result.stderr


@pytest.fixture(scope="module")
def database() -> str:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = "paper_risk_state_guard"
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    for sql_path in (SQL_001, SQL_002):
        applied = subprocess.run(
            ["psql", _target(name), "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert applied.returncode == 0, applied.stderr
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_restart_keeps_halt_and_dedups_approved_id(database: str) -> None:
    store = PostgresRiskStateStore(_target(database))
    layer = DeterministicRiskLayer(store=store)
    halt = layer.evaluate(
        _signal(signal_id="pg-halt"),
        _halted_state(),
        _quote(),
        now_ts_us=NOW_US,
    )
    assert halt.status is RiskStatus.HALTED
    restarted = DeterministicRiskLayer(store=PostgresRiskStateStore(_target(database)))
    assert restarted.is_halted is True
    restarted.reset_halt("pg operator reset", reset_ts_us=NOW_US + 5)
    recovered = _state(
        equity_micros=99_000 * MICRO,
        peak_equity_micros=EQUITY_100K,
        day_start_equity_micros=99_000 * MICRO,
    )
    approved = restarted.evaluate(
        _signal(signal_id="pg-approve"),
        recovered,
        _quote(),
        now_ts_us=NOW_US + 5,
    )
    assert approved.status is RiskStatus.APPROVED
    again = DeterministicRiskLayer(store=PostgresRiskStateStore(_target(database)))
    dup = again.evaluate(
        _signal(signal_id="pg-approve"),
        recovered,
        _quote(),
        now_ts_us=NOW_US + 5,
    )
    assert dup.status is RiskStatus.REJECTED
    assert dup.reasons == (RiskRejectionReason.DUPLICATE_SIGNAL,)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_duplicate_persist_race_returns_duplicate_signal(
    database: str,
) -> None:
    _race_two_workers(PostgresRiskStateStore(_target(database)))


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
@pytest.mark.parametrize("table", ("risk_halt_event", "risk_approved_order"))
def test_postgres_append_only_guards(database: str, table: str) -> None:
    store = PostgresRiskStateStore(_target(database))
    store.persist_halt_event(
        StoredHaltEvent(
            action="HALT_TRIGGERED",
            reason="guard",
            ts_us=NOW_US,
            equity_micros=90_000 * MICRO,
            peak_equity_micros=EQUITY_100K,
        )
    )
    store.persist_approved_order(
        f"guard-order-id-{table}",
        approved_quantity_micros=1,
        approved_notional_micros=1,
        asof_ts_us=NOW_US,
    )
    _fail(
        database,
        f"SET ROLE trader_app; UPDATE {table} SET recorded_at = recorded_at",
        "permission denied",
    )
    _fail(database, f"SET ROLE trader_app; DELETE FROM {table}", "permission denied")
    _fail(database, f"SET ROLE trader_app; TRUNCATE {table}", "permission denied")
    _fail(
        database,
        f"SET ROLE trader_owner; UPDATE {table} SET recorded_at = recorded_at",
        "rejected",
    )
    _fail(database, f"SET ROLE trader_owner; DELETE FROM {table}", "rejected")
    _fail(database, f"SET ROLE trader_owner; TRUNCATE {table}", "rejected")


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_postgres_duplicate_client_order_id_is_denied(database: str) -> None:
    store = PostgresRiskStateStore(_target(database))
    store.persist_approved_order(
        "dup-order-id",
        approved_quantity_micros=2,
        approved_notional_micros=2,
        asof_ts_us=NOW_US,
    )
    with pytest.raises(Exception, match="duplicate client_order_id"):
        store.persist_approved_order(
            "dup-order-id",
            approved_quantity_micros=2,
            approved_notional_micros=2,
            asof_ts_us=NOW_US,
        )
