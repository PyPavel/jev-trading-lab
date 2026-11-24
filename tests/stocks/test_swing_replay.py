from datetime import date
from pathlib import Path

from typer.testing import CliRunner

from jev_trading_lab.cli import app
from jev_trading_lab.stocks.calendar import XnysCalendar
from jev_trading_lab.stocks.market_data import DailyBar
from jev_trading_lab.stocks.swing_replay import replay

D = 1_000_000


def bars(sessions: tuple[date, ...], final_low: int = 96) -> tuple[DailyBar, ...]:
    return tuple(
        DailyBar(
            "AAPL", session, close * D, (close + 1) * D, (close - 1) * D, close * D, 200
        )
        for session, close in zip(sessions[:50], range(51, 101), strict=True)
    ) + (DailyBar("AAPL", sessions[50], 100 * D, 110 * D, final_low * D, 102 * D, 200),)


def test_paired_replay_holds_cash_until_next_open_then_reconciles() -> None:
    cal = XnysCalendar()
    sessions = cal.session_dates_strictly_after(date(2026, 6, 1), count=51)
    result = replay(
        cal,
        bars(sessions),
        {sessions[49]: (True, 23), sessions[50]: (False, 0)},
        sessions[49],
    )
    changed = replay(
        cal,
        bars(sessions, 98),
        {sessions[49]: (True, 23), sessions[50]: (False, 0)},
        sessions[49],
    )
    ai, control = result["ai"], result["benchmark"]
    assert ai["entries"] == control["entries"] == 1
    assert ai["exits"] == control["exits"] == 1
    assert ai["cash_micros"] == ai["equity_micros"]
    assert ai["equity_micros"] == control["equity_micros"] - 23
    assert ai["first_entry"] == changed["ai"]["first_entry"]
    assert ai["first_entry"] == sessions[50].isoformat()
    assert ai["realized_pnl_micros"] < changed["ai"]["realized_pnl_micros"]


def test_no_signal_is_no_ai_fill_and_cost_is_preserved() -> None:
    cal = XnysCalendar()
    sessions = cal.session_dates_strictly_after(date(2026, 6, 1), count=51)
    result = replay(
        cal,
        bars(sessions),
        {sessions[49]: (False, 101), sessions[50]: (False, 0)},
        sessions[49],
    )
    assert result["ai"]["entries"] == 0
    assert result["ai"]["equity_micros"] == 10_000 * D - 101
    assert result["benchmark"]["entries"] == 1


def test_final_calendar_session_leaves_position_open() -> None:
    cal = XnysCalendar()
    final = date(2036, 5, 30)
    sessions = cal.completed_sessions(cal.official_close_us(final), count=51)
    quiet = DailyBar("AAPL", final, 100 * D, 102 * D, 99 * D, 101 * D, 200)
    result = replay(
        cal,
        (*bars(sessions)[:-1], quiet),
        {sessions[49]: (True, 0), final: (False, 0)},
        sessions[49],
    )
    assert result["ai"]["first_entry"] == final.isoformat()
    assert result["ai"]["open_shares"] > 0
    assert result["ai"]["exits"] == 0


def test_cli_offline_report(tmp_path: Path) -> None:
    runner = CliRunner()
    source = Path(__file__).parents[1] / "fixtures" / "stocks" / "swing-demo.json"
    report = tmp_path / "report.json"
    result = runner.invoke(app, ["stocks", "replay-swing", "--fixture", str(source)])
    assert result.exit_code == 0, result.output
    report.write_text(result.output)
    assert '"benchmark"' in report.read_text()
    assert '"first_entry":"2026-08-13"' in report.read_text()
