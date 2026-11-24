"""Deterministic offline stock fill and exit rules; no order or broker interface."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.market_data import DailyBar

# ponytail: fixed replay scenario (5 bp spread + 5 bp slippage each side).
# A registered run needs frozen spread and date-effective fees, not these defaults.
_ADVERSE_BPS = 10
_BPS = 10_000


@dataclass(frozen=True, slots=True)
class Entry:
    symbol: str
    session: date
    price: int
    shares: int
    stop: int
    target: int

    @property
    def cash_debit(self) -> int:
        return self.shares * self.price


@dataclass(frozen=True, slots=True)
class Exit:
    entry: Entry
    session: date
    reason: Literal["stop", "target", "time"]
    reference: int
    price: int

    @property
    def cash_credit(self) -> int:
        return self.entry.shares * self.price

    @property
    def realized_pnl(self) -> int:
        return self.cash_credit - self.entry.cash_debit


def enter(
    calendar: XnysCalendar,
    symbol: str,
    decision_session: date,
    decision_close: int,
    atr: int,
    equity: int,
    cash: int,
    gross: int,
    sector: int,
    positions: int,
    session: date,
    available_us: int,
    open_price: int,
) -> Entry | None:
    """Model a long at the intended next session open, or leave the book unchanged."""
    values = (decision_close, atr, equity, cash, gross, sector, positions, open_price)
    if any(type(value) is not int or value < 0 for value in values):
        raise ValueError("entry requires nonnegative integer amounts")
    if not symbol or not decision_close or not atr or not open_price or sector > gross:
        raise ValueError("invalid opening price, ATR, symbol or exposure")
    calendar.official_close_us(decision_session)
    (scheduled,) = calendar.session_dates_strictly_after(decision_session, count=1)
    if (
        session != scheduled
        or not calendar.official_open_us(session)
        <= available_us
        < calendar.official_close_us(session)
        or abs(open_price - decision_close) * 10 > decision_close
        or positions >= 5
    ):
        return None
    price = (open_price * (_BPS + _ADVERSE_BPS) + _BPS - 1) // _BPS
    distance = 2 * atr
    if price <= distance:
        return None
    budget = min(cash, equity // 10, equity // 2 - gross, equity // 4 - sector)
    shares = min(equity // (200 * distance), budget // price)
    if shares <= 0:
        return None
    return Entry(symbol, session, price, shares, price - distance, price + 3 * atr)


def exit_for_bar(
    calendar: XnysCalendar, entry: Entry, bar: DailyBar, available_us: int
) -> Exit | None:
    """Inspect only completed bars. Gaps precede intraday high/low checks."""
    if bar.symbol != entry.symbol or bar.session < entry.session:
        raise ValueError("bar does not belong to this position")
    if available_us < calendar.official_close_us(bar.session):
        return None
    if not (
        0
        < bar.low_micros
        <= min(bar.open_micros, bar.close_micros)
        <= max(bar.open_micros, bar.close_micros)
        <= bar.high_micros
    ):
        raise ValueError("invalid exit bar prices")
    reason: Literal["stop", "target", "time"]
    if bar.open_micros <= entry.stop:
        reason, reference = "stop", bar.open_micros
    elif bar.open_micros >= entry.target:
        reason, reference = "target", bar.open_micros
    elif bar.low_micros <= entry.stop:
        reason, reference = "stop", entry.stop
    elif bar.high_micros >= entry.target:
        reason, reference = "target", entry.target
    elif calendar.sessions_inclusive(entry.session, bar.session) >= 10:
        reason, reference = "time", bar.close_micros
    else:
        return None
    price = reference * (_BPS - _ADVERSE_BPS) // _BPS
    return Exit(entry, bar.session, reason, reference, price)
