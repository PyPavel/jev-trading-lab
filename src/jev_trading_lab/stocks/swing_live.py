"""Single-symbol scheduled paper experiment built on the causal swing replay."""

import hashlib
import http.client
import json
import sqlite3
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from jev_trading_lab.core.ids import canonical_json_bytes
from jev_trading_lab.core.time import datetime_to_utc_us, utc_us_to_datetime
from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.market_data import (
    DailyBar,
    _price,
    normalize_chart,
    session_window,
)
from jev_trading_lab.stocks.slice import (
    DEFAULT_SYMBOLS,
    Decision,
    SnapshotQuote,
    _chained_decision,
)
from jev_trading_lab.stocks.swing_replay import _atr, replay

Decider = Callable[[bytes, list[SnapshotQuote]], tuple[Decision, list[Decision]]]


def _payload(bar: DailyBar) -> dict[str, str | int]:
    return {**asdict(bar), "session": bar.session.isoformat()}


def _read_bar(value: dict[str, Any]) -> DailyBar:
    return DailyBar(**{**value, "session": date.fromisoformat(value["session"])})


def _stored(db: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    return list(
        db.execute(
            "SELECT session, bars, snapshot, result FROM cycles ORDER BY session"
        )
    )


def _summary(calendar: XnysCalendar, db: sqlite3.Connection) -> dict[str, Any]:
    rows = _stored(db)
    if not rows or any(result is None for _, _, _, result in rows):
        raise ValueError("unresolved provider attempt in the paper journal")
    bars = [_read_bar(bar) for _, payload, _, _ in rows for bar in json.loads(payload)]
    decisions = [json.loads(result) for _, _, _, result in rows if result is not None]
    signals = {
        date.fromisoformat(row[0]): (decision["buy"], decision["known_cost_micros"])
        for row, decision in zip(rows, decisions, strict=True)
    }
    report = replay(calendar, bars, signals, date.fromisoformat(rows[0][0]))
    unknown = sum(not decision["cost_complete"] for decision in decisions)
    ai = {
        **report["ai"],
        "equity_before_unknown_costs_micros": report["ai"]["equity_micros"],
    }
    if unknown:
        ai.update(cash_micros=None, equity_micros=None)
    return {
        **report,
        "ai": ai,
        "latest_disposition": decisions[-1].get("disposition", "legacy_unverified"),
        "session": rows[-1][0],
        "snapshot_sha256": hashlib.sha256(rows[-1][2].encode()).hexdigest(),
        "observations": len(rows),
        "symbol": bars[-1].symbol,
        "unknown_cost_sessions": unknown,
        "latest_stages": decisions[-1]["stages"],
    }


def observe_session(
    path: Path,
    calendar: XnysCalendar,
    captured: Sequence[DailyBar],
    at: datetime,
    decide: Decider,
    *,
    dividend_sessions: frozenset[date] = frozenset(),
    source_stamp: int | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Freeze a completed session before the next open; never rerun a reserved call."""
    window = session_window(captured, calendar, at, 50)
    latest = window[-1]
    if latest.symbol not in DEFAULT_SYMBOLS:
        raise ValueError("unsupported paper symbol")
    cutoff = datetime_to_utc_us(at)
    (following,) = calendar.session_dates_strictly_after(latest.session, count=1)
    deadline = calendar.official_open_us(following)
    if cutoff >= deadline:
        raise ValueError("decision arrived at or after the next open")
    session = latest.session.isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS cycles "
            "(session TEXT PRIMARY KEY, bars TEXT NOT NULL, "
            "snapshot TEXT NOT NULL, result TEXT)"
        )
        db.execute("BEGIN IMMEDIATE")
        rows = _stored(db)
        unknown_billing = False
        if rows:
            previous, _, previous_snapshot, previous_result = rows[-1]
            if json.loads(previous_snapshot)["quotes"][0]["symbol"] != latest.symbol:
                raise ValueError("paper journal cannot change symbols")
            if previous == session:
                return _summary(calendar, db)
            if previous_result is None:
                recovery = {
                    "buy": False,
                    "known_cost_micros": 0,
                    "cost_complete": False,
                    "stages": [],
                    "disposition": "interrupted_no_retry",
                    "completed_at": None,
                    "recovered_at": at.isoformat(),
                }
                db.execute(
                    "UPDATE cycles SET result=? WHERE session=?",
                    (json.dumps(recovery), previous),
                )
                unknown_billing = True
            unknown_billing = unknown_billing or any(
                outcome is None or not json.loads(outcome)["cost_complete"]
                for _, _, _, outcome in rows
            )
            if latest.session in dividend_sessions:
                raise ValueError(
                    "dividend accounting required; paper book not advanced"
                )
            if len(rows) >= 351:
                raise ValueError("paper journal reached its replay limit")
            (expected,) = calendar.session_dates_strictly_after(
                date.fromisoformat(previous), count=1
            )
            if expected != latest.session:
                raise ValueError(
                    "missing archived decision session; not backfilling AI"
                )
            frozen = [
                _read_bar(bar) for _, stored, _, _ in rows for bar in json.loads(stored)
            ]
            if tuple(frozen[-49:]) != window[:-1]:
                raise ValueError(
                    "provider revised frozen OHLCV; paper book not advanced"
                )
        if clock is not None and datetime_to_utc_us(clock()) >= deadline:
            raise ValueError("snapshot not reserved before next open")
        # Swing decides after the official close and fills at the next open.
        # The quote is that daily bar's close, not a last-trade tick. The
        # intraday freshness gate in slice._validate_quotes applies only to
        # observe_public; do not route this path through it.
        quote_stamp = (
            source_stamp * 1_000_000
            if source_stamp is not None
            else calendar.official_close_us(latest.session)
        )
        quotes: list[SnapshotQuote] = [
            {
                "symbol": latest.symbol,
                "timestamp": utc_us_to_datetime(quote_stamp).isoformat(),
                "price_micros": latest.close_micros,
                "previous_close_micros": window[-2].close_micros,
                "request_status": "success",
                "request_latency_ms": 0,
                "age_seconds": (cutoff - quote_stamp) // 1_000_000,
            }
        ]
        snapshot = canonical_json_bytes(
            {
                "session": session,
                "observed_at": at.isoformat(),
                "quotes": quotes,
                "completed_ohlcv": [_payload(bar) for bar in window],
                "atr14_micros": _atr(window),
            }
        )
        db.execute(
            "INSERT INTO cycles VALUES (?, ?, ?, NULL)",
            (
                session,
                json.dumps(
                    [_payload(bar) for bar in (window[-1:] if rows else window)]
                ),
                snapshot.decode(),
            ),
        )
        db.commit()
        decision, stages = (None, []) if unknown_billing else decide(snapshot, quotes)
        completed = clock() if clock is not None else at
        cost_complete = all(
            not stage["called"] or stage["cost_microdollars"] is not None
            for stage in stages
        )
        disposition = (
            "unknown_prior_billing"
            if decision is None
            else "missed_decision_cutoff"
            if datetime_to_utc_us(completed) >= deadline
            else "unknown_billing"
            if not cost_complete
            else decision["status"]
        )
        known_cost = sum(
            stage["cost_microdollars"] or 0 for stage in stages if stage["called"]
        )
        db.execute(
            "UPDATE cycles SET result=? WHERE session=? AND result IS NULL",
            (
                json.dumps(
                    {
                        "buy": disposition == "success"
                        and decision is not None
                        and decision["action"] == "BUY"
                        and decision["symbol"] == latest.symbol,
                        "known_cost_micros": known_cost,
                        "cost_complete": cost_complete,
                        "disposition": disposition,
                        "completed_at": completed.isoformat(),
                        "stages": [
                            {
                                "provider": stage.get("provider", "unknown"),
                                "called": stage["called"],
                                "status": stage["status"],
                                "latency_ms": stage.get("latency_ms", 0),
                                "cost_microdollars": stage["cost_microdollars"],
                            }
                            for stage in stages
                        ],
                    }
                ),
                session,
            ),
        )
        db.commit()
        return _summary(calendar, db)


def _final_source_stamp(
    meta: dict[str, Any], cal: XnysCalendar, bar: DailyBar, at: datetime
) -> int:
    """Require a source closing tick for the same session and matching daily close."""
    stamp = meta.get("regularMarketTime")
    periods = meta.get("currentTradingPeriod")
    regular = periods.get("regular") if isinstance(periods, dict) else None
    opening = cal.official_open_us(bar.session) // 1_000_000
    closing = cal.official_close_us(bar.session) // 1_000_000
    if (
        type(stamp) is not int
        or not closing <= stamp <= min(closing + 60, int(at.timestamp()))
        or not isinstance(regular, dict)
        or regular.get("start") != opening
        or regular.get("end") != closing
        or abs(_price(meta.get("regularMarketPrice")) - bar.close_micros) > 100
    ):
        raise ValueError("source has not confirmed the final close for this session")
    return stamp


def observe_swing(symbol: str, output_dir: Path) -> dict[str, Any]:
    """Fetch a bounded, read-only daily chart and run the direct two-provider chain."""
    if symbol not in DEFAULT_SYMBOLS:
        raise ValueError("unsupported paper symbol")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=3mo&events=div%2Csplits"
    request = urllib.request.Request(url, headers={"User-Agent": "jev-trading-lab/0.1"})
    requested = datetime.now(UTC)
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
        length = response.length
        if (
            response.status != 200
            or length is not None
            and not 0 <= length <= 1_000_000
        ):
            raise ValueError("daily price request failed")
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000 or length is not None and len(raw) != length:
        raise ValueError("invalid daily price response length")
    at = datetime.now(UTC)
    cal = XnysCalendar()
    payload = json.loads(raw)
    bars = normalize_chart(payload, symbol, cal, requested)
    latest = session_window(bars, cal, at, 50)[-1]
    result = payload["chart"]["result"][0]
    source_stamp = _final_source_stamp(result["meta"], cal, latest, at)
    events = result.get("events", {})
    if not isinstance(events, dict) or events.keys() - {"dividends"}:
        raise ValueError("unsupported corporate action; paper book not advanced")
    dividends = events.get("dividends", {})
    if not isinstance(dividends, dict):
        raise ValueError("invalid dividend data")
    dividend_sessions = set()
    for item in dividends.values():
        stamp = item.get("date") if isinstance(item, dict) else None
        if type(stamp) is not int or not 0 < stamp <= 2**32:
            raise ValueError("invalid dividend date")
        dividend_sessions.add(datetime.fromtimestamp(stamp, UTC).date())

    def decide(
        snapshot: bytes, quotes: list[SnapshotQuote]
    ) -> tuple[Decision, list[Decision]]:
        return _chained_decision(snapshot, quotes, before_deadline=before_deadline)

    (next_session,) = cal.session_dates_strictly_after(latest.session, count=1)
    deadline = cal.official_open_us(next_session)

    def before_deadline() -> bool:
        return datetime_to_utc_us(datetime.now(UTC)) < deadline

    try:
        return observe_session(
            output_dir / "swing.sqlite3",
            cal,
            bars,
            at,
            decide,
            dividend_sessions=frozenset(dividend_sessions),
            source_stamp=source_stamp,
            clock=lambda: datetime.now(UTC),
        )
    except http.client.HTTPException as error:
        raise ValueError("stock provider protocol error") from error
