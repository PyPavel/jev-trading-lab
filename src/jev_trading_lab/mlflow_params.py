"""Whitelisted parameters and metrics that may be sent to MLflow.

Callers pass :class:`MlflowParams` or validated mappings — never a raw config
mapping or ``os.environ`` (T14 strict whitelist enforcement).
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from jev_trading_lab.core.time import datetime_to_utc_us, utc_us_to_datetime
from jev_trading_lab.metrics import METRIC_NAMES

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
_ISO_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_ISO_UTC_DATETIME = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})\Z"
)
_NONNEG_INT_STR = re.compile(r"^[0-9]+\Z")
_DECIMAL_STR = re.compile(r"^[0-9]+(?:\.[0-9]+)?\Z")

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
CUTOFF_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "model_cutoff_date",
        "post_cutoff_months",
        "post_cutoff_trades",
    }
)
STABILITY_PARAM_KEYS: frozenset[str] = frozenset(
    {
        "llm_signal_agreement",
        "stability_reruns",
        "stability_decisions",
    }
)
OPTIONAL_EVAL_PARAM_KEYS: frozenset[str] = CUTOFF_PARAM_KEYS | STABILITY_PARAM_KEYS
ALL_MLFLOW_PARAM_KEYS: frozenset[str] = MLFLOW_PARAM_KEYS | OPTIONAL_EVAL_PARAM_KEYS

EVAL_MLFLOW_METRIC_KEYS: frozenset[str] = frozenset(
    {
        "post_cutoff_months",
        "post_cutoff_trades",
        "llm_signal_agreement",
        "stability_reruns",
        "stability_decisions",
    }
)
MLFLOW_METRIC_KEYS: frozenset[str] = METRIC_NAMES | EVAL_MLFLOW_METRIC_KEYS


@dataclass(frozen=True, slots=True)
class MlflowParams:
    """Run identity and optional eval metadata MLflow may store as string params."""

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
    model_cutoff_date: date | datetime | None = None
    post_cutoff_months: int | None = None
    post_cutoff_trades: int | None = None
    llm_signal_agreement: Decimal | float | None = None
    stability_reruns: int | None = None
    stability_decisions: int | None = None
    is_llm: bool = False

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
        if type(self.is_llm) is not bool:
            raise ValueError("is_llm must be a bool")

        if self.model_cutoff_date is not None:
            normalized_cutoff = _validate_cutoff_value(self.model_cutoff_date)
            object.__setattr__(self, "model_cutoff_date", normalized_cutoff)
        elif self.is_llm:
            raise ValueError("model_cutoff_date is required for LLM runs")

        if self.post_cutoff_months is not None:
            _require_nonneg_int(self.post_cutoff_months, "post_cutoff_months")
        if self.post_cutoff_trades is not None:
            _require_nonneg_int(self.post_cutoff_trades, "post_cutoff_trades")
        if self.llm_signal_agreement is not None:
            normalized_agreement = _parse_agreement(
                self.llm_signal_agreement, "llm_signal_agreement"
            )
            object.__setattr__(self, "llm_signal_agreement", normalized_agreement)
        if self.stability_reruns is not None:
            reruns = _require_nonneg_int(self.stability_reruns, "stability_reruns")
            if reruns < 2:
                raise ValueError("stability_reruns must be >= 2")
        if self.stability_decisions is not None:
            _require_nonneg_int(self.stability_decisions, "stability_decisions")

    def to_mlflow_params(self) -> dict[str, str]:
        """Return the whitelisted parameters as strings, with no extra keys."""
        params: dict[str, str] = {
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
        if self.model_cutoff_date is not None:
            params["model_cutoff_date"] = _format_cutoff_param(self.model_cutoff_date)
        if self.post_cutoff_months is not None:
            params["post_cutoff_months"] = str(self.post_cutoff_months)
        if self.post_cutoff_trades is not None:
            params["post_cutoff_trades"] = str(self.post_cutoff_trades)
        if self.llm_signal_agreement is not None:
            assert type(self.llm_signal_agreement) is Decimal
            params["llm_signal_agreement"] = _format_decimal_param(
                self.llm_signal_agreement
            )
        if self.stability_reruns is not None:
            params["stability_reruns"] = str(self.stability_reruns)
        if self.stability_decisions is not None:
            params["stability_decisions"] = str(self.stability_decisions)
        return params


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


def validate_mlflow_param_mapping(
    raw: Mapping[str, object],
    *,
    is_llm: bool = False,
) -> MlflowParams:
    """Validate an untrusted mapping against the exact ``MlflowParams`` whitelist."""
    if type(is_llm) is not bool:
        raise ValueError("is_llm must be a bool")
    if not isinstance(raw, Mapping):
        raise ValueError("mlflow params must be a mapping")
    keys: set[str] = set()
    for key in raw:
        if type(key) is not str or key == "":
            raise ValueError("mlflow parameter names must be non-empty strings")
        keys.add(key)
    extra = sorted(keys - ALL_MLFLOW_PARAM_KEYS)
    if extra:
        for key in extra:
            if _SECRET_KEY_PATTERN.search(key) is not None:
                raise ValueError(f"secret-looking parameter rejected: {key}")
        raise ValueError(
            "unexpected mlflow parameter not in whitelist: " + ", ".join(extra)
        )
    required_keys = (
        MLFLOW_PARAM_KEYS | {"model_cutoff_date"} if is_llm else MLFLOW_PARAM_KEYS
    )
    missing = sorted(required_keys - keys)
    if missing:
        raise ValueError("missing required mlflow parameter(s): " + ", ".join(missing))

    model_cutoff_date = (
        _parse_cutoff_input(raw["model_cutoff_date"], "model_cutoff_date")
        if "model_cutoff_date" in raw
        else None
    )
    post_cutoff_months = (
        _require_nonneg_int(raw["post_cutoff_months"], "post_cutoff_months")
        if "post_cutoff_months" in raw
        else None
    )
    post_cutoff_trades = (
        _require_nonneg_int(raw["post_cutoff_trades"], "post_cutoff_trades")
        if "post_cutoff_trades" in raw
        else None
    )
    llm_signal_agreement = (
        _parse_agreement(raw["llm_signal_agreement"], "llm_signal_agreement")
        if "llm_signal_agreement" in raw
        else None
    )
    stability_reruns = (
        _require_nonneg_int(raw["stability_reruns"], "stability_reruns")
        if "stability_reruns" in raw
        else None
    )
    stability_decisions = (
        _require_nonneg_int(raw["stability_decisions"], "stability_decisions")
        if "stability_decisions" in raw
        else None
    )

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
        model_cutoff_date=model_cutoff_date,
        post_cutoff_months=post_cutoff_months,
        post_cutoff_trades=post_cutoff_trades,
        llm_signal_agreement=llm_signal_agreement,
        stability_reruns=stability_reruns,
        stability_decisions=stability_decisions,
        is_llm=is_llm,
    )


def validate_logged_params(
    params: Mapping[str, object],
    *,
    is_llm: bool = False,
) -> dict[str, str]:
    """Fail-closed check right before ``mlflow`` parameter logging."""
    if type(is_llm) is not bool:
        raise ValueError("is_llm must be a bool")
    if not isinstance(params, Mapping):
        raise ValueError("mlflow params must be a mapping")
    keys: set[str] = set()
    for key in params:
        if type(key) is not str or key == "":
            raise ValueError("mlflow parameter names must be non-empty strings")
        keys.add(key)
    extra = sorted(keys - ALL_MLFLOW_PARAM_KEYS)
    if extra:
        for key in extra:
            if _SECRET_KEY_PATTERN.search(key) is not None:
                raise ValueError(f"secret-looking parameter rejected: {key}")
        raise ValueError(
            "unexpected mlflow parameter not in whitelist: " + ", ".join(extra)
        )
    required_keys = (
        MLFLOW_PARAM_KEYS | {"model_cutoff_date"} if is_llm else MLFLOW_PARAM_KEYS
    )
    missing = sorted(required_keys - keys)
    if missing:
        raise ValueError("missing required mlflow parameter(s): " + ", ".join(missing))

    validated: dict[str, str] = {}
    for key in sorted(keys):
        value = params[key]
        if type(value) is not str or value.strip() == "":
            raise ValueError(f"{key} must be a non-empty string")
        _reject_secret(value)
        validated[key] = value
    if validated["thresholds_version"] != "v1":
        raise ValueError("thresholds_version must be v1")

    if "model_cutoff_date" in validated:
        _parse_cutoff_str(validated["model_cutoff_date"], "model_cutoff_date")
    for int_key in ("post_cutoff_months", "post_cutoff_trades", "stability_decisions"):
        if int_key in validated:
            _parse_nonneg_int_str(validated[int_key], int_key)
    if "stability_reruns" in validated:
        reruns = _parse_nonneg_int_str(
            validated["stability_reruns"], "stability_reruns"
        )
        if reruns < 2:
            raise ValueError("stability_reruns must be >= 2")
    if "llm_signal_agreement" in validated:
        _parse_agreement_str(validated["llm_signal_agreement"], "llm_signal_agreement")
    return validated


def validate_logged_metrics(metrics: Mapping[str, object]) -> dict[str, float]:
    """Fail-closed whitelist check right before ``mlflow`` metric logging."""
    if not isinstance(metrics, Mapping):
        raise ValueError("mlflow metrics must be a mapping")
    keys: set[str] = set()
    for key in metrics:
        if type(key) is not str or key == "":
            raise ValueError("mlflow metric names must be non-empty strings")
        keys.add(key)
    extra = sorted(keys - MLFLOW_METRIC_KEYS)
    if extra:
        for key in extra:
            if _SECRET_KEY_PATTERN.search(key) is not None:
                raise ValueError(f"secret-looking metric rejected: {key}")
        raise ValueError(
            "unexpected mlflow metric not in whitelist: " + ", ".join(extra)
        )

    validated: dict[str, float] = {}
    for key in sorted(keys):
        raw = metrics[key]
        if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
            raise ValueError(f"metric {key} must be a finite number")
        if isinstance(raw, Decimal) and not raw.is_finite():
            raise ValueError(f"metric {key} must be finite")
        number = float(raw)
        if not math.isfinite(number):
            raise ValueError(f"metric {key} must be finite")
        if key == "llm_signal_agreement":
            if not 0.0 <= number <= 1.0:
                raise ValueError("llm_signal_agreement must be between 0 and 1")
        elif key in (
            "post_cutoff_months",
            "post_cutoff_trades",
            "stability_decisions",
        ):
            if number < 0.0 or not number.is_integer():
                raise ValueError(f"{key} must be a non-negative integer")
        elif key == "stability_reruns":
            if number < 2.0 or not number.is_integer():
                raise ValueError("stability_reruns must be an integer >= 2")
        validated[key] = number
    return validated


def _require_str(value: object, name: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_int(value: object, name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    return value


def _require_nonneg_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _parse_nonneg_int_str(value: str, name: str) -> int:
    if not value.isascii() or _NONNEG_INT_STR.fullmatch(value) is None:
        raise ValueError(f"{name} must be a non-negative integer string")
    return int(value)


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


def _validate_cutoff_value(value: object) -> date | datetime:
    if type(value) is date:
        return value
    if type(value) is datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("model_cutoff_date must be UTC-aware")
        if value.utcoffset() != timedelta(0):
            raise ValueError("model_cutoff_date must have UTC offset zero")
        return utc_us_to_datetime(datetime_to_utc_us(value))
    raise ValueError("model_cutoff_date must be a date or UTC-aware datetime")


def _parse_cutoff_str(value: str, name: str) -> date | datetime:
    if not value or not value.isascii() or value != value.strip():
        raise ValueError(
            f"{name} must be a strict ISO-8601 UTC date or timestamp string"
        )
    if _ISO_DATE.fullmatch(value) is not None:
        return date.fromisoformat(value)
    if _ISO_UTC_DATETIME.fullmatch(value) is not None:
        iso_text = f"{value[:-1]}+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(iso_text)
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise ValueError(f"{name} must have UTC offset zero")
        return utc_us_to_datetime(datetime_to_utc_us(parsed))
    raise ValueError(
        f"{name} must be a strict ISO-8601 UTC date (YYYY-MM-DD) or "
        "UTC timestamp (YYYY-MM-DDTHH:MM:SSZ)"
    )


def _parse_cutoff_input(value: object, name: str) -> date | datetime:
    if type(value) is date or type(value) is datetime:
        return _validate_cutoff_value(value)
    if type(value) is str:
        return _parse_cutoff_str(value, name)
    raise ValueError(
        f"{name} must be a date, UTC-aware datetime, or strict ISO-8601 UTC string"
    )


def _format_cutoff_param(value: date | datetime) -> str:
    if type(value) is date:
        return value.isoformat()
    assert type(value) is datetime
    normalized = utc_us_to_datetime(datetime_to_utc_us(value))
    text = normalized.isoformat()
    return f"{text[:-6]}Z" if text.endswith("+00:00") else text


def _parse_agreement(value: object, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number in [0, 1]")
    if type(value) is Decimal:
        dec = value
    elif type(value) is int:
        dec = Decimal(value)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number in [0, 1]")
        dec = Decimal(str(value))
    else:
        raise ValueError(f"{name} must be a finite number in [0, 1]")
    if not dec.is_finite() or dec < Decimal(0) or dec > Decimal(1):
        raise ValueError(f"{name} must be between 0 and 1")
    return dec


def _parse_agreement_str(value: str, name: str) -> Decimal:
    if not value.isascii() or _DECIMAL_STR.fullmatch(value) is None:
        raise ValueError(f"{name} must be a finite decimal string in [0, 1]")
    try:
        dec = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{name} must be a finite decimal string in [0, 1]") from error
    if not dec.is_finite() or dec < Decimal(0) or dec > Decimal(1):
        raise ValueError(f"{name} must be between 0 and 1")
    return dec


def _format_decimal_param(value: Decimal) -> str:
    normalized = value.normalize()
    if normalized == 0:
        return "0"
    return format(normalized, "f")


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
