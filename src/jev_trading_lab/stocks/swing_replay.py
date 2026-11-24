"""Offline single-symbol comparison using prerecorded AI signals, not live inference."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import TypedDict

from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.control import swing_long
from jev_trading_lab.stocks.execution import Entry, enter, exit_for_bar
from jev_trading_lab.stocks.market_data import DailyBar, normalize_chart

_STARTING = 10_000_000_000


class Report(TypedDict):
    cash_micros: int
    equity_micros: int
    realized_pnl_micros: int
    unrealized_pnl_micros: int
    model_cost_micros: int
    entries: int
    exits: int
    wins: int
    losses: int
    flat: int
    first_entry: str | None
    open_shares: int


@dataclass
class _Book:
    cash: int = _STARTING
    position: Entry | None = None
    intent: tuple[date, int, int] | None = None
    realized: int = 0
    cost: int = 0
    entries: int = 0
    exits: int = 0
    wins: int = 0
    losses: int = 0
    first_entry: str | None = None

    def report(self, close: int) -> Report:
        value = self.position.shares * close if self.position else 0
        basis = self.position.cash_debit if self.position else 0
        unrealized = value - basis
        equity = self.cash + value
        if equity != _STARTING + self.realized + unrealized - self.cost:
            raise RuntimeError("replay cash and P&L do not reconcile")
        return {
            "cash_micros": self.cash,
            "equity_micros": equity,
            "realized_pnl_micros": self.realized,
            "unrealized_pnl_micros": unrealized,
            "model_cost_micros": self.cost,
            "entries": self.entries,
            "exits": self.exits,
            "wins": self.wins,
            "losses": self.losses,
            "flat": self.exits - self.wins - self.losses,
            "first_entry": self.first_entry,
            "open_shares": self.position.shares if self.position else 0,
        }


def _atr(window: Sequence[DailyBar]) -> int:
    """14-session arithmetic mean true range, rounded up to a microdollar."""
    closes = window[-15:-1]
    highs_lows = window[-14:]
    total = sum(
        max(bar.high_micros, prior.close_micros)
        - min(bar.low_micros, prior.close_micros)
        for prior, bar in zip(closes, highs_lows, strict=True)
    )
    return (total + 13) // 14


def replay(
    calendar: XnysCalendar,
    bars: Sequence[DailyBar],
    ai_signals: Mapping[date, tuple[bool, int]],
    first_decision: date,
) -> dict[str, Report]:
    """Replay one contiguous symbol with isolated cash and identical execution rules."""
    if not 50 <= len(bars) <= 400 or len({bar.symbol for bar in bars}) != 1:
        raise ValueError("replay needs 50–400 bars of one symbol")
    sessions = tuple(bar.session for bar in bars)
    expected = calendar.completed_sessions(
        calendar.official_close_us(sessions[-1]), count=len(bars)
    )
    if sessions != expected or first_decision not in sessions[49:]:
        raise ValueError("replay bars or first decision are not contiguous sessions")
    for bar in bars:
        prices = (bar.open_micros, bar.low_micros, bar.high_micros, bar.close_micros)
        if any(
            type(value) is not int or not 0 < value <= 10**12 for value in prices
        ) or not (
            bar.low_micros
            <= min(bar.open_micros, bar.close_micros)
            <= max(bar.open_micros, bar.close_micros)
            <= bar.high_micros
        ):
            raise ValueError("invalid replay prices")
    if set(ai_signals) != {
        session for session in sessions if session >= first_decision
    }:
        raise ValueError(
            "record a signal or explicit abstention for every decision session"
        )
    if any(
        type(buy) is not bool or type(cost) is not int or not 0 <= cost <= _STARTING
        for buy, cost in ai_signals.values()
    ):
        raise ValueError("invalid recorded signal or model cost")
    ai, benchmark = _Book(), _Book()
    for i, bar in enumerate(bars):
        if bar.session < first_decision:
            continue
        opening = calendar.official_open_us(bar.session)
        closing = calendar.official_close_us(bar.session)
        for book in (ai, benchmark):
            if book.intent is not None:
                decision, reference, atr = book.intent
                book.intent = None
                book.position = enter(
                    calendar,
                    bar.symbol,
                    decision,
                    reference,
                    atr,
                    book.cash,
                    book.cash,
                    0,
                    0,
                    0,
                    bar.session,
                    opening,
                    bar.open_micros,
                )
                if book.position:
                    book.cash -= book.position.cash_debit
                    book.entries += 1
                    book.first_entry = book.first_entry or bar.session.isoformat()
            if book.position is not None:
                sale = exit_for_bar(calendar, book.position, bar, closing)
                if sale is not None:
                    book.position = None
                    book.cash += sale.cash_credit
                    book.realized += sale.realized_pnl
                    book.exits += 1
                    book.wins += sale.realized_pnl > 0
                    book.losses += sale.realized_pnl < 0
        buy, cost = ai_signals[bar.session]
        if cost > ai.cash:
            raise ValueError("recorded model cost exceeds available replay cash")
        ai.cash -= cost
        ai.cost += cost
        window = bars[i - 49 : i + 1]
        atr = _atr(window)
        for book, long in ((ai, buy), (benchmark, swing_long(window))):
            if book.position is None and long and atr:
                book.intent = (bar.session, bar.close_micros, atr)
    return {
        "ai": ai.report(bars[-1].close_micros),
        "benchmark": benchmark.report(bars[-1].close_micros),
    }


def replay_fixture(path: Path) -> dict[str, Report]:
    """Read a bounded chart fixture without credentials or network access."""
    with path.open("rb") as stream:
        raw = stream.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("replay fixture is too large")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {
        "symbol",
        "first_decision",
        "last_session",
        "chart",
        "signals",
    }:
        raise ValueError("invalid replay fixture shape")
    symbol = value["symbol"]
    signals = value["signals"]
    if not isinstance(symbol, str) or not isinstance(signals, dict):
        raise ValueError("invalid replay symbol or signals")
    cal = XnysCalendar()
    last = date.fromisoformat(value["last_session"])
    cutoff = datetime.combine(last, time.max, tzinfo=UTC)
    cal.official_close_us(last)
    bars = normalize_chart({"chart": value["chart"]}, symbol, cal, cutoff)
    if not bars or bars[-1].session != last:
        raise ValueError("missing final replay bar")
    recorded = {}
    for key, signal in signals.items():
        day = date.fromisoformat(key)
        if day.isoformat() != key or not isinstance(signal, list) or len(signal) != 2:
            raise ValueError("invalid recorded AI signal")
        recorded[day] = (signal[0], signal[1])
    return replay(cal, bars, recorded, date.fromisoformat(value["first_decision"]))
