from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.control import swing_long
from jev_trading_lab.stocks.market_data import normalize_chart, session_window


@pytest.fixture(scope="module")
def calendar() -> XnysCalendar:
    return XnysCalendar()


def chart(days: tuple[date, ...], closes: list[int]) -> dict:
    def stamp(day: date) -> int:
        return int(
            datetime(
                day.year, day.month, day.day, 9, 30, tzinfo=ZoneInfo("America/New_York")
            ).timestamp()
        )

    return {
        "chart": {
            "error": None,
            "result": [
                {
                    "meta": {
                        "symbol": "AAPL",
                        "exchangeTimezoneName": "America/New_York",
                        "dataGranularity": "1d",
                        "instrumentType": "EQUITY",
                        "currency": "USD",
                        "exchangeName": "NMS",
                    },
                    "timestamp": [stamp(day) for day in days],
                    "indicators": {
                        "quote": [
                            {
                                "open": closes,
                                "close": closes,
                                "high": [c + 1 for c in closes],
                                "low": [c - 1 for c in closes],
                                "volume": [200] * len(days),
                            }
                        ]
                    },
                }
            ],
        }
    }


def test_completed_sessions_exclude_in_progress_bar(calendar: XnysCalendar) -> None:
    days = (date(2026, 11, 23), date(2026, 11, 24))
    at = datetime(2026, 11, 24, 18, tzinfo=UTC)
    bars = normalize_chart(chart(days, [100, 120]), "AAPL", calendar, at)
    assert session_window(bars, calendar, at, 1)[0].session == days[0]
    assert bars[0].open_micros == 100_000_000
    assert bars[0].volume == 200
    assert len(bars) == 1


def test_stale_or_misaligned_completed_sessions_fail(calendar: XnysCalendar) -> None:
    at = datetime(2026, 11, 25, 1, tzinfo=UTC)
    bars = normalize_chart(chart((date(2026, 11, 23),), [100]), "AAPL", calendar, at)
    with pytest.raises(ValueError, match="missing completed session"):
        session_window(bars, calendar, at, 1)
    invalid = chart((date(2026, 11, 23),), [100])
    invalid["chart"]["result"][0]["timestamp"][0] += 60
    with pytest.raises(ValueError, match="official open"):
        normalize_chart(invalid, "AAPL", calendar, at)


def test_intraday_open_stamp_is_not_a_daily_bar(calendar: XnysCalendar) -> None:
    payload = chart((date(2026, 11, 23),), [100])
    payload["chart"]["result"][0]["meta"]["dataGranularity"] = "1h"
    with pytest.raises(ValueError, match="granularity"):
        normalize_chart(payload, "AAPL", calendar, datetime(2026, 11, 24, tzinfo=UTC))


def test_schema_drift_rejected(calendar: XnysCalendar) -> None:
    payload = chart((date(2026, 11, 23),), [100])
    payload["chart"]["result"][0]["indicators"]["quote"][0]["volume"] = []
    with pytest.raises(ValueError, match="OHLCV"):
        normalize_chart(payload, "AAPL", calendar, datetime(2026, 11, 24, tzinfo=UTC))


def test_benchmark_exact_rule_and_future_independence(calendar: XnysCalendar) -> None:
    dates = calendar.session_dates_strictly_after(date(2026, 8, 31), count=52)
    cutoff = datetime.combine(dates[-2], datetime.max.time(), tzinfo=UTC)
    window = session_window(
        normalize_chart(
            chart(dates, list(range(50, 101)) + [1_000]), "AAPL", calendar, cutoff
        ),
        calendar,
        cutoff,
        51,
    )
    changed = session_window(
        normalize_chart(
            chart(dates, list(range(50, 101)) + [3]), "AAPL", calendar, cutoff
        ),
        calendar,
        cutoff,
        51,
    )
    assert window == changed
    assert swing_long(window)
    down = session_window(
        normalize_chart(
            chart(dates, list(range(151, 99, -1))), "AAPL", calendar, cutoff
        ),
        calendar,
        cutoff,
        51,
    )
    assert not swing_long(down)
