"""Paper journal fold, replay hash, and sellable quantity."""

from __future__ import annotations

from jev_trading_lab.paper.journal import (
    DuplicateIntentError,
    InMemoryPaperJournal,
    PaperOrderEvent,
    fold_journal,
    replay_hash,
    sellable_quantity_micros,
)
from jev_trading_lab.risk.contracts import Signal, SignalSide

NOW_US = 1_760_000_000_000_000
QTY = 1_000_000
RUN_ID = "mlflow-run-1"


def _event(
    event_type: str,
    *,
    client_order_id: str = "cid-1",
    side: str = "BUY",
    quantity_micros: int = QTY,
    filled_quantity_micros: int = 0,
    price_micros: int | None = None,
    asof_ts_us: int = NOW_US,
    signal_id: str = "sig-1",
) -> PaperOrderEvent:
    return PaperOrderEvent(
        event_type=event_type,  # type: ignore[arg-type]
        client_order_id=client_order_id,
        symbol="AAPL",
        side=side,  # type: ignore[arg-type]
        quantity_micros=quantity_micros,
        filled_quantity_micros=filled_quantity_micros,
        mlflow_run_id=RUN_ID,
        strategy_id="strat-1",
        signal_id=signal_id,
        asof_ts_us=asof_ts_us,
        price_micros=price_micros,
        broker_order_id="brk-1" if event_type != "ORDER_INTENT" else None,
        reason="broker" if event_type in {"REJECT", "CANCEL"} else None,
    )


def test_fold_reconstructs_position_from_intent_ack_fill() -> None:
    events = (
        _event("ORDER_INTENT"),
        _event("ORDER_ACK"),
        _event("FILL", filled_quantity_micros=QTY, price_micros=100_000_000),
    )
    state = fold_journal(events)
    assert state.positions_quantity_micros["AAPL"] == QTY
    assert state.orders["cid-1"].status == "FILLED"
    assert state.orders["cid-1"].mlflow_run_id == RUN_ID


def test_partial_fill_then_cancel_keeps_filled_quantity() -> None:
    events = (
        _event("ORDER_INTENT", quantity_micros=2 * QTY),
        _event("ORDER_ACK", quantity_micros=2 * QTY),
        _event(
            "FILL",
            quantity_micros=2 * QTY,
            filled_quantity_micros=QTY,
            price_micros=100_000_000,
        ),
        _event("CANCEL", quantity_micros=2 * QTY, filled_quantity_micros=QTY),
    )
    state = fold_journal(events)
    assert state.positions_quantity_micros["AAPL"] == QTY
    assert state.orders["cid-1"].status == "CANCEL"
    assert state.orders["cid-1"].remaining_quantity_micros == 0


def test_replay_hash_is_stable_and_changes_with_state() -> None:
    events = (
        _event("ORDER_INTENT"),
        _event("ORDER_ACK"),
        _event("FILL", filled_quantity_micros=QTY, price_micros=100_000_000),
    )
    first = replay_hash(events)
    second = replay_hash(events)
    assert first == second
    mutated = events + (
        _event(
            "ORDER_INTENT",
            client_order_id="cid-2",
            signal_id="sig-2",
            asof_ts_us=NOW_US + 1,
        ),
    )
    assert replay_hash(mutated) != first


def test_replay_hash_equality_with_more_than_10k_events() -> None:
    events: list[PaperOrderEvent] = []
    ts = NOW_US
    for index in range(5_001):
        client_order_id = f"cid-{index:05d}"
        signal_id = f"sig-{index:05d}"
        events.append(
            _event(
                "ORDER_INTENT",
                client_order_id=client_order_id,
                signal_id=signal_id,
                asof_ts_us=ts,
            )
        )
        ts += 1
        events.append(
            _event(
                "FILL",
                client_order_id=client_order_id,
                signal_id=signal_id,
                filled_quantity_micros=QTY,
                price_micros=100_000_000,
                asof_ts_us=ts,
            )
        )
        ts += 1
    assert len(events) > 10_000
    folded_once = fold_journal(events)
    folded_twice = fold_journal(tuple(events))
    assert replay_hash(events) == replay_hash(tuple(events))
    assert folded_once.to_canonical() == folded_twice.to_canonical()
    assert folded_once.event_count == len(events)
    assert folded_once.positions_quantity_micros["AAPL"] == 5_001 * QTY


def test_duplicate_intent_is_rejected() -> None:
    journal = InMemoryPaperJournal()
    journal.append(_event("ORDER_INTENT"))
    try:
        journal.append(_event("ORDER_INTENT", signal_id="sig-other"))
    except DuplicateIntentError:
        return
    raise AssertionError("duplicate ORDER_INTENT must fail")


def test_fold_identical_repeat_of_last_event_is_noop() -> None:
    intent = _event("ORDER_INTENT")
    fill = _event("FILL", filled_quantity_micros=QTY, price_micros=100_000_000)
    once = fold_journal((intent, fill))
    repeated = fold_journal((intent, fill, fill))
    assert repeated.positions_quantity_micros == once.positions_quantity_micros
    assert repeated.orders["cid-1"].filled_quantity_micros == QTY
    assert repeated.orders["cid-1"].status == "FILLED"


def test_fold_repeat_with_different_payload_is_not_noop() -> None:
    intent = _event("ORDER_INTENT")
    fill = _event("FILL", filled_quantity_micros=QTY, price_micros=100_000_000)
    changed = _event(
        "FILL",
        filled_quantity_micros=QTY,
        price_micros=101_000_000,
        asof_ts_us=NOW_US + 1,
    )
    try:
        fold_journal((intent, fill, changed))
    except Exception:
        return
    raise AssertionError("a FILL repeat with a different price must not fold")


def test_client_order_id_is_deterministic_from_signal() -> None:
    from jev_trading_lab.paper.journal import derive_intent_client_order_id

    signal = Signal(
        symbol="AAPL",
        side=SignalSide.BUY,
        asof_ts_us=NOW_US,
        strategy_id="strat-1",
        signal_id="sig-1",
        quantity_micros=QTY,
    )
    first = derive_intent_client_order_id(signal)
    second = derive_intent_client_order_id(signal)
    assert first == second
    assert len(first) == 64


def test_approved_sell_cannot_exceed_ledger_qty_with_pending_orders() -> None:
    buy = (
        _event("ORDER_INTENT", client_order_id="buy-1", side="BUY"),
        _event("ORDER_ACK", client_order_id="buy-1", side="BUY"),
        _event(
            "FILL",
            client_order_id="buy-1",
            side="BUY",
            filled_quantity_micros=QTY,
            price_micros=100_000_000,
        ),
    )
    held = fold_journal(buy)
    assert sellable_quantity_micros(held, "AAPL") == QTY

    pending_sell = fold_journal(
        buy
        + (
            _event(
                "ORDER_INTENT",
                client_order_id="sell-1",
                side="SELL",
                quantity_micros=400_000,
                signal_id="sig-sell",
            ),
        )
    )
    assert sellable_quantity_micros(pending_sell, "AAPL") == 600_000
    assert sellable_quantity_micros(pending_sell, "AAPL") < 700_000

    pending_buy = fold_journal(
        (
            _event(
                "ORDER_INTENT",
                client_order_id="buy-pending",
                side="BUY",
                quantity_micros=QTY,
            ),
        )
    )
    assert pending_buy.positions_quantity_micros.get("AAPL", 0) == 0
    assert sellable_quantity_micros(pending_buy, "AAPL") == 0
