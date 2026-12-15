"""Whitelisted parameters that may be sent to MLflow.

Callers pass this object, never a raw config mapping or ``os.environ``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date

_SECRET_PREFIXES = ("sk-", "ghp_", "github_pat_", "xox", "AKIA")
_SECRET_ENV_SUFFIXES = ("KEY", "TOKEN", "SECRET", "PASSWORD")


@dataclass(frozen=True, slots=True)
class MlflowParams:
    """Run identity that MLflow is allowed to store as string parameters."""

    strategy_id: str
    strategy_version: str
    git_commit: str
    data_snapshot_hash: str
    model_name: str
    model_version: str
    prompt_hash: str
    cost_model_version: str
    thresholds_version: str
    window_start: date
    window_end: date
    seed: int

    def __post_init__(self) -> None:
        for name in (
            "strategy_id",
            "strategy_version",
            "git_commit",
            "data_snapshot_hash",
            "model_name",
            "model_version",
            "prompt_hash",
            "cost_model_version",
            "thresholds_version",
        ):
            value = getattr(self, name)
            if type(value) is not str or value.strip() == "":
                raise ValueError(f"{name} must be a non-empty string")
            _reject_secret(value)
        if type(self.window_start) is not date or type(self.window_end) is not date:
            raise ValueError("window bounds must be dates")
        if self.window_end < self.window_start:
            raise ValueError("window_end must not precede window_start")
        if self.thresholds_version != "v1":
            raise ValueError("thresholds_version must be v1")
        if type(self.seed) is not int:
            raise ValueError("seed must be an integer")

    def to_mlflow_params(self) -> dict[str, str]:
        """Return the whitelist as strings, with no extra keys."""
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "git_commit": self.git_commit,
            "data_snapshot_hash": self.data_snapshot_hash,
            "model_name": self.model_name,
            "model_version": self.model_version,
            "prompt_hash": self.prompt_hash,
            "cost_model_version": self.cost_model_version,
            "thresholds_version": self.thresholds_version,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "seed": str(self.seed),
        }


def _reject_secret(value: str) -> None:
    if value.startswith(_SECRET_PREFIXES):
        raise ValueError("parameter looks like a secret")
    for name, env_value in os.environ.items():
        if env_value and name.endswith(_SECRET_ENV_SUFFIXES) and value == env_value:
            raise ValueError("parameter matches a secret environment variable")
