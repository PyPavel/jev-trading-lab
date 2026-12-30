"""Offline paper-loop fakes: broker, quotes, signals, and a mutable UTC clock."""

from __future__ import annotations

from datetime import UTC, datetime

from jev_trading_lab.broker.adapter import (
    Account,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerRejectReason,
    Fill,
    OrderRequest,
    Position,
)
from jev_trading_lab.broker.alpaca_paper import BrokerRejectError
from jev_trading_lab.risk.contracts import QuoteSnapshot, Signal, SignalSide

QTY = 1_000_000
PRICE = 100_000_000


class MutableClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FixtureQuotes:
    def __init__(
        self,
        clock: MutableClock,
        prices: dict[str, int] | None = None,
        *,
        missing: bool = False,
        stale: bool = False,
    ) -> None:
        self.clock = clock
        self.prices = prices or {"AAPL": PRICE}
        self.missing = missing
        self.stale = stale
        self.calls = 0
        self.clock_ids: list[int] = []

    def get_snapshot(self, symbol: str) -> QuoteSnapshot | None:
        self.calls += 1
        self.clock_ids.append(id(self.clock))
        if self.missing:
            return None
        price = self.prices[symbol]
        ts = self.clock()
        quote_ts = ts if not self.stale else datetime(2020, 1, 2, tzinfo=UTC)
        return QuoteSnapshot.from_datetime(
            symbol=symbol,
            price_micros=price,
            quote_ts_utc=quote_ts,
            source="fixture",
        )


class ScriptedSignals:
    def __init__(self, signals: list[Signal | None]) -> None:
        self._signals = list(signals)
        self.calls = 0

    def generate(
        self,
        *,
        symbol: str,
        asof_ts_us: int,
        quote: QuoteSnapshot | None,
    ) -> Signal | None:
        self.calls += 1
        if not self._signals:
            return None
        return self._signals.pop(0)


class StaticSignal:
    def __init__(self, signal: Signal) -> None:
        self.signal = signal
        self.calls = 0

    def generate(
        self,
        *,
        symbol: str,
        asof_ts_us: int,
        quote: QuoteSnapshot | None,
    ) -> Signal | None:
        self.calls += 1
        return self.signal


class FakeBroker:
    def __init__(self) -> None:
        self.orders: dict[str, BrokerOrder] = {}
        self.positions: dict[str, int] = {}
        self.submit_ids: list[str] = []
        self.unreachable = False
        self.reject_next = False
        self.partial_fill_qty: int | None = None
        self.fill_on_submit = True
        self.cash_micros = 100_000_000_000

    def submit_order(self, request: OrderRequest) -> BrokerOrder:
        self._ready()
        self.submit_ids.append(request.client_order_id)
        existing = self.orders.get(request.client_order_id)
        if existing is not None:
            return existing
        if self.reject_next:
            self.reject_next = False
            raise BrokerRejectError(BrokerRejectReason.INVALID_ORDER, status_code=422)
        filled = 0
        status = BrokerOrderStatus.ACCEPTED
        avg = None
        fills: tuple[Fill, ...] = ()
        if self.fill_on_submit:
            filled = (
                request.quantity_micros
                if self.partial_fill_qty is None
                else self.partial_fill_qty
            )
            avg = PRICE
            fills = (Fill(quantity_micros=filled, price_micros=PRICE),)
            status = (
                BrokerOrderStatus.FILLED
                if filled == request.quantity_micros
                else BrokerOrderStatus.PARTIALLY_FILLED
            )
            signed = filled if request.side.value == "BUY" else -filled
            self.positions[request.symbol] = (
                self.positions.get(request.symbol, 0) + signed
            )
        order = BrokerOrder(
            broker_order_id=f"brk-{len(self.orders) + 1}",
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            status=status,
            quantity_micros=request.quantity_micros,
            filled_quantity_micros=filled,
            avg_fill_price_micros=avg,
            fills=fills,
        )
        self.orders[request.client_order_id] = order
        return order

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        self._ready()
        order = self.orders.get(client_order_id)
        if order is None:
            raise BrokerRejectError(BrokerRejectReason.NOT_FOUND, status_code=404)
        return order

    def list_open_orders(self) -> tuple[BrokerOrder, ...]:
        self._ready()
        return tuple(
            order
            for order in self.orders.values()
            if order.status
            in {
                BrokerOrderStatus.ACCEPTED,
                BrokerOrderStatus.NEW,
                BrokerOrderStatus.PARTIALLY_FILLED,
                BrokerOrderStatus.PENDING,
            }
        )

    def list_positions(self) -> tuple[Position, ...]:
        self._ready()
        return tuple(
            Position(
                symbol=symbol,
                quantity_micros=qty,
                market_value_micros=qty * PRICE // 1_000_000,
                avg_entry_price_micros=PRICE,
            )
            for symbol, qty in sorted(self.positions.items())
            if qty
        )

    def get_account(self) -> Account:
        self._ready()
        return Account(
            cash_micros=self.cash_micros,
            equity_micros=self.cash_micros,
            buying_power_micros=self.cash_micros,
        )

    def cancel_order(self, broker_order_id: str) -> BrokerOrder:
        self._ready()
        for order in self.orders.values():
            if order.broker_order_id == broker_order_id:
                return order
        raise BrokerRejectError(BrokerRejectReason.NOT_FOUND, status_code=404)

    def _ready(self) -> None:
        if self.unreachable:
            raise RuntimeError("broker unreachable")


def buy_signal(*, asof_ts_us: int, signal_id: str = "sig-buy") -> Signal:
    return Signal(
        symbol="AAPL",
        side=SignalSide.BUY,
        asof_ts_us=asof_ts_us,
        strategy_id="strat-1",
        signal_id=signal_id,
        quantity_micros=QTY,
    )


def sell_signal(*, asof_ts_us: int, signal_id: str = "sig-sell") -> Signal:
    return Signal(
        symbol="AAPL",
        side=SignalSide.SELL,
        asof_ts_us=asof_ts_us,
        strategy_id="strat-1",
        signal_id=signal_id,
        quantity_micros=QTY,
    )
