"""Parse recorded synthetic Kalshi market fixtures fail-closed."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from jev_trading_lab.kalshi.collector import parse_markets_page

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kalshi"
WRITE_TIME = datetime(2026, 1, 5, 12, 0, 1, tzinfo=UTC)


def _load(name: str) -> dict[str, object]:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_parse_normal_market_fields() -> None:
    page = parse_markets_page(_load("markets_normal.json"), write_time=WRITE_TIME)
    assert page.cursor == ""
    assert len(page.markets) == 1
    market = page.markets[0]
    assert market.ticker == "KXTEST-26JAN10-T50"
    assert market.event_ticker == "KXTEST-26JAN10"
    assert market.event_id == "KXTEST-26JAN10"
    assert market.bid == Decimal("0.4100")
    assert market.ask == Decimal("0.4300")
    assert market.mid == Decimal("0.4200")
    assert market.ts_utc == datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    assert market.open_time == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert market.close_time == datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    assert market.one_sided is False
    assert market.ts_utc.tzinfo is not None
    assert market.ts_utc <= WRITE_TIME


def test_parse_one_sided_book() -> None:
    page = parse_markets_page(_load("markets_one_sided.json"), write_time=WRITE_TIME)
    market = page.markets[0]
    assert market.bid == Decimal("0.4100")
    assert market.ask is None
    assert market.mid is None
    assert market.one_sided is True


def test_parse_zero_book_is_one_sided() -> None:
    page = parse_markets_page(_load("markets_zero.json"), write_time=WRITE_TIME)
    market = page.markets[0]
    assert market.bid is None
    assert market.ask is None
    assert market.mid is None
    assert market.one_sided is True


def test_parse_live_shaped_empty_ask_is_one_sided() -> None:
    payload = _load("markets_normal.json")
    markets = payload["markets"]
    assert isinstance(markets, list)
    row = dict(markets[0])
    row["yes_ask_dollars"] = "1.0000"
    row["yes_ask_size_fp"] = "0.00"
    payload["markets"] = [row]
    market = parse_markets_page(payload, write_time=WRITE_TIME).markets[0]
    assert market.bid == Decimal("0.4100")
    assert market.ask is None
    assert market.mid is None
    assert market.one_sided is True


def test_parse_crossed_book_is_rejected() -> None:
    with pytest.raises(ValueError, match="crossed"):
        parse_markets_page(_load("markets_crossed.json"), write_time=WRITE_TIME)


def test_parse_empty_market_list() -> None:
    page = parse_markets_page(_load("markets_empty.json"), write_time=WRITE_TIME)
    assert page.markets == ()
    assert page.cursor == ""


def test_parse_pagination_cursor() -> None:
    page = parse_markets_page(_load("markets_page1.json"), write_time=WRITE_TIME)
    assert page.cursor == "cursor-page-2"
    assert page.markets[0].ticker == "KXPAGE-A"


def test_parse_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware|naive|UTC"):
        parse_markets_page(_load("markets_naive_ts.json"), write_time=WRITE_TIME)


def test_parse_rejects_missing_timestamp() -> None:
    with pytest.raises(ValueError, match="updated_time|missing|timestamp"):
        parse_markets_page(_load("markets_missing_ts.json"), write_time=WRITE_TIME)


def test_parse_rejects_ts_later_than_write_time() -> None:
    payload = _load("markets_normal.json")
    markets = payload["markets"]
    assert isinstance(markets, list)
    row = dict(markets[0])
    row["updated_time"] = (WRITE_TIME + timedelta(seconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    payload["markets"] = [row]
    with pytest.raises(ValueError, match="write time|later"):
        parse_markets_page(payload, write_time=WRITE_TIME)


def test_parse_rejects_naive_write_time() -> None:
    with pytest.raises(ValueError, match="timezone-aware|UTC"):
        parse_markets_page(
            _load("markets_normal.json"),
            write_time=datetime(2026, 1, 5, 12, 0, 1),
        )
