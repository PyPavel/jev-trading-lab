"""Postgres lifecycle guard for paper_order_event_append."""

from __future__ import annotations

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from jev_trading_lab.paper.journal import (
    PaperJournalError,
    PaperOrderEvent,
    PostgresPaperJournal,
    fold_journal,
)

DSN = os.environ.get("TRADER_PG_DSN")
SQL_001 = Path(__file__).parents[2] / "migrations" / "001_trial_registry.sql"
SQL_002 = Path(__file__).parents[2] / "migrations" / "002_paper_risk_state.sql"
SQL_003 = Path(__file__).parents[2] / "migrations" / "003_paper_journal.sql"
NOW_US = 1_760_000_000_000_000
QTY = 1_000_000
PRICE = 100_000_000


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


@pytest.fixture(scope="module")
def database() -> str:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = "paper_lifecycle_guard"
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    for sql_path in (SQL_001, SQL_002, SQL_003):
        applied = subprocess.run(
            ["psql", _target(name), "-v", "ON_ERROR_STOP=1", "-f", str(sql_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        assert applied.returncode == 0, applied.stderr
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _event(
    event_type: str,
    client_order_id: str,
    *,
    symbol: str = "AAPL",
    side: str = "BUY",
    quantity_micros: int = QTY,
    filled_quantity_micros: int = 0,
    price_micros: int | None = None,
    asof_ts_us: int = NOW_US,
) -> PaperOrderEvent:
    return PaperOrderEvent(
        event_type=event_type,  # type: ignore[arg-type]
        client_order_id=client_order_id,
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        quantity_micros=quantity_micros,
        filled_quantity_micros=filled_quantity_micros,
        mlflow_run_id="run-life",
        strategy_id="strat-1",
        signal_id=f"sig-{client_order_id}",
        asof_ts_us=asof_ts_us,
        price_micros=price_micros,
        broker_order_id=None if event_type == "ORDER_INTENT" else "brk-life",
        reason="broker" if event_type in {"REJECT", "CANCEL"} else None,
    )


def _journal(database: str) -> PostgresPaperJournal:
    return PostgresPaperJournal(_target(database))


def _assert_fold(journal: PostgresPaperJournal) -> None:
    fold_journal(journal.load())


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_repeated_fill_is_idempotent_noop(database: str) -> None:
    journal = _journal(database)
    intent = _event("ORDER_INTENT", "life-repeat")
    fill = _event(
        "FILL",
        "life-repeat",
        filled_quantity_micros=QTY,
        price_micros=PRICE,
        asof_ts_us=NOW_US + 1,
    )
    journal.append(intent)
    first = journal.append(fill)
    second = journal.append(fill)
    assert second.event_id == first.event_id
    fills = [
        event
        for event in journal.load()
        if event.client_order_id == "life-repeat" and event.event_type == "FILL"
    ]
    assert len(fills) == 1
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_concurrent_identical_fill_from_two_sessions(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-concurrent"))
    fill = _event(
        "FILL",
        "life-concurrent",
        filled_quantity_micros=QTY,
        price_micros=PRICE,
        asof_ts_us=NOW_US + 1,
    )

    def _append() -> int | None:
        return _journal(database).append(fill).event_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _index: _append(), range(2)))
    assert ids[0] == ids[1]
    fills = [
        event
        for event in journal.load()
        if event.client_order_id == "life-concurrent" and event.event_type == "FILL"
    ]
    assert len(fills) == 1
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_fill_after_reject_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-reject"))
    journal.append(_event("REJECT", "life-reject", asof_ts_us=NOW_US + 1))
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "FILL",
                "life-reject",
                filled_quantity_micros=QTY,
                price_micros=PRICE,
                asof_ts_us=NOW_US + 2,
            )
        )
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_ack_after_cancel_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-cancel"))
    journal.append(_event("CANCEL", "life-cancel", asof_ts_us=NOW_US + 1))
    with pytest.raises(PaperJournalError):
        journal.append(_event("ORDER_ACK", "life-cancel", asof_ts_us=NOW_US + 2))
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_decreasing_filled_qty_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-decrease", quantity_micros=2 * QTY))
    journal.append(
        _event(
            "FILL",
            "life-decrease",
            quantity_micros=2 * QTY,
            filled_quantity_micros=QTY,
            price_micros=PRICE,
            asof_ts_us=NOW_US + 1,
        )
    )
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "FILL",
                "life-decrease",
                quantity_micros=2 * QTY,
                filled_quantity_micros=QTY // 2,
                price_micros=PRICE,
                asof_ts_us=NOW_US + 2,
            )
        )
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_fill_without_intent_is_rejected(database: str) -> None:
    journal = _journal(database)
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "FILL",
                "life-missing",
                filled_quantity_micros=QTY,
                price_micros=PRICE,
            )
        )
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_fill_qty_above_intent_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-overfill"))
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "FILL",
                "life-overfill",
                quantity_micros=2 * QTY,
                filled_quantity_micros=2 * QTY,
                price_micros=PRICE,
                asof_ts_us=NOW_US + 1,
            )
        )
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_mismatched_quantity_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-qty"))
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "ORDER_ACK",
                "life-qty",
                quantity_micros=2 * QTY,
                asof_ts_us=NOW_US + 1,
            )
        )
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_repeat_with_different_mlflow_run_is_not_noop(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-mlflow"))
    fill = _event(
        "FILL",
        "life-mlflow",
        filled_quantity_micros=QTY,
        price_micros=PRICE,
        asof_ts_us=NOW_US + 1,
    )
    journal.append(fill)
    changed = PaperOrderEvent(
        event_type="FILL",
        client_order_id="life-mlflow",
        symbol="AAPL",
        side="BUY",
        quantity_micros=QTY,
        filled_quantity_micros=QTY,
        mlflow_run_id="run-other",
        strategy_id="strat-1",
        signal_id="sig-life-mlflow",
        asof_ts_us=NOW_US + 1,
        price_micros=PRICE,
        broker_order_id="brk-life",
    )
    with pytest.raises(PaperJournalError):
        journal.append(changed)
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_mismatched_symbol_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-symbol"))
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "ORDER_ACK",
                "life-symbol",
                symbol="MSFT",
                asof_ts_us=NOW_US + 1,
            )
        )
    _assert_fold(journal)


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_mismatched_side_is_rejected(database: str) -> None:
    journal = _journal(database)
    journal.append(_event("ORDER_INTENT", "life-side"))
    with pytest.raises(PaperJournalError):
        journal.append(
            _event(
                "ORDER_ACK",
                "life-side",
                side="SELL",
                asof_ts_us=NOW_US + 1,
            )
        )
    _assert_fold(journal)
