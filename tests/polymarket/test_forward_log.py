"""Q8 forecast eligibility, G7 scoring, T12 immutability, and hash-chain integrity."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from jev_trading_lab.core.ids import canonical_json_bytes
from jev_trading_lab.metrics import (
    brier,
    brier_market,
    delta_brier,
    delta_brier_ci95_high,
    log_loss,
)
from jev_trading_lab.polymarket.forward_log import (
    ForwardLogWriter,
    entry_hash,
    evaluate_g7,
    replay_log,
    verify_log,
)

_OPEN = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_CLOSE = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
_CUTOFF_ELIGIBLE = _CLOSE - timedelta(hours=24)


def _forecast(
    writer: ForwardLogWriter,
    *,
    market_id: str,
    event_id: str,
    recorded_ts: datetime,
    probability: Decimal = Decimal("0.7"),
    market_probability: Decimal = Decimal("0.5"),
    open_time: datetime = _OPEN,
    close_time: datetime = _CLOSE,
    one_sided: bool = False,
    model_cutoff_date: datetime | None = None,
) -> dict[str, object]:
    return writer.append_forecast(
        market_id=market_id,
        event_id=event_id,
        recorded_ts=recorded_ts,
        open_time=open_time,
        close_time=close_time,
        probability=probability,
        market_probability=market_probability,
        one_sided=one_sided,
        model_cutoff_date=model_cutoff_date,
    )


def _resolve(
    writer: ForwardLogWriter,
    *,
    market_id: str,
    outcome: int,
    resolved_ts: datetime | None = None,
) -> dict[str, object]:
    return writer.append_resolution(
        market_id=market_id,
        resolved_ts=_CLOSE + timedelta(hours=1) if resolved_ts is None else resolved_ts,
        outcome=outcome,
    )


def test_q8_exact_cutoff_and_one_microsecond_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        exact = _forecast(
            writer,
            market_id="m-exact",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        before = _forecast(
            writer,
            market_id="m-before",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE - timedelta(microseconds=1),
        )
        after = _forecast(
            writer,
            market_id="m-after",
            event_id="e2",
            recorded_ts=_CUTOFF_ELIGIBLE + timedelta(microseconds=1),
        )
        _resolve(writer, market_id="m-exact", outcome=1)
        _resolve(writer, market_id="m-before", outcome=1)
        _resolve(writer, market_id="m-after", outcome=1)

    verify_log(path)
    assert exact["recorded_ts_us"] == before["recorded_ts_us"] + 1
    result = evaluate_g7(path, resamples=10_000, seed=1, is_llm=False)
    scored_ids = {row["market_id"] for row in result.scored}
    assert scored_ids == {"m-exact", "m-before"}
    assert "m-after" not in scored_ids
    assert result.coverage["scored_markets"] == 2
    assert after["kind"] == "forecast"


def test_last_valid_forecast_before_cutoff_is_selected(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE - timedelta(hours=2),
            probability=Decimal("0.2"),
        )
        last_valid = _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
            probability=Decimal("0.9"),
        )
        _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE + timedelta(hours=1),
            probability=Decimal("0.1"),
        )
        _resolve(writer, market_id="m1", outcome=1)

    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    assert len(result.scored) == 1
    assert result.scored[0]["probability"] == Decimal("0.9")
    assert result.scored[0]["entry_hash"] == last_valid["entry_hash"]
    assert result.brier == brier((Decimal("0.9"),), (1,))


def test_short_duration_and_one_sided_are_excluded_from_g7(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    short_close = _OPEN + timedelta(hours=23, minutes=59)
    with ForwardLogWriter(path) as writer:
        _forecast(
            writer,
            market_id="ok",
            event_id="e-ok",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        _forecast(
            writer,
            market_id="short",
            event_id="e-short",
            recorded_ts=_OPEN + timedelta(hours=1),
            close_time=short_close,
        )
        _forecast(
            writer,
            market_id="onesided",
            event_id="e-one",
            recorded_ts=_CUTOFF_ELIGIBLE,
            one_sided=True,
        )
        _resolve(writer, market_id="ok", outcome=1)
        _resolve(
            writer,
            market_id="short",
            outcome=0,
            resolved_ts=short_close + timedelta(hours=1),
        )
        _resolve(writer, market_id="onesided", outcome=1)

    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    assert result.coverage["scored_markets"] == 1
    assert result.coverage["excluded_short_duration"] == 1
    assert result.coverage["excluded_one_sided"] == 1
    assert result.resolved_markets == 1
    assert result.coverage["coverage_ratio"] == Decimal(1) / Decimal(3)


def test_post_close_forecast_is_rejected_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        with pytest.raises(ValueError, match="close_time"):
            _forecast(
                writer,
                market_id="late",
                event_id="e1",
                recorded_ts=_CLOSE + timedelta(microseconds=1),
            )
        assert writer.entry_count == 0
        _forecast(
            writer,
            market_id="ok",
            event_id="e1",
            recorded_ts=_CLOSE,
        )
        assert writer.entry_count == 1


def test_naive_timestamps_are_rejected_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    naive = datetime(2026, 1, 5, 0, 0)
    with ForwardLogWriter(path) as writer:
        with pytest.raises(ValueError, match="timezone-aware|naive|UTC"):
            _forecast(
                writer,
                market_id="naive",
                event_id="e1",
                recorded_ts=naive,
            )
        with pytest.raises(ValueError, match="timezone-aware|naive|UTC"):
            writer.append_forecast(
                market_id="naive-close",
                event_id="e1",
                recorded_ts=_CUTOFF_ELIGIBLE,
                open_time=_OPEN,
                close_time=datetime(2026, 1, 10, 0, 0),
                probability=Decimal("0.6"),
                market_probability=Decimal("0.5"),
            )
        assert writer.entry_count == 0


def test_pre_cutoff_market_is_stored_as_not_scored(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    cutoff = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    with ForwardLogWriter(path) as writer:
        stored = _forecast(
            writer,
            market_id="pre",
            event_id="e-pre",
            recorded_ts=_CUTOFF_ELIGIBLE,
            model_cutoff_date=cutoff,
        )
        _resolve(writer, market_id="pre", outcome=1)
        _forecast(
            writer,
            market_id="post",
            event_id="e-post",
            recorded_ts=datetime(2026, 1, 20, 0, 0, tzinfo=UTC),
            open_time=datetime(2026, 1, 16, 0, 0, tzinfo=UTC),
            close_time=datetime(2026, 1, 25, 0, 0, tzinfo=UTC),
            model_cutoff_date=cutoff,
        )
        _resolve(
            writer,
            market_id="post",
            outcome=0,
            resolved_ts=datetime(2026, 1, 25, 1, 0, tzinfo=UTC),
        )

    assert stored["not_scored"] is True
    result = evaluate_g7(
        path, resamples=10_000, seed=0, model_cutoff_date=cutoff, is_llm=True
    )
    assert result.coverage["excluded_not_scored"] == 1
    assert result.coverage["scored_markets"] == 1
    assert result.scored[0]["market_id"] == "post"


def test_resolution_never_mutates_forecast_rows(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        forecast = _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        before = path.read_bytes()
        resolution = _resolve(writer, market_id="m1", outcome=1)
        after = path.read_bytes()

    assert after.startswith(before)
    records = verify_log(path)
    assert records[0]["kind"] == "forecast"
    assert records[0]["entry_hash"] == forecast["entry_hash"]
    assert "outcome" not in records[0]
    assert records[1]["kind"] == "resolution"
    assert records[1]["entry_hash"] == resolution["entry_hash"]
    replayed = replay_log(path)
    assert replayed == records


def test_tampered_line_and_broken_hash_chain_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        _resolve(writer, market_id="m1", outcome=1)

    original = path.read_text(encoding="utf-8")
    tampered = original.replace('"probability":"0.7"', '"probability":"0.8"', 1)
    path.write_text(tampered, encoding="utf-8")
    with pytest.raises(ValueError, match="hash"):
        verify_log(path)

    path.write_text(original, encoding="utf-8")
    lines = original.splitlines()
    payload = json.loads(lines[1])
    payload["prev_hash"] = "0" * 64
    lines[1] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="chain|hash"):
        verify_log(path)


def test_symlink_log_path_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "real.jsonl"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    with pytest.raises((OSError, ValueError), match="symlink|regular"):
        ForwardLogWriter(link)
    with pytest.raises((OSError, ValueError), match="symlink|regular"):
        verify_log(link)


def test_g7_golden_six_market_three_event_fixture(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    rows = (
        ("m1", "A", Decimal("0.8"), Decimal("0.6"), 1),
        ("m2", "A", Decimal("0.3"), Decimal("0.4"), 0),
        ("m3", "B", Decimal("0.7"), Decimal("0.5"), 1),
        ("m4", "B", Decimal("0.2"), Decimal("0.3"), 0),
        ("m5", "C", Decimal("0.9"), Decimal("0.7"), 1),
        ("m6", "C", Decimal("0.4"), Decimal("0.5"), 0),
    )
    with ForwardLogWriter(path) as writer:
        for market_id, event_id, probability, mid, outcome in rows:
            _forecast(
                writer,
                market_id=market_id,
                event_id=event_id,
                recorded_ts=_CUTOFF_ELIGIBLE,
                probability=probability,
                market_probability=mid,
            )
            _resolve(writer, market_id=market_id, outcome=outcome)

    probabilities = tuple(row[2] for row in rows)
    mids = tuple(row[3] for row in rows)
    outcomes = tuple(row[4] for row in rows)
    events = tuple(row[1] for row in rows)
    result = evaluate_g7(path, resamples=10_000, seed=7, is_llm=False)
    assert result.brier == brier(probabilities, outcomes)
    assert result.brier_market == brier_market(mids, outcomes)
    assert result.delta_brier == delta_brier(probabilities, mids, outcomes)
    assert result.delta_brier_ci95_high == delta_brier_ci95_high(
        probabilities, mids, outcomes, events, resamples=10_000, seed=7
    )
    assert result.log_loss == log_loss(probabilities, outcomes)
    assert result.resolved_markets == 6
    assert result.g7_passed is False
    again = evaluate_g7(path, resamples=10_000, seed=7, is_llm=False)
    assert again.delta_brier_ci95_high == result.delta_brier_ci95_high


def test_g7_passes_only_with_n_min_and_negative_ci(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        for index in range(200):
            market_id = f"m{index}"
            event_id = f"e{index}"
            outcome = index % 2
            probability = Decimal("0.9") if outcome == 1 else Decimal("0.1")
            _forecast(
                writer,
                market_id=market_id,
                event_id=event_id,
                recorded_ts=_CUTOFF_ELIGIBLE,
                probability=probability,
                market_probability=Decimal("0.5"),
            )
            _resolve(writer, market_id=market_id, outcome=outcome)

    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    assert result.resolved_markets == 200
    assert result.delta_brier_ci95_high < 0
    assert result.g7_passed is True

    weak = tmp_path / "weak.jsonl"
    with ForwardLogWriter(weak) as writer:
        for index in range(200):
            market_id = f"w{index}"
            outcome = index % 2
            _forecast(
                writer,
                market_id=market_id,
                event_id=f"we{index}",
                recorded_ts=_CUTOFF_ELIGIBLE,
                probability=Decimal("0.5"),
                market_probability=Decimal("0.9") if outcome == 1 else Decimal("0.1"),
            )
            _resolve(writer, market_id=market_id, outcome=outcome)
    failed = evaluate_g7(weak, resamples=10_000, seed=0, is_llm=False)
    assert failed.resolved_markets == 200
    assert failed.delta_brier_ci95_high >= 0
    assert failed.g7_passed is False


def _append_hashed(path: Path, record: dict[str, object]) -> None:
    stored = dict(record)
    stored["entry_hash"] = entry_hash(stored)
    with path.open("ab") as handle:
        handle.write(canonical_json_bytes(stored) + b"\n")


def test_open_time_at_or_before_cutoff_is_not_scored(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    cutoff = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
    with ForwardLogWriter(path) as writer:
        stored = _forecast(
            writer,
            market_id="straddle",
            event_id="e-straddle",
            recorded_ts=datetime(2026, 1, 6, 0, 0, tzinfo=UTC),
            open_time=cutoff,
            close_time=datetime(2026, 1, 20, 0, 0, tzinfo=UTC),
            model_cutoff_date=cutoff,
        )
        writer.append_resolution(
            market_id="straddle",
            resolved_ts=datetime(2026, 1, 20, 1, 0, tzinfo=UTC),
            outcome=1,
        )
        _forecast(
            writer,
            market_id="after",
            event_id="e-after",
            recorded_ts=datetime(2026, 1, 10, 0, 0, tzinfo=UTC),
            open_time=datetime(2026, 1, 6, 0, 0, tzinfo=UTC),
            close_time=datetime(2026, 1, 20, 0, 0, tzinfo=UTC),
            model_cutoff_date=cutoff,
        )
        writer.append_resolution(
            market_id="after",
            resolved_ts=datetime(2026, 1, 20, 1, 0, tzinfo=UTC),
            outcome=0,
        )

    assert stored["not_scored"] is True
    result = evaluate_g7(
        path, resamples=10_000, seed=0, model_cutoff_date=cutoff, is_llm=True
    )
    assert result.coverage["excluded_not_scored"] == 1
    assert result.scored[0]["market_id"] == "after"


def test_forecast_after_resolution_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        first = _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        resolution = _resolve(writer, market_id="m1", outcome=1)
        with pytest.raises(ValueError, match="resolved"):
            _forecast(
                writer,
                market_id="m1",
                event_id="e1",
                recorded_ts=_CUTOFF_ELIGIBLE + timedelta(hours=1),
            )
        assert writer.entry_count == 2

    _append_hashed(
        path,
        {
            "kind": "forecast",
            "entry_seq": 2,
            "market_id": "m1",
            "event_id": "e1",
            "recorded_ts_us": first["recorded_ts_us"],
            "open_time_us": first["open_time_us"],
            "close_time_us": first["close_time_us"],
            "probability": "0.7",
            "market_probability": "0.5",
            "one_sided": False,
            "not_scored": False,
            "prev_hash": resolution["entry_hash"],
        },
    )
    with pytest.raises(ValueError, match="forecast|resolution|resolved"):
        verify_log(path)
    with pytest.raises(ValueError, match="forecast|resolution|resolved"):
        evaluate_g7(path, is_llm=False)


def test_resolution_before_close_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        forecast = _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        with pytest.raises(ValueError, match="close_time"):
            writer.append_resolution(
                market_id="m1",
                resolved_ts=_CLOSE - timedelta(microseconds=1),
                outcome=1,
            )
        assert writer.entry_count == 1

    _append_hashed(
        path,
        {
            "kind": "resolution",
            "entry_seq": 1,
            "market_id": "m1",
            "resolved_ts_us": forecast["close_time_us"] - 1,
            "outcome": 1,
            "prev_hash": forecast["entry_hash"],
        },
    )
    with pytest.raises(ValueError, match="close_time|resolved"):
        verify_log(path)


def test_duplicate_or_conflicting_resolution_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        first = _resolve(writer, market_id="m1", outcome=1)
        with pytest.raises(ValueError, match="resolution"):
            _resolve(writer, market_id="m1", outcome=1)
        with pytest.raises(ValueError, match="resolution"):
            _resolve(writer, market_id="m1", outcome=0)
        assert writer.entry_count == 2

    _append_hashed(
        path,
        {
            "kind": "resolution",
            "entry_seq": 2,
            "market_id": "m1",
            "resolved_ts_us": first["resolved_ts_us"],
            "outcome": 0,
            "prev_hash": first["entry_hash"],
        },
    )
    with pytest.raises(ValueError, match="resolution"):
        verify_log(path)


def test_divergent_market_metadata_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        first = _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        with pytest.raises(ValueError, match="close_time|event_id|open_time|metadata"):
            _forecast(
                writer,
                market_id="m1",
                event_id="e1",
                recorded_ts=_CUTOFF_ELIGIBLE,
                close_time=_CLOSE + timedelta(days=2),
            )
        with pytest.raises(ValueError, match="close_time|event_id|open_time|metadata"):
            _forecast(
                writer,
                market_id="m1",
                event_id="e-other",
                recorded_ts=_CUTOFF_ELIGIBLE,
            )
        assert writer.entry_count == 1

    _append_hashed(
        path,
        {
            "kind": "forecast",
            "entry_seq": 1,
            "market_id": "m1",
            "event_id": "e1",
            "recorded_ts_us": first["recorded_ts_us"],
            "open_time_us": first["open_time_us"],
            "close_time_us": first["close_time_us"] + 1,
            "probability": "0.7",
            "market_probability": "0.5",
            "one_sided": False,
            "not_scored": False,
            "prev_hash": first["entry_hash"],
        },
    )
    with pytest.raises(ValueError, match="close_time|metadata"):
        verify_log(path)


def test_one_sided_uses_the_selected_q8_forecast(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE - timedelta(hours=2),
            one_sided=True,
        )
        selected = _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
            one_sided=False,
            probability=Decimal("0.8"),
        )
        _resolve(writer, market_id="m1", outcome=1)

    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    assert result.coverage["excluded_one_sided"] == 0
    assert result.scored[0]["entry_hash"] == selected["entry_hash"]


def test_g7_requires_event_floor_and_resample_floor(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        for index in range(200):
            outcome = index % 2
            _forecast(
                writer,
                market_id=f"m{index}",
                event_id=f"e{index % 29}",
                recorded_ts=_CUTOFF_ELIGIBLE,
                probability=Decimal("0.9") if outcome == 1 else Decimal("0.1"),
                market_probability=Decimal("0.5"),
            )
            _resolve(writer, market_id=f"m{index}", outcome=outcome)

    with pytest.raises(ValueError, match="resamples"):
        evaluate_g7(path, resamples=9_999, seed=0, is_llm=False)
    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    assert result.resolved_markets == 200
    assert result.delta_brier_ci95_high < 0
    assert result.g7_passed is False


def test_evaluate_g7_requires_cutoff_unless_not_llm(tmp_path: Path) -> None:
    path = tmp_path / "forward.jsonl"
    with ForwardLogWriter(path) as writer:
        _forecast(
            writer,
            market_id="m1",
            event_id="e1",
            recorded_ts=_CUTOFF_ELIGIBLE,
        )
        _resolve(writer, market_id="m1", outcome=1)

    with pytest.raises(ValueError, match="model_cutoff_date"):
        evaluate_g7(path, resamples=10_000, seed=0)
    result = evaluate_g7(path, resamples=10_000, seed=0, is_llm=False)
    assert result.resolved_markets == 1
