"""Every metric this package exports is a name in the dictionary."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

import jev_trading_lab.metrics as metrics
from jev_trading_lab.exporter import (
    LLM_OUTCOMES,
    QUOTE_REJECTION_REASONS,
    MetricsExporter,
)

_YAML = Path(__file__).parents[2] / "docs" / "metrics_dictionary.yaml"
_NAMES = set(re.findall(r"\{name:\s*([a-z0-9_]+)", _YAML.read_text()))
_HELPERS = frozenset(
    {
        "block_bootstrap",
        "money_usd",
        "brier_score",
        "brier_skill_score",
        "delta_brier",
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
    for name in (
        "brier",
        "brier_market",
        "log_loss",
        "resolved_markets",
        "delta_brier_ci95_high",
    ):
        assert name in metrics.METRIC_NAMES
        assert name in exported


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
    assert _alpaca_quote_rejection_reasons() <= QUOTE_REJECTION_REASONS

    exporter = MetricsExporter()
    assert exporter.quote_rejections_total._labelnames == labels
    assert "# TYPE trader_quote_rejections_total counter" in exporter.render()


def test_llm_calls_and_latency_metrics_align_with_dictionary() -> None:
    text = _YAML.read_text()
    calls_match = re.search(
        r"\{name:\s*llm_calls_total,\s*type:\s*(\w+),\s*"
        r"labels:\s*\[([^\]]+)\].*outcome in \{([^}]+)\}",
        text,
    )
    assert calls_match is not None
    assert calls_match.group(1) == "counter"
    calls_labels = tuple(part.strip() for part in calls_match.group(2).split(","))
    yaml_outcomes = frozenset(part.strip() for part in calls_match.group(3).split(","))
    assert calls_labels == ("model", "outcome")
    assert LLM_OUTCOMES == yaml_outcomes

    latency_match = re.search(
        r"\{name:\s*llm_latency_seconds,\s*type:\s*(\w+),\s*labels:\s*\[([^\]]+)\]",
        text,
    )
    assert latency_match is not None
    assert latency_match.group(1) == "histogram"
    latency_labels = tuple(part.strip() for part in latency_match.group(2).split(","))
    assert latency_labels == ("model",)

    exporter = MetricsExporter()
    assert exporter.llm_calls_total._labelnames == calls_labels
    assert exporter.llm_latency_seconds._labelnames == latency_labels
    rendered = exporter.render()
    assert "# TYPE trader_llm_calls_total counter" in rendered
    assert "# TYPE trader_llm_latency_seconds histogram" in rendered
    # Every exported Prometheus metric family name (excluding Prometheus client's
    # auto-generated *_created companion timestamps) must belong to the dictionary.
    exported_families = {
        match.group(1).removeprefix("trader_")
        for match in re.finditer(r"^# TYPE (trader_[a-z0-9_]+) ", rendered, re.M)
        if not match.group(1).endswith("_created")
    }
    assert exported_families <= _NAMES


def _alpaca_quote_rejection_reasons() -> frozenset[str]:
    path = Path(__file__).parents[2] / "src/jev_trading_lab/stocks/alpaca_quotes.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    reasons: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = ""
        if isinstance(node.func, ast.Name):
            name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        if name != "_reject" or len(node.args) < 2:
            continue
        reason = node.args[1]
        if isinstance(reason, ast.Constant) and isinstance(reason.value, str):
            reasons.add(reason.value)
        else:
            raise AssertionError("quote rejection reason must be a string literal")
    assert reasons, "expected QuoteRejected reasons in alpaca_quotes.py"
    return frozenset(reasons)
