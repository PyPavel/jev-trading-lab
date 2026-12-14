"""Regression: _fetch_quote must time the quote from regularMarketTime.

Captured Yahoo chart v8 body for AAPL, interval=1d&range=5d, retrieved
2026-12-08T17:33:37Z. Public market data only; no cookies, crumbs, or tokens.
The same bytes are committed as
tests/fixtures/stocks/yahoo-aapl-chart-v8-2026-12-08.json.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.stocks import slice as stock_slice

# Frozen at 11:52 America/New_York on 2026-12-08. That day's daily bar open is
# 14:30:00Z, 8559 s earlier. regularMarketTime in this capture is later.
FROZEN_NOW = datetime(2026, 12, 8, 16, 52, 39, tzinfo=UTC)
RAW_CHART = (
    '{"chart":{"result":[{"meta":{"currency":"USD","symbol":"AAPL","exchang'
    'eName":"NMS","fullExchangeName":"NasdaqGS","instrumentType":"EQUITY","'
    'firstTradeDate":345479400,"regularMarketTime":1796751215,"hasPrePostMa'
    'rketData":true,"gmtoffset":-18000,"timezone":"EST","exchangeTimezoneNa'
    'me":"America/New_York","regularMarketPrice":351.75,"regularMarketChang'
    'ePercent":0.655,"fulldayPrice":351.75,"fulldayChange":2.29,"fulldayCha'
    'ngePercent":0.655,"fiftyTwoWeekHigh":360.83,"fiftyTwoWeekLow":243.42,"'
    'regularMarketDayHigh":353.38,"regularMarketDayLow":348.16,"regularMark'
    'etVolume":11474772,"longName":"Apple Inc.","shortName":"Apple Inc.","c'
    'hartPreviousClose":351.19,"priceHint":2,"currentTradingPeriod":{"pre":'
    '{"timezone":"EST","start":1796720400,"end":1796740200,"gmtoffset":-180'
    '00},"regular":{"timezone":"EST","start":1796740200,"end":1796763600,"g'
    'mtoffset":-18000},"post":{"timezone":"EST","start":1796763600,"end":17'
    '96778000,"gmtoffset":-18000}},"dataGranularity":"1d","range":"5d","val'
    'idRanges":["1d","5d","1mo","3mo","6mo","1y","2y","5y","10y","ytd","max'
    '"]},"timestamp":[1796221800,1796308200,1796394600,1796653800,179674020'
    '0],"indicators":{"quote":[{"volume":[30797300,33543900,34402400,299889'
    '00,11474772],"close":[350.95001220703125,346.8500061035156,345.8699951'
    '171875,349.4599914550781,351.75],"open":[352.07000732421875,349.489990'
    '234375,349.760009765625,348.8399963378906,350.6300048828125],"high":[3'
    "52.30999755859375,349.489990234375,350.9200134277344,352.1600036621094"
    ',353.3800048828125],"low":[349.4599914550781,343.7200012207031,344.269'
    '9890136719,345.3299865722656,348.1600036621094]}],"adjclose":[{"adjclo'
    'se":[350.95001220703125,346.8500061035156,345.8699951171875,349.459991'
    '4550781,351.75]}]}}],"error":null}}'
)


class _YahooResponse:
    status = 200

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.headers = self

    def get_content_type(self) -> str:
        return "application/json"

    def __enter__(self) -> _YahooResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return self._payload


def test_fetch_quote_age_is_last_trade_not_daily_bar_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uses only _fetch_quote(symbol) and a mocked HTTP body."""
    chart = json.loads(RAW_CHART)
    regular_market_time = chart["chart"]["result"][0]["meta"]["regularMarketTime"]
    expected = datetime.fromtimestamp(regular_market_time, UTC)

    def urlopen(*_args: object, **_kwargs: object) -> _YahooResponse:
        return _YahooResponse(RAW_CHART.encode())

    real_datetime = stock_slice.datetime

    class _Clock:
        @staticmethod
        def now(tz: object = None) -> datetime:
            del tz
            return FROZEN_NOW

        @staticmethod
        def fromtimestamp(stamp: float, tz: object = None) -> datetime:
            return real_datetime.fromtimestamp(stamp, tz)

        @staticmethod
        def fromisoformat(value: str) -> datetime:
            return real_datetime.fromisoformat(value)

    monkeypatch.setattr(stock_slice.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(stock_slice, "datetime", _Clock)

    quote = stock_slice._fetch_quote("AAPL")
    observed = datetime.fromisoformat(quote["timestamp"].replace("Z", "+00:00"))
    age = (FROZEN_NOW - observed).total_seconds()
    assert age <= 60, (
        f"age {age:.3f}s timestamp {quote['timestamp']} "
        f"age_seconds={quote['age_seconds']}"
    )
    assert observed == expected


def test_committed_chart_fixture_matches_captured_body() -> None:
    path = (
        Path(__file__).parents[1]
        / "fixtures/stocks/yahoo-aapl-chart-v8-2026-12-08.json"
    )
    assert path.read_text() == RAW_CHART
