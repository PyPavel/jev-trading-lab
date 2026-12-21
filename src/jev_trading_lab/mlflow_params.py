"""Whitelisted parameters that may be sent to MLflow.

Callers pass this object, never a raw config mapping or ``os.environ``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

_SECRET_PREFIXES = ("sk-", "ghp_", "github_pat_", "glpat-", "xox", "AKIA")
_SECRET_ENV_SUFFIXES = ("KEY", "TOKEN", "SECRET", "PASSWORD", "DSN")
_SECRET_KEY_PATTERN = re.compile(
    r"(?:api[_-]?key|password|passwd|pwd|secret|token|dsn|credential|auth|private[_-]?key)",
    re.IGNORECASE,
)
_DSN_SCHEME = re.compile(
    r"(?:postgres(?:ql)?|mysql|mariadb|redis|rediss|mongodb(?:\+srv)?|amqp|amqps)"
    r"(?:\+[a-z0-9_.-]+)?://",
    re.IGNORECASE,
)
_URI_CREDENTIALS = re.compile(
    r"[a-z][a-z0-9+.-]*://[^/\s@]*:[^/\s@]*@",
    re.IGNORECASE,
)
_LIBPQ_SECRET = re.compile(r"(?:^|\s)(?:password|passfile)\s*=", re.IGNORECASE)
_INLINE_SECRET_KV = re.compile(
    r"(?:^|[\s;&,])(?:api[_-]?key|password|passwd|secret|token|access[_-]?key)\s*[:=]",
    re.IGNORECASE,
)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

PROVENANCE_KEYS: frozenset[str] = frozenset(
    {
        "thresholds_version",
        "git_commit",
        "data_snapshot_hash",
    }
)
MLFLOW_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "strategy_id",
        "strategy_version",
        "git_commit",
        "data_snapshot_hash",
        "model_name",
        "model_version",
        "prompt_hash",
        "cost_model_version",
        "thresholds_version",
        "window_start",
        "window_end",
        "seed",
    }
)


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


def reject_extra_or_secret_params(extra: Mapping[str, object]) -> None:
    """Reject any extra parameter mapping before it can reach MLflow."""
    if not isinstance(extra, Mapping):
        raise ValueError("extra_params must be a mapping")
    if not extra:
        return
    keys: list[str] = []
    for key in extra:
        if type(key) is not str or key == "":
            raise ValueError("mlflow parameter names must be non-empty strings")
        keys.append(key)
    for key in sorted(keys):
        if _SECRET_KEY_PATTERN.search(key) is not None:
            raise ValueError(f"secret-looking parameter rejected: {key}")
    for key in sorted(keys):
        value = extra[key]
        if type(value) is str:
            _reject_secret(value)
    raise ValueError(
        "unexpected mlflow parameter not in whitelist: " + ", ".join(sorted(keys))
    )


def validate_mlflow_param_mapping(raw: Mapping[str, object]) -> MlflowParams:
    """Validate an untrusted mapping against the exact ``MlflowParams`` whitelist."""
    if not isinstance(raw, Mapping):
        raise ValueError("mlflow params must be a mapping")
    keys: set[str] = set()
    for key in raw:
        if type(key) is not str or key == "":
            raise ValueError("mlflow parameter names must be non-empty strings")
        keys.add(key)
    extra = sorted(keys - MLFLOW_PARAM_KEYS)
    if extra:
        for key in extra:
            if _SECRET_KEY_PATTERN.search(key) is not None:
                raise ValueError(f"secret-looking parameter rejected: {key}")
        raise ValueError(
            "unexpected mlflow parameter not in whitelist: " + ", ".join(extra)
        )
    missing = sorted(MLFLOW_PARAM_KEYS - keys)
    if missing:
        raise ValueError("missing required mlflow parameter(s): " + ", ".join(missing))
    return MlflowParams(
        strategy_id=_require_str(raw["strategy_id"], "strategy_id"),
        strategy_version=_require_str(raw["strategy_version"], "strategy_version"),
        git_commit=_require_str(raw["git_commit"], "git_commit"),
        data_snapshot_hash=_require_str(
            raw["data_snapshot_hash"], "data_snapshot_hash"
        ),
        model_name=_require_str(raw["model_name"], "model_name"),
        model_version=_require_str(raw["model_version"], "model_version"),
        prompt_hash=_require_str(raw["prompt_hash"], "prompt_hash"),
        cost_model_version=_require_str(
            raw["cost_model_version"], "cost_model_version"
        ),
        thresholds_version=_require_str(
            raw["thresholds_version"], "thresholds_version"
        ),
        window_start=_parse_date(raw["window_start"], "window_start"),
        window_end=_parse_date(raw["window_end"], "window_end"),
        seed=_require_int(raw["seed"], "seed"),
    )


def validate_logged_params(params: Mapping[str, object]) -> dict[str, str]:
    """Fail-closed check right before ``mlflow`` parameter logging."""
    if not isinstance(params, Mapping):
        raise ValueError("mlflow params must be a mapping")
    keys: set[str] = set()
    for key in params:
        if type(key) is not str or key == "":
            raise ValueError("mlflow parameter names must be non-empty strings")
        keys.add(key)
    extra = sorted(keys - MLFLOW_PARAM_KEYS)
    if extra:
        for key in extra:
            if _SECRET_KEY_PATTERN.search(key) is not None:
                raise ValueError(f"secret-looking parameter rejected: {key}")
        raise ValueError(
            "unexpected mlflow parameter not in whitelist: " + ", ".join(extra)
        )
    missing = sorted(MLFLOW_PARAM_KEYS - keys)
    if missing:
        raise ValueError("missing required mlflow parameter(s): " + ", ".join(missing))
    validated: dict[str, str] = {}
    for key in sorted(MLFLOW_PARAM_KEYS):
        value = params[key]
        if type(value) is not str or value.strip() == "":
            raise ValueError(f"{key} must be a non-empty string")
        _reject_secret(value)
        validated[key] = value
    if validated["thresholds_version"] != "v1":
        raise ValueError("thresholds_version must be v1")
    return validated


def _require_str(value: object, name: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_int(value: object, name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    return value


def _parse_date(value: object, name: str) -> date:
    if type(value) is date:
        return value
    if (
        type(value) is str
        and value.isascii()
        and _ISO_DATE.fullmatch(value) is not None
    ):
        return date.fromisoformat(value)
    raise ValueError(f"{name} must be a date")


def _reject_secret(value: str) -> None:
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("parameter contains disallowed control characters")
    stripped = value.strip()
    if stripped.startswith(_SECRET_PREFIXES):
        raise ValueError("parameter looks like a secret")
    lowered = stripped.casefold()
    if (
        lowered.startswith(("bearer ", "basic "))
        or "-----begin " in lowered
        or _DSN_SCHEME.search(stripped) is not None
        or _URI_CREDENTIALS.search(stripped) is not None
        or _LIBPQ_SECRET.search(stripped) is not None
        or _INLINE_SECRET_KV.search(stripped) is not None
    ):
        raise ValueError("parameter looks like a secret")
    for name, env_value in os.environ.items():
        if (
            env_value
            and name.endswith(_SECRET_ENV_SUFFIXES)
            and (value == env_value or stripped == env_value)
        ):
            raise ValueError("parameter matches a secret environment variable")
