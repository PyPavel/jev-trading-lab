"""Unit and adversarial tests for the knowledge-cutoff guard (P3-4: R7 / G5 / C1)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.eval.cutoff import (
    DEFAULT_BASELINE_MIN_TRADES,
    DEFAULT_BASELINE_MIN_YEARS,
    DEFAULT_BASELINE_REQUIRED_YEAR,
    DEFAULT_LLM_MIN_POST_CUTOFF_MONTHS,
    DEFAULT_LLM_MIN_POST_CUTOFF_TRADES,
    REASON_INSUFFICIENT_POST_CUTOFF_MONTHS,
    REASON_INSUFFICIENT_POST_CUTOFF_TRADES,
    REASON_INSUFFICIENT_SPAN_YEARS,
    REASON_INSUFFICIENT_TRADES,
    REASON_KNOWLEDGE_LEAK,
    REASON_MISSING_REQUIRED_YEAR,
    REASON_OK,
    REASON_PRE_CUTOFF_STRESS_FAILED,
    CutoffGuardConfig,
    classify_cutoff_timestamps,
    classify_cutoff_window,
    evaluate_cutoff_guard,
    format_cutoff_date_utc,
    split_items_by_cutoff,
    split_trades_by_cutoff,
    validate_model_cutoff_date,
)
from jev_trading_lab.ledger import ClosedTrade

_CUTOFF = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)


def _trade(
    trade_id: str,
    entry_dt: datetime,
    exit_dt: datetime,
    *,
    realized_pnl_micros: int = 100_000,
    fees_micros: int = 1_000,
) -> ClosedTrade:
    return ClosedTrade(
        trade_id=trade_id,
        instrument_id="SPY",
        entry_ts=datetime_to_utc_us(entry_dt),
        exit_ts=datetime_to_utc_us(exit_dt),
        qty_units=1_000_000,
        entry_cost_micros=100_000_000,
        entry_gross_cost_micros=100_000_000,
        exit_proceeds_micros=100_000_000 + realized_pnl_micros + fees_micros,
        fees_micros=fees_micros,
        realized_pnl_micros=realized_pnl_micros,
        gross_realized_pnl_micros=realized_pnl_micros + fees_micros,
        bars_held=2,
        exit_reason="signal",
    )


def _make_trades(
    count: int,
    start_dt: datetime,
    *,
    prefix: str = "t",
    step_hours: int = 24,
    hold_hours: int = 4,
    realized_pnl_micros: int = 50_000,
) -> tuple[ClosedTrade, ...]:
    items: list[ClosedTrade] = []
    for idx in range(count):
        entry = start_dt + timedelta(hours=idx * step_hours)
        exit_ = entry + timedelta(hours=hold_hours)
        items.append(
            _trade(
                f"{prefix}-{idx}",
                entry,
                exit_,
                realized_pnl_micros=realized_pnl_micros,
            )
        )
    return tuple(items)


# ---------------------------------------------------------------------------
# 1. model_cutoff_date validation
# ---------------------------------------------------------------------------


def test_validate_model_cutoff_date_accepts_utc_variants() -> None:
    assert validate_model_cutoff_date(_CUTOFF, required=True) == _CUTOFF
    assert validate_model_cutoff_date(date(2025, 1, 1), required=True) == _CUTOFF
    assert validate_model_cutoff_date("2025-01-01", required=True) == _CUTOFF
    assert validate_model_cutoff_date("2025-01-01T00:00:00Z", required=True) == _CUTOFF
    assert (
        validate_model_cutoff_date("2025-01-01T00:00:00+00:00", required=True)
        == _CUTOFF
    )
    precise = datetime(2025, 3, 15, 14, 30, 5, 123456, tzinfo=UTC)
    assert (
        validate_model_cutoff_date("2025-03-15T14:30:05.123456Z", required=True)
        == precise
    )
    assert format_cutoff_date_utc(_CUTOFF) == "2025-01-01"
    assert format_cutoff_date_utc(precise) == "2025-03-15T14:30:05.123456Z"
    assert validate_model_cutoff_date(None, required=False) is None


def test_validate_model_cutoff_date_rejects_naive_non_utc_and_missing() -> None:
    with pytest.raises(ValueError, match="required"):
        validate_model_cutoff_date(None, required=True)

    with pytest.raises(ValueError, match="UTC-aware"):
        validate_model_cutoff_date(datetime(2025, 1, 1, 0, 0), required=True)

    non_utc = datetime(2025, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    with pytest.raises(ValueError, match="UTC offset zero"):
        validate_model_cutoff_date(non_utc, required=True)

    for bad_str in (
        "",
        "   ",
        " 2025-01-01",
        "2025-01-01 ",
        "2025-01-01T00:00:00",
        "2025-01-01 00:00:00",
        "2025-01-01T00:00:00+02:00",
        "2025-01-01T00:00:00-05:00",
        "2025-02-30",
        "not-a-date",
        "2025-01-01\x00",
    ):
        with pytest.raises(ValueError):
            validate_model_cutoff_date(bad_str, required=True)

    for bad_type in (True, False, 1_700_000_000_000_000, 1.5, ["2025-01-01"]):
        with pytest.raises(TypeError):
            validate_model_cutoff_date(bad_type, required=True)


# ---------------------------------------------------------------------------
# 2. Classification & exact boundary semantics
# ---------------------------------------------------------------------------


def test_classify_cutoff_window_and_exact_boundaries() -> None:
    cutoff_us = datetime_to_utc_us(_CUTOFF)

    # Strictly pre-cutoff and exact boundary ts == cutoff -> pre_cutoff
    assert (
        classify_cutoff_window(
            datetime(2024, 1, 1, tzinfo=UTC),
            _CUTOFF,
            _CUTOFF,
        )
        == "pre_cutoff"
    )
    assert classify_cutoff_window(cutoff_us, cutoff_us, _CUTOFF) == "pre_cutoff"

    # 1 microsecond strictly after cutoff -> post_cutoff
    assert (
        classify_cutoff_window(cutoff_us + 1, cutoff_us + 10_000, _CUTOFF)
        == "post_cutoff"
    )

    # Crossing cutoff (starting at cutoff and ending 1us after) -> mixed
    assert classify_cutoff_window(cutoff_us, cutoff_us + 1, _CUTOFF) == "mixed"
    assert (
        classify_cutoff_window(
            datetime(2024, 6, 1, tzinfo=UTC),
            datetime(2026, 2, 1, tzinfo=UTC),
            _CUTOFF,
        )
        == "mixed"
    )

    with pytest.raises(ValueError, match="window_end"):
        classify_cutoff_window(cutoff_us + 1, cutoff_us, _CUTOFF)


def test_classify_cutoff_timestamps() -> None:
    cutoff_us = datetime_to_utc_us(_CUTOFF)
    assert (
        classify_cutoff_timestamps([cutoff_us - 1, cutoff_us], _CUTOFF) == "pre_cutoff"
    )
    assert (
        classify_cutoff_timestamps([cutoff_us + 1, cutoff_us + 100], _CUTOFF)
        == "post_cutoff"
    )
    assert classify_cutoff_timestamps([cutoff_us, cutoff_us + 1], _CUTOFF) == "mixed"

    with pytest.raises(ValueError, match="non-empty"):
        classify_cutoff_timestamps([], _CUTOFF)


def test_split_trades_and_items_exact_boundary_and_straddling() -> None:
    cutoff_us = datetime_to_utc_us(_CUTOFF)

    pre_trade = _trade(
        "pre",
        datetime(2024, 12, 30, tzinfo=UTC),
        datetime(2024, 12, 31, tzinfo=UTC),
        realized_pnl_micros=200_000,
    )
    exact_boundary_trade = _trade(
        "at-cutoff",
        _CUTOFF,
        _CUTOFF + timedelta(hours=1),
        realized_pnl_micros=150_000,
    )
    straddling_trade = _trade(
        "straddle",
        _CUTOFF - timedelta(hours=1),
        _CUTOFF + timedelta(hours=2),
        realized_pnl_micros=-50_000,
    )
    strictly_post_trade = _trade(
        "post",
        _CUTOFF + timedelta(microseconds=1),
        _CUTOFF + timedelta(hours=5),
        realized_pnl_micros=300_000,
    )

    split = split_trades_by_cutoff(
        [pre_trade, exact_boundary_trade, straddling_trade, strictly_post_trade],
        _CUTOFF,
    )
    assert split.regime == "mixed"
    assert [t.trade_id for t in split.pre_cutoff_trades] == [
        "pre",
        "at-cutoff",
        "straddle",
    ]
    assert [t.trade_id for t in split.post_cutoff_trades] == ["post"]
    # Both exact_boundary_trade (entry==cutoff, exit>cutoff) and straddling_trade
    # (entry<cutoff, exit>cutoff) straddle the boundary and stay in pre_cutoff.
    assert split.straddling_trade_count == 2
    assert split.pre_cutoff_metrics.trade_count == 3
    assert split.pre_cutoff_metrics.realized_pnl_micros == 300_000
    assert split.pre_cutoff_metrics.winning_trades == 2
    assert split.pre_cutoff_metrics.losing_trades == 1
    assert split.post_cutoff_metrics.trade_count == 1
    assert split.post_cutoff_metrics.realized_pnl_micros == 300_000
    assert split.post_cutoff_metrics.hit_rate == Decimal(1)

    # Generic item splitter
    items = [("a", cutoff_us - 1), ("b", cutoff_us), ("c", cutoff_us + 1)]
    pre_items, post_items = split_items_by_cutoff(
        items, _CUTOFF, timestamp_fn=lambda item: item[1]
    )
    assert [x[0] for x in pre_items] == ["a", "b"]
    assert [x[0] for x in post_items] == ["c"]

    # Frozen and deterministic canonical hash
    assert (
        split.canonical_hash()
        == split_trades_by_cutoff(
            [pre_trade, exact_boundary_trade, straddling_trade, strictly_post_trade],
            _CUTOFF,
        ).canonical_hash()
    )
    with pytest.raises(FrozenInstanceError):
        split.regime = "post_cutoff"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# 3. Rule C1 — LLM candidates
# ---------------------------------------------------------------------------


def test_llm_missing_cutoff_rejected_fail_closed() -> None:
    trades = _make_trades(100, datetime(2025, 1, 2, tzinfo=UTC))
    with pytest.raises(ValueError, match="model_cutoff_date"):
        evaluate_cutoff_guard(
            is_llm=True,
            window_start=datetime(2025, 1, 2, tzinfo=UTC),
            window_end=datetime(2026, 1, 2, tzinfo=UTC),
            trades=trades,
            model_cutoff_date=None,
        )


def test_llm_strictly_post_cutoff_passes_at_exact_v1_thresholds() -> None:
    start = datetime(2025, 1, 2, 0, 0, tzinfo=UTC)
    end = datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
    trades = _make_trades(
        DEFAULT_LLM_MIN_POST_CUTOFF_TRADES,
        start,
        step_hours=48,
        realized_pnl_micros=25_000,
    )
    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=start,
        window_end=end,
        trades=trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is True
    assert result.verdict == "GO"
    assert result.regime == "post_cutoff"
    assert result.reason == REASON_OK
    assert result.reason_codes == ()
    assert result.post_cutoff_trades == 100
    assert result.post_cutoff_months == DEFAULT_LLM_MIN_POST_CUTOFF_MONTHS
    assert result.pre_cutoff_trades == 0
    assert (
        result.canonical_hash()
        == evaluate_cutoff_guard(
            is_llm=True,
            window_start=start,
            window_end=end,
            trades=trades,
            model_cutoff_date=_CUTOFF,
        ).canonical_hash()
    )


def test_llm_fails_with_99_post_cutoff_trades() -> None:
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = datetime(2026, 2, 2, tzinfo=UTC)
    trades = _make_trades(99, start, step_hours=48, realized_pnl_micros=25_000)

    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=start,
        window_end=end,
        trades=trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is False
    assert result.verdict == "NO_GO"
    assert result.post_cutoff_trades == 99
    assert result.post_cutoff_months == 13
    assert result.reason_codes == (REASON_INSUFFICIENT_POST_CUTOFF_TRADES,)


def test_llm_fails_with_less_than_12_post_cutoff_months() -> None:
    start = datetime(2025, 1, 2, 0, 0, tzinfo=UTC)
    end = datetime(2026, 1, 1, 23, 59, 59, tzinfo=UTC)  # 1 second short of 12 months
    trades = _make_trades(120, start, step_hours=48, realized_pnl_micros=25_000)

    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=start,
        window_end=end,
        trades=trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is False
    assert result.verdict == "NO_GO"
    assert result.post_cutoff_trades == 120
    assert result.post_cutoff_months == 11
    assert result.reason_codes == (REASON_INSUFFICIENT_POST_CUTOFF_MONTHS,)


def test_llm_pre_cutoff_only_edge_flagged_knowledge_leak_and_never_approves() -> None:
    start = datetime(2022, 1, 1, tzinfo=UTC)
    end = _CUTOFF
    pre_trades = _make_trades(200, start, step_hours=72, realized_pnl_micros=500_000)

    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=start,
        window_end=end,
        trades=pre_trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is False
    assert result.verdict == "NO_GO"
    assert result.regime == "pre_cutoff"
    assert result.pre_cutoff_trades == 200
    assert result.post_cutoff_trades == 0
    assert result.post_cutoff_months == 0
    assert REASON_KNOWLEDGE_LEAK in result.reason_codes
    assert REASON_INSUFFICIENT_POST_CUTOFF_TRADES in result.reason_codes
    assert REASON_INSUFFICIENT_POST_CUTOFF_MONTHS in result.reason_codes


def test_llm_mixed_window_pre_cutoff_only_edge_is_knowledge_leak() -> None:
    # Even with >= 100 post-cutoff trades and >= 12 post-cutoff months,
    # positive edge ONLY before cutoff and <= 0 post-cutoff -> NO_GO (knowledge_leak).
    pre_trades = _make_trades(
        80,
        datetime(2023, 6, 1, tzinfo=UTC),
        prefix="pre",
        step_hours=48,
        realized_pnl_micros=200_000,
    )
    post_trades = _make_trades(
        110,
        datetime(2025, 1, 2, tzinfo=UTC),
        prefix="post",
        step_hours=48,
        realized_pnl_micros=-10_000,
    )
    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2023, 6, 1, tzinfo=UTC),
        window_end=datetime(2026, 2, 1, tzinfo=UTC),
        trades=pre_trades + post_trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is False
    assert result.verdict == "NO_GO"
    assert result.regime == "mixed"
    assert result.post_cutoff_trades == 110
    assert result.post_cutoff_months == 13
    assert result.reason_codes == (REASON_KNOWLEDGE_LEAK,)


def test_llm_mixed_window_cannot_pool_pre_cutoff_trades_or_months() -> None:
    # 60 pre + 50 post = 110 total trades (>= 100), 30 months total,
    # but only 50 post-cutoff trades and 11 post-cutoff months -> NO_GO.
    pre_trades = _make_trades(
        60,
        datetime(2023, 6, 1, tzinfo=UTC),
        prefix="pre",
        step_hours=48,
        realized_pnl_micros=50_000,
    )
    post_trades = _make_trades(
        50,
        datetime(2025, 1, 2, tzinfo=UTC),
        prefix="post",
        step_hours=48,
        realized_pnl_micros=50_000,
    )
    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2023, 6, 1, tzinfo=UTC),
        window_end=datetime(2025, 12, 15, tzinfo=UTC),
        trades=pre_trades + post_trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is False
    assert result.verdict == "NO_GO"
    assert result.regime == "mixed"
    assert result.total_trades == 110
    assert result.post_cutoff_trades == 50
    assert result.post_cutoff_months == 11
    assert REASON_INSUFFICIENT_POST_CUTOFF_TRADES in result.reason_codes
    assert REASON_INSUFFICIENT_POST_CUTOFF_MONTHS in result.reason_codes


def test_llm_pre_cutoff_kill_only_stress_failure_kills_passing_post_cutoff() -> None:
    pre_trades = _make_trades(
        50,
        datetime(2024, 1, 1, tzinfo=UTC),
        prefix="pre",
        step_hours=48,
        realized_pnl_micros=-500_000,
    )
    post_trades = _make_trades(
        120,
        datetime(2025, 1, 2, tzinfo=UTC),
        prefix="post",
        step_hours=48,
        realized_pnl_micros=100_000,
    )
    result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2024, 1, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        trades=pre_trades + post_trades,
        model_cutoff_date=_CUTOFF,
        pre_cutoff_stress_passed=False,
    )
    assert result.passed is False
    assert result.verdict == "NO_GO"
    assert result.regime == "mixed"
    assert result.post_cutoff_trades == 120
    assert result.post_cutoff_months == 14
    assert result.reason_codes == (REASON_PRE_CUTOFF_STRESS_FAILED,)

    # Same data with passing pre-cutoff stress passes cleanly.
    ok_result = evaluate_cutoff_guard(
        is_llm=True,
        window_start=datetime(2024, 1, 1, tzinfo=UTC),
        window_end=datetime(2026, 3, 1, tzinfo=UTC),
        trades=pre_trades + post_trades,
        model_cutoff_date=_CUTOFF,
        pre_cutoff_stress_passed=True,
    )
    assert ok_result.passed is True
    assert ok_result.verdict == "GO"


def test_llm_adversarial_window_spoofing_rejected_fail_closed() -> None:
    # Caller claims window_start > cutoff, but sneaks pre-cutoff trades with
    # entry_ts < window_start -> fail-closed ValueError.
    pre_trades = _make_trades(
        10,
        datetime(2024, 11, 1, tzinfo=UTC),
        prefix="spoof",
        step_hours=48,
        realized_pnl_micros=100_000,
    )
    post_trades = _make_trades(
        95,
        datetime(2025, 1, 2, tzinfo=UTC),
        prefix="post",
        step_hours=48,
        realized_pnl_micros=100_000,
    )
    with pytest.raises(ValueError, match="before window_start"):
        evaluate_cutoff_guard(
            is_llm=True,
            window_start=datetime(2025, 1, 2, tzinfo=UTC),
            window_end=datetime(2026, 2, 2, tzinfo=UTC),
            trades=pre_trades + post_trades,
            model_cutoff_date=_CUTOFF,
        )


def test_cutoff_rejects_duplicate_trade_ids_fail_closed() -> None:
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = datetime(2026, 2, 2, tzinfo=UTC)
    t0 = _trade("dup-1", start, start + timedelta(hours=4))
    t1 = _trade(
        "dup-1",
        start + timedelta(days=1),
        start + timedelta(days=1, hours=4),
    )

    with pytest.raises(ValueError, match="duplicate trade_id"):
        split_trades_by_cutoff([t0, t1], _CUTOFF)

    # 50 distinct trades repeated twice (100 total) must NOT pass >= 100 trades.
    fifty = _make_trades(50, start, prefix="orig", step_hours=48)
    with pytest.raises(ValueError, match="duplicate trade_id"):
        evaluate_cutoff_guard(
            is_llm=True,
            window_start=start,
            window_end=end,
            trades=fifty + fifty,
            model_cutoff_date=_CUTOFF,
        )


def test_cutoff_rejects_trades_outside_window_bounds_fail_closed() -> None:
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = datetime(2026, 1, 2, tzinfo=UTC)

    before_start = _trade(
        "early",
        start - timedelta(microseconds=1),
        start + timedelta(hours=1),
    )
    with pytest.raises(ValueError, match="before window_start"):
        evaluate_cutoff_guard(
            is_llm=True,
            window_start=start,
            window_end=end,
            trades=[before_start],
            model_cutoff_date=_CUTOFF,
        )

    after_end = _trade(
        "late",
        end - timedelta(hours=1),
        end + timedelta(microseconds=1),
    )
    with pytest.raises(ValueError, match="after window_end"):
        evaluate_cutoff_guard(
            is_llm=True,
            window_start=start,
            window_end=end,
            trades=[after_end],
            model_cutoff_date=_CUTOFF,
        )

    # Also enforced for non-LLM baselines
    with pytest.raises(ValueError, match="after window_end"):
        evaluate_cutoff_guard(
            is_llm=False,
            window_start=datetime(2022, 1, 3, tzinfo=UTC),
            window_end=datetime(2024, 1, 3, tzinfo=UTC),
            trades=[
                _trade(
                    "late-base",
                    datetime(2024, 1, 2, tzinfo=UTC),
                    datetime(2024, 1, 4, tzinfo=UTC),
                )
            ],
        )


# ---------------------------------------------------------------------------
# 4. Literal G3 — Non-LLM / Baselines
# ---------------------------------------------------------------------------


def test_non_llm_baseline_passes_literal_g3_including_2022() -> None:
    # NYSE first trading day of 2022 (2022-01-03) -> 2024-01-03 (2 yrs incl. 2022)
    start = datetime(2022, 1, 3, tzinfo=UTC)
    end = datetime(2024, 1, 3, tzinfo=UTC)
    trades = _make_trades(DEFAULT_BASELINE_MIN_TRADES, start, step_hours=96)

    result = evaluate_cutoff_guard(
        is_llm=False,
        window_start=start,
        window_end=end,
        trades=trades,
        model_cutoff_date=None,
    )
    assert result.passed is True
    assert result.verdict == "GO"
    assert result.is_llm is False
    assert result.regime is None
    assert result.reason == REASON_OK
    assert result.total_trades == 100
    assert result.total_span_years == DEFAULT_BASELINE_MIN_YEARS
    assert result.includes_required_year is True


def test_non_llm_baseline_fails_g3_trades_span_and_2022() -> None:
    # 1) 99 trades -> fails trades
    trades_99 = _make_trades(99, datetime(2021, 6, 1, tzinfo=UTC), step_hours=96)
    res_trades = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2021, 6, 1, tzinfo=UTC),
        window_end=datetime(2023, 6, 1, tzinfo=UTC),
        trades=trades_99,
    )
    assert res_trades.passed is False
    assert res_trades.reason_codes == (REASON_INSUFFICIENT_TRADES,)

    # 2) < 2 years span (2022-01-01 to 2023-12-31) -> fails span
    trades_100 = _make_trades(100, datetime(2022, 1, 1, tzinfo=UTC), step_hours=96)
    res_span = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2022, 1, 1, tzinfo=UTC),
        window_end=datetime(2023, 12, 31, tzinfo=UTC),
        trades=trades_100,
    )
    assert res_span.passed is False
    assert res_span.total_span_years == 1
    assert res_span.reason_codes == (REASON_INSUFFICIENT_SPAN_YEARS,)

    # 3) Missing calendar year 2022 (2023-01-01 to 2025-01-01) -> fails required year
    trades_2023 = _make_trades(100, datetime(2023, 1, 1, tzinfo=UTC), step_hours=96)
    res_no_2022 = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2023, 1, 1, tzinfo=UTC),
        window_end=datetime(2025, 1, 1, tzinfo=UTC),
        trades=trades_2023,
    )
    assert res_no_2022.passed is False
    assert res_no_2022.includes_required_year is False
    assert res_no_2022.reason_codes == (REASON_MISSING_REQUIRED_YEAR,)

    # 4) Partial 2022 overlap (starts June 2022) -> fails required year
    trades_mid22 = _make_trades(100, datetime(2022, 6, 1, tzinfo=UTC), step_hours=96)
    res_partial = evaluate_cutoff_guard(
        is_llm=False,
        window_start=datetime(2022, 6, 1, tzinfo=UTC),
        window_end=datetime(2024, 6, 1, tzinfo=UTC),
        trades=trades_mid22,
    )
    assert res_partial.passed is False
    assert res_partial.includes_required_year is False
    assert res_partial.reason_codes == (REASON_MISSING_REQUIRED_YEAR,)


def test_non_llm_with_optional_cutoff_records_regime_but_applies_g3() -> None:
    start = datetime(2022, 1, 3, tzinfo=UTC)
    end = datetime(2024, 1, 3, tzinfo=UTC)
    trades = _make_trades(100, start, step_hours=96)
    # Entire window is before 2025-01-01 cutoff, yet non-LLM baseline follows G3.
    result = evaluate_cutoff_guard(
        is_llm=False,
        window_start=start,
        window_end=end,
        trades=trades,
        model_cutoff_date=_CUTOFF,
    )
    assert result.passed is True
    assert result.verdict == "GO"
    assert result.regime == "pre_cutoff"
    assert result.pre_cutoff_trades == 100
    assert result.post_cutoff_trades == 0


def test_cutoff_guard_config_validation_rejects_bool_and_invalid_bounds() -> None:
    cfg = CutoffGuardConfig()
    assert cfg.llm_min_post_cutoff_trades == DEFAULT_LLM_MIN_POST_CUTOFF_TRADES
    assert cfg.llm_min_post_cutoff_months == DEFAULT_LLM_MIN_POST_CUTOFF_MONTHS
    assert cfg.baseline_min_trades == DEFAULT_BASELINE_MIN_TRADES
    assert cfg.baseline_min_years == DEFAULT_BASELINE_MIN_YEARS
    assert cfg.baseline_required_year == DEFAULT_BASELINE_REQUIRED_YEAR

    for kwargs in (
        {"llm_min_post_cutoff_trades": True},
        {"llm_min_post_cutoff_months": False},
        {"baseline_min_trades": True},
        {"baseline_min_years": True},
        {"baseline_required_year": True},
        {"baseline_required_year": None},
    ):
        with pytest.raises(TypeError):
            CutoffGuardConfig(**kwargs)  # type: ignore[arg-type]

    # Weakening below frozen v1 defaults is rejected fail-closed.
    for kwargs in (
        {"llm_min_post_cutoff_trades": 0},
        {"llm_min_post_cutoff_trades": 99},
        {"llm_min_post_cutoff_months": 0},
        {"llm_min_post_cutoff_months": 11},
        {"baseline_min_trades": 0},
        {"baseline_min_trades": 99},
        {"baseline_min_years": 0},
        {"baseline_min_years": 1},
        {"baseline_required_year": 1800},
        {"baseline_required_year": 2023},
    ):
        with pytest.raises(ValueError):
            CutoffGuardConfig(**kwargs)  # type: ignore[arg-type]

    # Tightening above frozen v1 defaults is allowed.
    tighter = CutoffGuardConfig(
        llm_min_post_cutoff_trades=150,
        llm_min_post_cutoff_months=18,
        baseline_min_trades=200,
        baseline_min_years=3,
        baseline_required_year=DEFAULT_BASELINE_REQUIRED_YEAR,
    )
    assert tighter.llm_min_post_cutoff_trades == 150
    assert tighter.llm_min_post_cutoff_months == 18
    assert tighter.baseline_min_trades == 200
    assert tighter.baseline_min_years == 3
    assert tighter.baseline_required_year == 2022
