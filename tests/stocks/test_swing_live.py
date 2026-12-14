from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_trading_lab.cli import app
from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.slice import Decision, SnapshotQuote
from tests.stocks.test_swing_replay import bars


def test_swing_uses_daily_bar_close_and_not_the_freshness_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jev_trading_lab.stocks import slice as stock_slice
    from jev_trading_lab.stocks.swing_live import observe_session

    def gate_must_not_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("intraday freshness gate must not run for swing")

    monkeypatch.setattr(stock_slice, "_validate_quotes", gate_must_not_run)
    calendar = XnysCalendar()
    sessions = calendar.session_dates_strictly_after(date(2026, 6, 1), count=51)
    observed = bars(sessions)
    session = sessions[49]
    at = utc_us_to_datetime(calendar.official_close_us(session))

    def decide(
        snapshot: bytes, quotes: list[SnapshotQuote]
    ) -> tuple[Decision, list[Decision]]:
        del snapshot, quotes
        decision: Decision = {
            "provider": "jev",
            "model": "fixture",
            "action": "HOLD",
            "symbol": None,
            "status": "success",
            "called": False,
            "confidence_micros": 0,
            "latency_ms": 0,
            "input_tokens": None,
            "output_tokens": None,
            "cost_microdollars": 0,
        }
        return decision, [decision]

    observe_session(tmp_path / "swing.sqlite3", calendar, observed[:-1], at, decide)

    import json
    import sqlite3

    snapshot = json.loads(
        sqlite3.connect(tmp_path / "swing.sqlite3")
        .execute("SELECT snapshot FROM cycles")
        .fetchone()[0]
    )
    quote = snapshot["quotes"][0]
    assert quote["timestamp"] == at.isoformat()
    assert quote["price_micros"] == observed[49].close_micros
    assert "regularMarket" not in json.dumps(quote)


