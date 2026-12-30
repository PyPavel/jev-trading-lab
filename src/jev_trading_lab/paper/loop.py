"""Daily paper execution loop: quotes, signals, risk, journal, broker, ledger."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Final, Literal, Protocol

from jev_trading_lab.broker.adapter import (
    BrokerAdapter,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerRejectReason,
    OrderRequest,
    OrderSide,
)
from jev_trading_lab.core.time import datetime_to_utc_us, utc_us_to_datetime
from jev_trading_lab.ledger import PortfolioLedger
from jev_trading_lab.paper.halt import PaperHaltController
from jev_trading_lab.paper.journal import (
    FoldedOrder,
    PaperJournal,
    PaperOrderEvent,
    derive_intent_client_order_id,
    fold_journal,
    sellable_quantity_micros,
)
from jev_trading_lab.paper.reconcile import ReconcileResult, reconcile_positions
from jev_trading_lab.risk.contracts import (
    PortfolioRiskState,
    QuoteSnapshot,
    RiskStatus,
    Signal,
    SignalSide,
)
from jev_trading_lab.risk.layer import DeterministicRiskLayer
from jev_trading_lab.stocks.calendar import XnysCalendar

Clock = Callable[[], datetime]
CrashPoint = Literal[
    "after_intent_before_send",
    "after_send_before_ack",
    "after_ack",
]
DEFAULT_POLL_INTERVAL_S: Final[int] = 1
DEFAULT_RECONCILE_INTERVAL_S: Final[int] = 300


class PaperLoopError(RuntimeError):
    """Raised when the paper loop cannot start or complete a cycle."""


class InjectedCrash(PaperLoopError):
    """Test-only crash injected at a named loop boundary."""


class QuoteProvider(Protocol):
    """Order-time quote source sharing the loop UTC clock."""

    def get_snapshot(self, symbol: str) -> QuoteSnapshot | None:
        """Return a risk snapshot, or ``None`` when the quote is missing."""


class SignalProvider(Protocol):
    """Validated strategy output consumed by the executor. Never an order API."""

    def generate(
        self,
        *,
        symbol: str,
        asof_ts_us: int,
        quote: QuoteSnapshot | None,
    ) -> Signal | None:
        """Return a validated signal, or ``None`` to skip the symbol."""


def require_utc_clock(clock: Clock) -> datetime:
    """Return the injected clock instant after rejecting naive or non-UTC values."""
    now = clock()
    if type(now) is not datetime:
        raise ValueError("clock must return a datetime")
    offset = now.utcoffset()
    if now.tzinfo is None or offset is None:
        raise ValueError("clock must return a timezone-aware datetime")
    if offset != timedelta(0):
        raise ValueError("clock must return a UTC datetime")
    return now.astimezone(UTC)


def ledger_quantity_map(ledger: PortfolioLedger) -> dict[str, int]:
    """Return ledger positions as a symbol -> micro-share map."""
    return {
        instrument_id: position.qty_units
        for instrument_id, position in ledger.positions.items()
        if position.qty_units
    }


@dataclass(frozen=True, slots=True)
class PaperLoopConfig:
    """Immutable paper-loop configuration."""

    symbols: tuple[str, ...]
    strategy_id: str
    mlflow_run_id: str
    initial_cash_micros: int = 100_000_000_000
    poll_interval_s: int = DEFAULT_POLL_INTERVAL_S
    reconcile_interval_s: int = DEFAULT_RECONCILE_INTERVAL_S
    heartbeat_path: str | Path | None = None
    crash_at: CrashPoint | None = None

    def __post_init__(self) -> None:
        if not self.symbols:
            raise ValueError("symbols must be non-empty")
        if type(self.strategy_id) is not str or self.strategy_id.strip() == "":
            raise ValueError("strategy_id must be a non-empty string")
        if type(self.mlflow_run_id) is not str or self.mlflow_run_id.strip() == "":
            raise ValueError("mlflow_run_id must be a non-empty string")
        if type(self.initial_cash_micros) is not int or self.initial_cash_micros < 0:
            raise ValueError("initial_cash_micros must be a non-negative int")
        if type(self.poll_interval_s) is not int or self.poll_interval_s < 0:
            raise ValueError("poll_interval_s must be a non-negative int")
        if type(self.reconcile_interval_s) is not int or self.reconcile_interval_s < 1:
            raise ValueError("reconcile_interval_s must be a positive int")
        if self.crash_at is not None and self.crash_at not in {
            "after_intent_before_send",
            "after_send_before_ack",
            "after_ack",
        }:
            raise ValueError("crash_at is invalid")


class BaselineSignalProvider:
    """Deterministic baseline: buy one share when flat, otherwise hold."""

    def __init__(self, *, strategy_id: str, quantity_micros: int = 1_000_000) -> None:
        self._strategy_id = strategy_id
        self._quantity_micros = quantity_micros

    def generate(
        self,
        *,
        symbol: str,
        asof_ts_us: int,
        quote: QuoteSnapshot | None,
    ) -> Signal | None:
        if quote is None:
            return None
        return Signal(
            symbol=symbol,
            side=SignalSide.BUY,
            asof_ts_us=asof_ts_us,
            strategy_id=self._strategy_id,
            signal_id=f"{self._strategy_id}-{symbol}-{asof_ts_us}",
            quantity_micros=self._quantity_micros,
        )


class PaperLoop:
    """Paper executor. Consumes validated signals; never imports the LLM adapter."""

    def __init__(
        self,
        *,
        config: PaperLoopConfig,
        clock: Clock,
        quotes: QuoteProvider,
        signals: SignalProvider,
        broker: BrokerAdapter,
        journal: PaperJournal,
        halt: PaperHaltController,
        risk: DeterministicRiskLayer,
        ledger: PortfolioLedger | None = None,
        calendar: XnysCalendar | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._quotes = quotes
        self._signals = signals
        self._broker = broker
        self._journal = journal
        self._halt = halt
        self._risk = risk
        self._ledger = (
            ledger
            if ledger is not None
            else PortfolioLedger(config.initial_cash_micros)
        )
        self._calendar = calendar if calendar is not None else XnysCalendar()
        self._sleeper = time.sleep if sleeper is None else sleeper
        self._started = False
        self._last_reconcile_us: int | None = None
        self._heartbeat_seq = 0
        self._applied_fills: dict[str, int] = {}
        self._signaled_sessions: set[str] = set()
        self._peak_equity_micros = config.initial_cash_micros
        self._day_start_equity_micros = config.initial_cash_micros

    @property
    def ledger(self) -> PortfolioLedger:
        return self._ledger

    @property
    def heartbeat_seq(self) -> int:
        return self._heartbeat_seq

    def now_us(self) -> int:
        return datetime_to_utc_us(require_utc_clock(self._clock))

    def start(self) -> None:
        """Refuse to start when the broker is unreachable or reconcile fails."""
        now_us = self.now_us()
        try:
            self._broker.list_positions()
            self._broker.get_account()
        except Exception as error:
            raise PaperLoopError("broker is unreachable") from error
        self._rebuild_ledger_from_journal()
        self._restore_signaled_sessions()
        self._recover_unresolved(now_us)
        result = self._reconcile(now_us)
        if not result.matched:
            raise PaperLoopError("reconciliation failed")
        self._started = True
        self._write_heartbeat(now_us)

    def run_once(self) -> None:
        """Advance one poll: halt check, reconcile, cadence, submit, fills."""
        if not self._started:
            self.start()
        now_us = self.now_us()
        self._maybe_reconcile(now_us)
        self._recover_unresolved(now_us)
        self._poll_open_orders(now_us)
        self._maybe_signal(now_us)
        self._submit_ready_intents(now_us)
        self._poll_open_orders(now_us)
        self._write_heartbeat(now_us)

    def run_forever(self, *, cycles: int | None = None) -> None:
        """Poll until ``cycles`` complete. ``None`` runs until interrupted."""
        completed = 0
        self.start()
        while cycles is None or completed < cycles:
            self.run_once()
            completed += 1
            if cycles is not None and completed >= cycles:
                break
            if self._config.poll_interval_s:
                self._sleeper(float(self._config.poll_interval_s))

    def status(self) -> dict[str, object]:
        now_us = self.now_us()
        state = fold_journal(self._journal.load())
        return {
            "halted": self._halt.is_halted(),
            "heartbeat_seq": self._heartbeat_seq,
            "mlflow_run_id": self._config.mlflow_run_id,
            "now_ts_us": now_us,
            "positions_quantity_micros": dict(state.positions_quantity_micros),
            "started": self._started,
        }

    def _rebuild_ledger_from_journal(self) -> None:
        self._ledger = PortfolioLedger(self._config.initial_cash_micros)
        self._applied_fills = {}
        for event in self._journal.load():
            if event.event_type != "FILL":
                continue
            previous = self._applied_fills.get(event.client_order_id, 0)
            delta = event.filled_quantity_micros - previous
            if delta <= 0:
                continue
            if event.price_micros is None:
                raise PaperLoopError("FILL is missing price_micros")
            self._ledger.apply_broker_fill(
                client_order_id=event.client_order_id,
                instrument_id=event.symbol,
                side=event.side,
                qty_units=delta,
                px_micros=event.price_micros,
                asof_ts=event.asof_ts_us,
                partial=event.filled_quantity_micros < event.quantity_micros,
            )
            self._applied_fills[event.client_order_id] = event.filled_quantity_micros

    def _restore_signaled_sessions(self) -> None:
        for event in self._journal.load():
            if event.event_type == "ORDER_INTENT" and event.reason:
                self._signaled_sessions.add(event.reason)

    def _recover_unresolved(self, now_us: int) -> None:
        state = fold_journal(self._journal.load())
        for order in state.orders.values():
            if order.status in {"FILLED", "REJECT", "CANCEL"}:
                continue
            looked_up = self._lookup(order.client_order_id)
            if order.unresolved:
                if looked_up is None:
                    if self._ready_to_submit(order.last_asof_ts_us, now_us):
                        self._submit_intent(order.client_order_id, now_us)
                    continue
                self._journal_ack(order, looked_up, now_us)
                self._apply_broker_progress(order.client_order_id, looked_up, now_us)
                continue
            if looked_up is not None:
                self._apply_broker_progress(order.client_order_id, looked_up, now_us)

    def _maybe_reconcile(self, now_us: int) -> None:
        if self._last_reconcile_us is None:
            self._reconcile(now_us)
            return
        elapsed_s = (now_us - self._last_reconcile_us) // 1_000_000
        if elapsed_s >= self._config.reconcile_interval_s:
            result = self._reconcile(now_us)
            if not result.matched:
                raise PaperLoopError("reconciliation failed")

    def _reconcile(self, now_us: int) -> ReconcileResult:
        events = self._journal.load()
        result = reconcile_positions(
            journal_events=events,
            ledger_positions=ledger_quantity_map(self._ledger),
            broker=self._broker,
            halt=self._halt,
        )
        self._last_reconcile_us = now_us
        return result

    def _maybe_signal(self, now_us: int) -> None:
        session = self._signal_session(now_us)
        if session is None or session in self._signaled_sessions:
            return
        if self._halt.entries_blocked():
            # Still allow risk-reducing exits after the close.
            self._emit_session_signals(session, now_us, exits_only=True)
            return
        self._emit_session_signals(session, now_us, exits_only=False)
        self._signaled_sessions.add(session)

    def _emit_session_signals(
        self, session: str, now_us: int, *, exits_only: bool
    ) -> None:
        asof_ts_us = self._calendar.official_close_us(date.fromisoformat(session))
        for symbol in self._config.symbols:
            quote = self._quotes.get_snapshot(symbol)
            signal = self._signals.generate(
                symbol=symbol, asof_ts_us=asof_ts_us, quote=quote
            )
            if signal is None or signal.side is SignalSide.HOLD:
                continue
            if exits_only and signal.side is SignalSide.BUY:
                continue
            if self._halt.entries_blocked() and signal.side is SignalSide.BUY:
                continue
            self._accept_signal(signal, quote, now_us, session)

    def _accept_signal(
        self,
        signal: Signal,
        quote: QuoteSnapshot | None,
        now_us: int,
        session: str,
    ) -> None:
        client_order_id = derive_intent_client_order_id(signal)
        state = fold_journal(self._journal.load())
        if client_order_id in state.orders:
            return
        if any(order.signal_id == signal.signal_id for order in state.orders.values()):
            return
        verdict = self._risk.evaluate(
            signal,
            self._risk_state(quote),
            quote,
            now_ts_us=now_us,
        )
        if verdict.status is not RiskStatus.APPROVED:
            return
        quantity = verdict.approved_quantity_micros
        if signal.side is SignalSide.SELL:
            sellable = sellable_quantity_micros(state, signal.symbol)
            if quantity > sellable:
                quantity = sellable
            if quantity <= 0:
                return
        event = PaperOrderEvent(
            event_type="ORDER_INTENT",
            client_order_id=client_order_id,
            symbol=signal.symbol,
            side=signal.side.value,  # type: ignore[arg-type]
            quantity_micros=quantity,
            filled_quantity_micros=0,
            mlflow_run_id=self._config.mlflow_run_id,
            strategy_id=signal.strategy_id,
            signal_id=signal.signal_id,
            asof_ts_us=now_us,
            reason=session,
        )
        self._journal.append(event)
        self._maybe_crash("after_intent_before_send")

    def _submit_ready_intents(self, now_us: int) -> None:
        state = fold_journal(self._journal.load())
        for order in state.orders.values():
            if not order.unresolved:
                continue
            if not self._ready_to_submit(order.last_asof_ts_us, now_us):
                continue
            if self._halt.entries_blocked() and order.side == "BUY":
                continue
            self._submit_intent(order.client_order_id, now_us)

    def _submit_intent(self, client_order_id: str, now_us: int) -> None:
        state = fold_journal(self._journal.load())
        order = state.orders[client_order_id]
        existing = self._lookup(client_order_id)
        if existing is not None:
            self._journal_ack(order, existing, now_us)
            self._maybe_crash("after_ack")
            self._apply_broker_progress(client_order_id, existing, now_us)
            return
        request = OrderRequest(
            client_order_id=client_order_id,
            symbol=order.symbol,
            side=OrderSide.BUY if order.side == "BUY" else OrderSide.SELL,
            quantity_micros=order.quantity_micros,
        )
        try:
            submitted = self._broker.submit_order(request)
        except Exception as error:
            reason = getattr(error, "reason", None)
            reject_reason = (
                reason.value
                if isinstance(reason, BrokerRejectReason)
                else "broker_reject"
            )
            self._journal.append(
                PaperOrderEvent(
                    event_type="REJECT",
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    quantity_micros=order.quantity_micros,
                    filled_quantity_micros=order.filled_quantity_micros,
                    mlflow_run_id=order.mlflow_run_id,
                    strategy_id=order.strategy_id,
                    signal_id=order.signal_id,
                    asof_ts_us=now_us,
                    reason=reject_reason,
                )
            )
            return
        self._maybe_crash("after_send_before_ack")
        self._journal_ack(order, submitted, now_us)
        self._maybe_crash("after_ack")
        self._apply_broker_progress(client_order_id, submitted, now_us)

    def _poll_open_orders(self, now_us: int) -> None:
        state = fold_journal(self._journal.load())
        for order in state.orders.values():
            if order.status in {"FILLED", "REJECT", "CANCEL", "ORDER_INTENT"}:
                continue
            looked_up = self._lookup(order.client_order_id)
            if looked_up is None:
                continue
            self._apply_broker_progress(order.client_order_id, looked_up, now_us)

    def _apply_broker_progress(
        self, client_order_id: str, broker_order: BrokerOrder, now_us: int
    ) -> None:
        state = fold_journal(self._journal.load())
        order = state.orders[client_order_id]
        filled = broker_order.filled_quantity_micros
        if filled > order.filled_quantity_micros:
            price = broker_order.avg_fill_price_micros
            if price is None:
                raise PaperLoopError("broker fill is missing avg_fill_price_micros")
            self._journal.append(
                PaperOrderEvent(
                    event_type="FILL",
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    quantity_micros=order.quantity_micros,
                    filled_quantity_micros=filled,
                    mlflow_run_id=order.mlflow_run_id,
                    strategy_id=order.strategy_id,
                    signal_id=order.signal_id,
                    asof_ts_us=now_us,
                    price_micros=price,
                    broker_order_id=broker_order.broker_order_id,
                )
            )
            previous = self._applied_fills.get(client_order_id, 0)
            delta = filled - previous
            if delta > 0:
                self._ledger.apply_broker_fill(
                    client_order_id=client_order_id,
                    instrument_id=order.symbol,
                    side=order.side,
                    qty_units=delta,
                    px_micros=price,
                    asof_ts=now_us,
                    partial=filled < order.quantity_micros,
                )
                self._applied_fills[client_order_id] = filled
        if broker_order.status is BrokerOrderStatus.REJECTED:
            self._journal.append(
                PaperOrderEvent(
                    event_type="REJECT",
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    quantity_micros=order.quantity_micros,
                    filled_quantity_micros=filled,
                    mlflow_run_id=order.mlflow_run_id,
                    strategy_id=order.strategy_id,
                    signal_id=order.signal_id,
                    asof_ts_us=now_us,
                    broker_order_id=broker_order.broker_order_id,
                    reason=(
                        broker_order.reject_reason.value
                        if broker_order.reject_reason is not None
                        else "broker_reject"
                    ),
                )
            )
        elif broker_order.status in {
            BrokerOrderStatus.CANCELED,
            BrokerOrderStatus.EXPIRED,
        }:
            self._journal.append(
                PaperOrderEvent(
                    event_type="CANCEL",
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    quantity_micros=order.quantity_micros,
                    filled_quantity_micros=filled,
                    mlflow_run_id=order.mlflow_run_id,
                    strategy_id=order.strategy_id,
                    signal_id=order.signal_id,
                    asof_ts_us=now_us,
                    broker_order_id=broker_order.broker_order_id,
                    reason=broker_order.status.value.lower(),
                )
            )

    def _journal_ack(
        self, order: FoldedOrder, broker_order: BrokerOrder, now_us: int
    ) -> None:
        self._journal.append(
            PaperOrderEvent(
                event_type="ORDER_ACK",
                client_order_id=order.client_order_id,
                symbol=order.symbol,
                side=order.side,
                quantity_micros=order.quantity_micros,
                filled_quantity_micros=order.filled_quantity_micros,
                mlflow_run_id=order.mlflow_run_id,
                strategy_id=order.strategy_id,
                signal_id=order.signal_id,
                asof_ts_us=now_us,
                broker_order_id=broker_order.broker_order_id,
            )
        )

    def _lookup(self, client_order_id: str) -> BrokerOrder | None:
        try:
            return self._broker.get_order_by_client_id(client_order_id)
        except Exception as error:
            reason = getattr(error, "reason", None)
            if reason is BrokerRejectReason.NOT_FOUND:
                return None
            if isinstance(error, (KeyError, LookupError)):
                return None
            raise

    def _risk_state(self, quote: QuoteSnapshot | None) -> PortfolioRiskState:
        positions_qty = ledger_quantity_map(self._ledger)
        notionals: dict[str, int] = {}
        marks = dict(self._ledger.last_mark_micros)
        if quote is not None:
            marks[quote.symbol] = quote.price_micros
        for symbol, qty in positions_qty.items():
            price = marks.get(symbol)
            if price is None:
                notionals[symbol] = 0
            else:
                notionals[symbol] = (qty * price) // 1_000_000
        equity = self._ledger.cash_micros + sum(notionals.values())
        if equity > self._peak_equity_micros:
            self._peak_equity_micros = equity
        return PortfolioRiskState(
            equity_micros=equity,
            peak_equity_micros=self._peak_equity_micros,
            day_start_equity_micros=self._day_start_equity_micros,
            positions_notional_micros=notionals,
            positions_quantity_micros=positions_qty,
        )

    def _signal_session(self, now_us: int) -> str | None:
        stamp = utc_us_to_datetime(now_us)
        day = stamp.date()
        try:
            close_us = self._calendar.official_close_us(day)
        except ValueError:
            completed = self._calendar.completed_sessions(now_us, count=1)
            return completed[-1].isoformat() if completed else None
        if now_us >= close_us:
            return day.isoformat()
        return None

    def _ready_to_submit(self, intent_ts_us: int, now_us: int) -> bool:
        intent_day = utc_us_to_datetime(intent_ts_us).date()
        try:
            nxt = self._calendar.session_dates_strictly_after(intent_day, count=1)[0]
        except ValueError:
            return False
        return now_us >= self._calendar.official_open_us(nxt)

    def _write_heartbeat(self, now_us: int) -> None:
        self._heartbeat_seq += 1
        path = self._config.heartbeat_path
        if path is None:
            return
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "heartbeat_seq": self._heartbeat_seq,
            "mlflow_run_id": self._config.mlflow_run_id,
            "ts_us": now_us,
        }
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        tmp.replace(target)

    def _maybe_crash(self, point: CrashPoint) -> None:
        if self._config.crash_at == point:
            raise InjectedCrash(point)


def read_heartbeat(path: str | Path) -> Mapping[str, object]:
    """Load a heartbeat file written by :meth:`PaperLoop._write_heartbeat`."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise PaperLoopError("heartbeat payload is invalid")
    return payload
