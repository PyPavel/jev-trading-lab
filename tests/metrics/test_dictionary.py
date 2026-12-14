"""Every metric this package exports is a name in the dictionary."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import jev_trading_lab.metrics as metrics

_YAML = Path(__file__).parents[2] / "docs" / "metrics_dictionary.yaml"
_NAMES = set(re.findall(r"\{name:\s*([a-z0-9_]+)", _YAML.read_text()))
_HELPERS = frozenset({"block_bootstrap", "money_usd"})
_PHASE_3 = frozenset(
    {
        "brier",
        "brier_market",
        "log_loss",
        "resolved_markets",
        "delta_brier_ci95_high",
    }
)


def test_dictionary_contains_every_exported_metric_name() -> None:
    exported = {
        name
        for name, value in vars(metrics).items()
        if inspect.isfunction(value)
        and value.__module__ == metrics.__name__
        and not name.startswith("_")
    }
    assert metrics.METRIC_NAMES <= _NAMES
    assert exported - _HELPERS == metrics.METRIC_NAMES
    assert _PHASE_3 <= _NAMES
    for name in _PHASE_3:
        assert name not in exported
