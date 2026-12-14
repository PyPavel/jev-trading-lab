"""MLflow receives only the whitelisted parameter strings."""

from __future__ import annotations

from datetime import date

import pytest

from jev_trading_lab.mlflow_params import MlflowParams


def _params(**overrides: object) -> MlflowParams:
    fields: dict[str, object] = {
        "strategy_id": "swing",
        "strategy_version": "1",
        "git_commit": "abc",
        "data_snapshot_hash": "snap",
        "model_name": "jev",
        "model_version": "1",
        "prompt_hash": "prompt",
        "cost_model_version": "cost-1",
        "window_start": date(2026, 1, 1),
        "window_end": date(2026, 6, 1),
        "seed": 7,
    }
    fields.update(overrides)
    return MlflowParams(**fields)  # type: ignore[arg-type]


def test_to_mlflow_params_is_strings_only() -> None:
    exported = _params().to_mlflow_params()
    assert exported == {
        "strategy_id": "swing",
        "strategy_version": "1",
        "git_commit": "abc",
        "data_snapshot_hash": "snap",
        "model_name": "jev",
        "model_version": "1",
        "prompt_hash": "prompt",
        "cost_model_version": "cost-1",
        "window_start": "2026-01-01",
        "window_end": "2026-06-01",
        "seed": "7",
    }
    assert all(type(value) is str for value in exported.values())


@pytest.mark.parametrize(
    "overrides",
    (
        {"strategy_id": ""},
        {"strategy_id": "   "},
        {"window_end": date(2025, 1, 1)},
        {"seed": True},
        {"seed": 1.5},
        {"window_start": "2026-01-01"},
    ),
)
def test_invalid_params_are_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        _params(**overrides)
