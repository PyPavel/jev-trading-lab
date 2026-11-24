"""Long/cash benchmark on a validated, contiguous exchange-session window."""

from collections.abc import Sequence

from jev_trading_lab.stocks.market_data import DailyBar


def swing_long(window: Sequence[DailyBar]) -> bool:
    """Long only above SMA50 with positive 5- and 20-session returns."""
    if len(window) < 50:
        raise ValueError("benchmark requires 50 completed sessions")
    closes = tuple(bar.close_micros for bar in window[-50:])
    return (
        50 * closes[-1] > sum(closes)
        and closes[-1] > closes[-6]
        and closes[-1] > closes[-21]
    )
