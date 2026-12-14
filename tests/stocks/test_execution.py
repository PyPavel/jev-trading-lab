from datetime import date

import pytest

from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.execution import enter, exit_for_bar
from jev_trading_lab.stocks.market_data import DailyBar

DOLLAR = 1_000_000
CASH = 10_000 * DOLLAR
FRIDAY = date(2026, 11, 27)
MONDAY = date(2026, 11, 30)


def bar(session: date, op: int, hi: int, lo: int, close: int) -> DailyBar:
    return DailyBar(
        "AAPL", session, op * DOLLAR, hi * DOLLAR, lo * DOLLAR, close * DOLLAR, 100
    )


@pytest.fixture(scope="module")
def calendar() -> XnysCalendar:
    return XnysCalendar()


def test_only_next_session_and_after_open(calendar: XnysCalendar) -> None:
    opening = calendar.official_open_us(MONDAY)
    args = (calendar, "AAPL", FRIDAY, 100 * DOLLAR, 2 * DOLLAR, CASH, CASH, 0, 0, 0)
    assert enter(*args, MONDAY, opening - 1, 100 * DOLLAR) is None
    assert (
        enter(*args, date(2026, 12, 1), opening + 86_400_000_000, 100 * DOLLAR) is None
    )
    assert enter(*args, MONDAY, opening, 111 * DOLLAR) is None
    assert enter(*args, MONDAY, opening, 89 * DOLLAR) is None
    entry = enter(*args, MONDAY, opening, 100 * DOLLAR)
    assert entry is not None
    assert entry.price == 100_100_000
    assert entry.shares == 9
    assert entry.stop == entry.price - 4 * DOLLAR
    assert entry.target == entry.price + 6 * DOLLAR
    assert entry.cash_debit == entry.shares * entry.price


@pytest.mark.parametrize(
    "cash,gross,sector,positions",
    [
        (0, 0, 0, 0),
        (CASH, 5_000 * DOLLAR, 0, 1),
        (CASH, 2_500 * DOLLAR, 2_500 * DOLLAR, 1),
        (CASH, 0, 0, 5),
    ],
)
def test_portfolio_caps(calendar, cash, gross, sector, positions):
    assert (
        enter(
            calendar,
            "AAPL",
            FRIDAY,
            100 * DOLLAR,
            2 * DOLLAR,
            CASH,
            cash,
            gross,
            sector,
            positions,
            MONDAY,
            calendar.official_open_us(MONDAY),
            100 * DOLLAR,
        )
        is None
    )


def test_stop_first_gap_and_tenth_session(calendar: XnysCalendar) -> None:
    entry = enter(
        calendar,
        "AAPL",
        FRIDAY,
        100 * DOLLAR,
        2 * DOLLAR,
        CASH,
        CASH,
        0,
        0,
        0,
        MONDAY,
        calendar.official_open_us(MONDAY),
        100 * DOLLAR,
    )
    assert entry is not None
    sessions = (MONDAY, *calendar.session_dates_strictly_after(MONDAY, count=10))
    cutoff = calendar.official_close_us(MONDAY)
    collision = bar(MONDAY, 100, 108, 95, 100)
    assert exit_for_bar(calendar, entry, collision, cutoff - 1) is None
    result = exit_for_bar(calendar, entry, collision, cutoff)
    assert result is not None
    assert result.reason == "stop"
    assert result.reference == entry.stop
    assert result.realized_pnl == result.cash_credit - entry.cash_debit
    gap = exit_for_bar(
        calendar,
        entry,
        bar(sessions[1], 92, 105, 90, 100),
        calendar.official_close_us(sessions[1]),
    )
    assert gap is not None and gap.reason == "stop" and gap.reference == 92 * DOLLAR
    assert (
        exit_for_bar(
            calendar,
            entry,
            bar(sessions[8], 100, 101, 99, 100),
            calendar.official_close_us(sessions[8]),
        )
        is None
    )
    timed = exit_for_bar(
        calendar,
        entry,
        bar(sessions[9], 100, 101, 99, 100),
        calendar.official_close_us(sessions[9]),
    )
    assert timed is not None and timed.reason == "time"
