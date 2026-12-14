"""Normalize captured Yahoo chart bars against the frozen exchange schedule."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from jev_trading_lab.core.time import datetime_to_utc_us, utc_us_to_datetime
from jev_trading_lab.stocks.calendar import CALENDAR_TIMEZONE, XnysCalendar

_MICROS = 1_000_000
_FIELDS = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True, slots=True)
class DailyBar:
    symbol: str
    session: date
    open_micros: int
    high_micros: int
    low_micros: int
    close_micros: int
    volume: int


def _price(value: object) -> int:
    if type(value) not in (int, float):
        raise ValueError("invalid OHLCV price")
    number = Decimal(str(value))
    if not number.is_finite() or not 0 < number <= 1_000_000:
        raise ValueError("invalid OHLCV price")
    price = int((number * _MICROS).to_integral_value(rounding=ROUND_HALF_EVEN))
    if price <= 0:
        raise ValueError("invalid OHLCV price")
    return price


def normalize_chart(
    payload: object, symbol: str, calendar: XnysCalendar, cutoff: datetime
) -> tuple[DailyBar, ...]:
    """Accept regular daily bars; this does not certify historical data vintages."""
    cutoff_us = datetime_to_utc_us(cutoff)
    if not isinstance(payload, dict) or not isinstance(payload.get("chart"), dict):
        raise ValueError("invalid Yahoo chart envelope")
    chart = payload["chart"]
    results = chart.get("result")
    if (
        "error" not in chart
        or chart["error"] is not None
        or not isinstance(results, list)
        or len(results) != 1
        or not isinstance(result := results[0], dict)
    ):
        raise ValueError("invalid Yahoo chart result")
    meta = result.get("meta")
    if not isinstance(meta, dict) or any(
        meta.get(key) != expected
        for key, expected in (
            ("symbol", symbol),
            ("exchangeTimezoneName", CALENDAR_TIMEZONE),
            ("instrumentType", "EQUITY"),
            ("currency", "USD"),
        )
    ):
        raise ValueError("unexpected Yahoo chart instrument")
    if meta.get("dataGranularity") != "1d":
        raise ValueError("unexpected Yahoo chart granularity")
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    if (
        not isinstance(timestamps, list)
        or not 1 <= len(timestamps) <= 400
        or not isinstance(quotes, list)
        or len(quotes) != 1
        or not isinstance(columns := quotes[0], dict)
        or any(
            not isinstance(columns.get(key), list)
            or len(columns[key]) != len(timestamps)
            for key in _FIELDS
        )
    ):
        raise ValueError("invalid OHLCV shape")
    bars = []
    previous = 0
    zone = ZoneInfo(CALENDAR_TIMEZONE)
    for i, stamp in enumerate(timestamps):
        if type(stamp) is not int or not previous < stamp <= 2**32:
            raise ValueError("invalid or duplicate OHLCV timestamp")
        previous = stamp
        stamp_us = stamp * _MICROS
        session = utc_us_to_datetime(stamp_us).astimezone(zone).date()
        if stamp_us != calendar.official_open_us(session):
            raise ValueError("daily OHLCV timestamp does not match official open")
        if calendar.official_close_us(session) > cutoff_us:
            continue
        op, hi, lo, cl = (_price(columns[key][i]) for key in _FIELDS[:4])
        volume = columns["volume"][i]
        if (
            lo > min(op, cl)
            or hi < max(op, cl)
            or type(volume) is not int
            or volume < 0
        ):
            raise ValueError("invalid OHLCV range or volume")
        bars.append(DailyBar(symbol, session, op, hi, lo, cl, volume))
    return tuple(bars)


def session_window(
    bars: Sequence[DailyBar], calendar: XnysCalendar, cutoff: datetime, count: int
) -> tuple[DailyBar, ...]:
    """Reject stale or gapped inputs, rather than shifting the window backwards."""
    expected = calendar.completed_sessions(datetime_to_utc_us(cutoff), count=count)
    by_session = {bar.session: bar for bar in bars}
    if len(by_session) != len(bars) or len({bar.symbol for bar in bars}) > 1:
        raise ValueError("OHLCV must contain unique sessions for one symbol")
    try:
        return tuple(by_session[session] for session in expected)
    except KeyError as error:
        raise ValueError(f"missing completed session: {error.args[0]}") from error
