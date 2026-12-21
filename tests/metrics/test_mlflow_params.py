"""MLflow receives only the whitelisted parameter strings."""

from __future__ import annotations

from datetime import date

import pytest

from jev_trading_lab.mlflow_params import (
    MLFLOW_PARAM_KEYS,
    PROVENANCE_KEYS,
    MlflowParams,
    reject_extra_or_secret_params,
    validate_logged_params,
    validate_mlflow_param_mapping,
)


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


def test_dsn_and_secret_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsn_val = "postgresql://trader_app:" + "pw" + "@postgres:5432/trader"
    for bad in (
        dsn_val,
        "postgres://user@" + "127.0.0.1:5432/db",
        "https://user:" + "pw" + "@example.test/path",
        "host=db " + "password=" + "pw",
        "Bearer " + "sample-tok",
        "-----BEGIN " + "PRIVATE KEY-----",
        "api_key=" + "sample",
    ):
        with pytest.raises(ValueError, match="secret"):
            _params(data_snapshot_hash=bad)
    monkeypatch.setenv("TRADER_PG_DSN", "custom-dsn-env-value")
    with pytest.raises(ValueError, match="secret"):
        _params(prompt_hash="custom-dsn-env-value")


def test_leading_and_trailing_whitespace_secrets_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JEV_TEST_TOKEN", "padded-env-val")
    for bad in (
        " sk-" + "live-placeholder",
        "  ghp_" + "a" * 24 + " ",
        " Bearer " + "sample-tok",
        "\tBasic " + "dXNlcjpwdw==",
        "  padded-env-val  ",
    ):
        with pytest.raises(ValueError, match="secret"):
            _params(prompt_hash=bad)


def test_validate_mlflow_param_mapping_whitelist_and_provenance() -> None:
    raw: dict[str, object] = {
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
        "seed": 7,
    }
    parsed = validate_mlflow_param_mapping(raw)
    exported = parsed.to_mlflow_params()
    assert set(exported.keys()) == MLFLOW_PARAM_KEYS
    assert PROVENANCE_KEYS <= MLFLOW_PARAM_KEYS
    assert validate_logged_params(exported) == exported

    with pytest.raises(ValueError, match="whitelist"):
        validate_mlflow_param_mapping({**raw, "unknown_key": "x"})
    with pytest.raises(ValueError, match="secret"):
        validate_mlflow_param_mapping({**raw, "api_key": "x"})
    with pytest.raises(ValueError, match="secret"):
        reject_extra_or_secret_params({"password": "x"})
    for field in PROVENANCE_KEYS:
        incomplete = dict(raw)
        del incomplete[field]
        with pytest.raises(ValueError, match=field):
            validate_mlflow_param_mapping(incomplete)
