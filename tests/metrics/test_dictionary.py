"""Every metric this package exports is a name in the dictionary."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import jev_trading_lab.metrics as metrics
from jev_trading_lab.exporter import QUOTE_REJECTION_REASONS, MetricsExporter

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


def test_quote_rejection_reasons_and_metric_align_with_dictionary() -> None:
    text = _YAML.read_text()
    match = re.search(
        r"\{name:\s*quote_rejections_total,\s*type:\s*(\w+),\s*"
        r"labels:\s*\[([^\]]+)\].*reasons\s+([a-z0-9_|]+);",
        text,
    )
    assert match is not None
    metric_type = match.group(1)
    labels = tuple(part.strip() for part in match.group(2).split(","))
    yaml_reasons = frozenset(match.group(3).split("|"))

    assert "quote_rejections_total" in _NAMES
    assert metric_type == "counter"
    assert labels == ("venue", "reason")
    assert QUOTE_REJECTION_REASONS == yaml_reasons

    exporter = MetricsExporter()
    assert exporter.quote_rejections_total._labelnames == labels
    assert "# TYPE trader_quote_rejections_total counter" in exporter.render()