def test_observe_swing_command_is_available() -> None:
    result = CliRunner().invoke(app, ["stocks", "observe-swing", "--help"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("known_cost", [True, False])
def test_real_paper_book_reopens_and_fills_on_next_session(
    tmp_path: Path,
    known_cost: bool,
) -> None:
    from jev_trading_lab.stocks.swing_live import observe_session

    calendar = XnysCalendar()
    sessions = calendar.session_dates_strictly_after(date(2026, 6, 1), count=51)
    observed = bars(sessions)
    db = tmp_path / "swing.sqlite3"
    calls = []

    def decide(
        snapshot: bytes, quotes: list[SnapshotQuote]
    ) -> tuple[Decision, list[Decision]]:
        calls.append((snapshot, quotes))
        decision: Decision = {
            "provider": "jev",
            "model": "fixture",
            "action": "BUY",
            "symbol": "AAPL",
            "status": "success",
            "called": True,
            "confidence_micros": 900_000,
            "latency_ms": 0,
            "input_tokens": 1,
            "output_tokens": 1,
            "cost_microdollars": 23 if known_cost else None,
        }
        return decision, [decision]

    def close(session):
        return utc_us_to_datetime(calendar.official_close_us(session))

    first = observe_session(db, calendar, observed[:-1], close(sessions[49]), decide)
    assert first["ai"]["entries"] == 0
    repeat = observe_session(db, calendar, observed[:-1], close(sessions[49]), decide)
    assert repeat["ai"] == first["ai"] and len(calls) == 1
    revised = (*observed[:-2], replace(observed[-2], volume=123), observed[-1])
    with pytest.raises(ValueError, match="revised frozen OHLCV"):
        observe_session(db, calendar, revised, close(sessions[50]), decide)
    assert len(calls) == 1
    second = observe_session(db, calendar, observed, close(sessions[50]), decide)
    assert second["benchmark"]["exits"] == 1
    if known_cost:
        assert len(calls) == 2
        assert second["ai"]["exits"] == 1
        assert (
            second["ai"]["equity_micros"] == second["benchmark"]["equity_micros"] - 46
        )
    else:
        assert len(calls) == 1
        assert second["ai"]["entries"] == 0
        assert second["ai"]["equity_micros"] is None


def test_unresolved_attempt_is_never_automatically_rebilled(tmp_path: Path) -> None:
    from jev_trading_lab.stocks.swing_live import observe_session

    cal = XnysCalendar()
    sessions = cal.session_dates_strictly_after(date(2026, 6, 1), count=51)
    captured = bars(sessions)[:-1]
    at = utc_us_to_datetime(cal.official_close_us(sessions[49]))
    db = tmp_path / "swing.sqlite3"
    calls = 0

    def interrupted(snapshot, quotes):
        nonlocal calls
        calls += 1
        raise OSError("interrupted after request")

    with pytest.raises(OSError, match="interrupted after request"):
        observe_session(db, cal, captured, at, interrupted)
    with pytest.raises(ValueError, match="unresolved provider attempt"):
        observe_session(db, cal, captured, at, interrupted)
    assert calls == 1
    next_at = utc_us_to_datetime(cal.official_close_us(sessions[-1]))
    recovered = observe_session(db, cal, bars(sessions), next_at, interrupted)
    assert recovered["ai"]["equity_micros"] is None
    assert recovered["benchmark"]["exits"] == 1
    assert calls == 1  # Unknown billing blocks further AI spend, not benchmark exits.


def test_reject_unconfirmed_daily_close() -> None:
    from jev_trading_lab.stocks.swing_live import _final_source_stamp

    cal = XnysCalendar()
    day = date(2026, 11, 24)
    latest = bars(cal.completed_sessions(cal.official_close_us(day), count=51))[-1]
    opening = cal.official_open_us(day) // 1_000_000
    closing = cal.official_close_us(day) // 1_000_000
    at = utc_us_to_datetime(cal.official_close_us(day)) + timedelta(seconds=10)
    meta = {
        "regularMarketTime": closing - 900,
        "regularMarketPrice": 102,
        "currentTradingPeriod": {"regular": {"start": opening, "end": closing}},
    }
    with pytest.raises(ValueError, match="final close"):
        _final_source_stamp(meta, cal, latest, at)
    meta["regularMarketTime"] = closing + 1
    assert _final_source_stamp(meta, cal, latest, at) == closing + 1
    meta["regularMarketPrice"] = 99
    with pytest.raises(ValueError, match="final close"):
        _final_source_stamp(meta, cal, latest, at)


def test_chain_checks_deadline_before_jev(monkeypatch: pytest.MonkeyPatch) -> None:
    from jev_trading_lab.stocks import slice as stock_slice

    calls = []

    def respond(provider, snapshot, quotes, **options):
        calls.append(provider)
        return {
            "status": "success",
            "research_brief": {"summary": "research"},
            "called": True,
            "latency_ms": 1,
            "cost_microdollars": 23,
        }

    monkeypatch.setattr(stock_slice, "_provider_decision", respond)
    times = iter((True, False))
    result, stages = stock_slice._chained_decision(
        b"{}", [], before_deadline=lambda: next(times)
    )
    assert calls == ["openai"]
    assert stages[1]["status"] == "missed_decision_cutoff"
    assert result["action"] == "HOLD" and result["cost_microdollars"] == 23


def test_late_first_decision_does_not_call_provider(tmp_path: Path) -> None:
    from jev_trading_lab.stocks.swing_live import observe_session

    cal = XnysCalendar()
    sessions = cal.session_dates_strictly_after(date(2026, 6, 1), count=51)
    now = utc_us_to_datetime(cal.official_open_us(sessions[-1]))

    def decide(snapshot, quotes) -> tuple[Decision, list[Decision]]:
        pytest.fail("provider must not be called after the next open")

    with pytest.raises(ValueError, match="next open"):
        observe_session(
            tmp_path / "swing.sqlite3", cal, bars(sessions)[:-1], now, decide
        )
