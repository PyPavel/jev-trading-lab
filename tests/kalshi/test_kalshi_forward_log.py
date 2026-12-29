"""Kalshi snapshots feed the Polymarket forward-log Q8 eligibility path."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from jev_trading_lab.kalshi.collector import parse_markets_page, q8_fields
from jev_trading_lab.polymarket.forward_log import ForwardLogWriter, evaluate_g7

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kalshi"
WRITE_TIME = datetime(2026, 1, 5, 12, 0, 1, tzinfo=UTC)


def _page(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_collected_market_round_trips_into_q8_eligibility(tmp_path: Path) -> None:
    eligible = parse_markets_page(_page("markets_normal.json"), write_time=WRITE_TIME)
    short = parse_markets_page(
        _page("markets_short.json"),
        write_time=datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC),
    )
    one_sided = parse_markets_page(
        _page("markets_one_sided.json"), write_time=WRITE_TIME
    )
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        for snapshot, probability in (
            (eligible.markets[0], Decimal("0.55")),
            (short.markets[0], Decimal("0.55")),
            (one_sided.markets[0], Decimal("0.55")),
        ):
            fields = q8_fields(snapshot)
            assert fields["market_id"] == snapshot.ticker
            assert fields["event_id"] == snapshot.event_id
            assert fields["open_time"] == snapshot.open_time
            assert fields["close_time"] == snapshot.close_time
            assert fields["one_sided"] is snapshot.one_sided
            recorded = snapshot.close_time - timedelta(hours=24)
            if recorded < snapshot.open_time:
                recorded = snapshot.ts_utc
            market_probability = (
                snapshot.mid if snapshot.mid is not None else Decimal("0.5")
            )
            writer.append_forecast(
                market_id=str(fields["market_id"]),
                event_id=str(fields["event_id"]),
                recorded_ts=recorded,
                open_time=fields["open_time"],  # type: ignore[arg-type]
                close_time=fields["close_time"],  # type: ignore[arg-type]
                probability=probability,
                market_probability=market_probability,
                one_sided=bool(fields["one_sided"]),
            )
            writer.append_resolution(
                market_id=str(fields["market_id"]),
                resolved_ts=snapshot.close_time + timedelta(hours=1),
                outcome=1,
            )

    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    scored_ids = {row["market_id"] for row in result.scored}
    assert scored_ids == {"KXTEST-26JAN10-T50"}
    assert result.coverage["excluded_short_duration"] == 1
    assert result.coverage["excluded_one_sided"] == 1
    assert result.coverage["resolved_logged"] == 3
