"""Hash chain and DSR trial count. No database."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from jev_trading_lab.trial_registry import (
    _date_text,
    dsr_trial_count,
    event_row_hash,
    trial_row_hash,
    verify_event_chain,
    verify_trial_chain,
)

RECORDED = datetime(2026, 12, 14, 0, 30, tzinfo=UTC)


def _trial(trial_id: int, previous: str, **overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "trial_id": trial_id,
        "recorded_at": RECORDED,
        "experiment_id": "exp-1",
        "trial_key": "key-a",
        "kind": "backtest",
        "role": "candidate",
        "strategy_id": "swing",
        "strategy_version": "1",
        "git_commit": "abc",
        "data_snapshot_hash": "snap",
        "model_name_version": "jev-1",
        "prompt_hash": "prompt",
        "cost_model_version": "cost-1",
        "thresholds_version": "thr-1",
        "seed": 7,
        "window_start": "2026-01-01",
        "window_end": "2026-06-01",
        "params_hash": "params",
        "prev_row_hash": previous,
    }
    fields.update(overrides)
    fields["row_hash"] = trial_row_hash(fields)
    return fields


def test_chain_accepts_linked_rows_and_rejects_a_tampered_field() -> None:
    first = _trial(1, "")
    second = _trial(2, str(first["row_hash"]), trial_key="key-b")
    verify_trial_chain((first, second))

    tampered = dict(second)
    tampered["seed"] = 8
    with pytest.raises(ValueError, match="row hash"):
        verify_trial_chain((first, tampered))


def test_broken_prev_hash_is_rejected() -> None:
    first = _trial(1, "")
    second = _trial(2, "not-the-previous-hash")
    with pytest.raises(ValueError, match="chain"):
        verify_trial_chain((first, second))


def test_naive_recorded_at_is_rejected() -> None:
    fields = _trial(1, "")
    fields["recorded_at"] = datetime(2026, 12, 14, 0, 30)
    with pytest.raises(ValueError, match="timezone-aware"):
        trial_row_hash(fields)


def test_null_mlflow_run_id_hashes_as_empty_string() -> None:
    fields: dict[str, object] = {
        "event_id": 1,
        "trial_id": 1,
        "recorded_at": RECORDED,
        "event": "finished",
        "mlflow_run_id": None,
        "detail": "",
        "prev_row_hash": "",
    }
    empty = dict(fields)
    empty["mlflow_run_id"] = ""
    assert event_row_hash(fields) == event_row_hash(empty)
    fields["row_hash"] = event_row_hash(fields)
    verify_event_chain((fields,))


def test_event_hash_uses_empty_string_for_a_missing_mlflow_id() -> None:
    fields: dict[str, object] = {
        "event_id": 1,
        "trial_id": 1,
        "recorded_at": RECORDED,
        "event": "mlflow_linked",
        "mlflow_run_id": "",
        "detail": "",
        "prev_row_hash": "",
    }
    fields["row_hash"] = event_row_hash(fields)
    verify_event_chain((fields,))


def test_date_window_hashes_as_ymd_and_recorded_at_as_micros() -> None:
    # Compact sorted JSON. Dates are strftime %Y-%m-%d. recorded_at is the
    # decimal int of UTC epoch microseconds. Independent of DateStyle.
    fields: dict[str, object] = {
        "trial_id": 1,
        "recorded_at": 1_797_209_986_778_127,
        "experiment_id": 'exp "1"',
        "trial_key": "key",
        "kind": "backtest",
        "role": "candidate",
        "strategy_id": "swing",
        "strategy_version": "1",
        "git_commit": "abc",
        "data_snapshot_hash": "snap",
        "model_name_version": "jev-1",
        "prompt_hash": "prompt",
        "cost_model_version": "cost",
        "thresholds_version": "thr",
        "seed": 7,
        "window_start": date(2026, 1, 1),
        "window_end": date(2026, 6, 1),
        "params_hash": "params",
        "prev_row_hash": "",
    }
    assert trial_row_hash(fields) == (
        "cf3037a41b3faa336cb923d3de2aee38b9bcbfec9aaa2e004e38f0ab58e3e53b"
    )


def test_date_text_uses_isoformat_and_rejects_invalid_strings() -> None:
    assert _date_text(date(2026, 1, 1), "window_start") == "2026-01-01"
    assert _date_text("2026-01-01", "window_start") == "2026-01-01"
    with pytest.raises(ValueError):
        _date_text("2026-13-01", "window_start")
    for raw in ("20260101", "2026-W01-1", "٢٠٢٦-01-01"):
        with pytest.raises(ValueError):
            _date_text(raw, "window_start")
    assert trial_row_hash(
        {
            "trial_id": 1,
            "recorded_at": 1_797_209_986_778_127,
            "experiment_id": 'exp "1"',
            "trial_key": "key",
            "kind": "backtest",
            "role": "candidate",
            "strategy_id": "swing",
            "strategy_version": "1",
            "git_commit": "abc",
            "data_snapshot_hash": "snap",
            "model_name_version": "jev-1",
            "prompt_hash": "prompt",
            "cost_model_version": "cost",
            "thresholds_version": "thr",
            "seed": 7,
            "window_start": date(2026, 1, 1),
            "window_end": date(2026, 6, 1),
            "params_hash": "params",
            "prev_row_hash": "",
        }
    ) == ("cf3037a41b3faa336cb923d3de2aee38b9bcbfec9aaa2e004e38f0ab58e3e53b")


def test_dsr_count_is_distinct_candidate_backtest_and_llm_eval_keys() -> None:
    rows = (
        {"role": "candidate", "kind": "backtest", "trial_key": "a"},
        {"role": "candidate", "kind": "fold", "trial_key": "a"},
        {"role": "candidate", "kind": "llm_eval", "trial_key": "b"},
        {"role": "candidate", "kind": "llm_eval", "trial_key": "b"},
        {"role": "baseline", "kind": "backtest", "trial_key": "c"},
        {"role": "candidate", "kind": "pm_forecast", "trial_key": "d"},
    )
    # Folds share key "a" and are not a DSR kind. "b" counts once. c and d do not.
    assert dsr_trial_count(rows) == 2
