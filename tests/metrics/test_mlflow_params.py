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
        "thresholds_version": "v1",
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
        "thresholds_version": "v1",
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


@pytest.mark.parametrize(
    "value",
    (
        "sk-live-secret",
        "ghp_abcdefghijklmnopqrstuvwxyz",
        "github_pat_abcdefghijklmnopqrstuvwxyz",
        "xoxb-123-secret",
        "AKIAIOSFODNN7EXAMPLE",
    ),
)
def test_secret_prefixes_are_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="secret"):
        _params(git_commit=value)


def test_missing_thresholds_version_is_rejected() -> None:
    fields = {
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
    with pytest.raises(TypeError):
        MlflowParams(**fields)  # type: ignore[arg-type]


def test_thresholds_version_other_than_v1_is_rejected() -> None:
    with pytest.raises(ValueError, match="v1"):
        _params(thresholds_version="v2")


def test_value_equal_to_a_secret_env_var_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_TEST_TOKEN", "plain-looking-value")
    with pytest.raises(ValueError, match="secret"):
        _params(prompt_hash="plain-looking-value")
    _params(prompt_hash="some-other-value")
