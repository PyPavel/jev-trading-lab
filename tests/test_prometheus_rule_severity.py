from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_prometheus_rule_severity.py"


def _checker():
    spec = importlib.util.spec_from_file_location(
        "check_prometheus_rule_severity", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_rules(tmp_path: Path, content: str) -> Path:
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "fixture.yml").write_text(content, encoding="utf-8")
    return rules


def test_repository_rules_have_allowed_severities() -> None:
    checker = _checker()
    assert checker.severity_violations(ROOT / "deploy/prometheus/rules") == []


def test_annotation_only_severity_is_rejected(tmp_path: Path) -> None:
    checker = _checker()
    rules = _write_rules(
        tmp_path,
        "groups:\n"
        "  - name: g\n"
        "    rules:\n"
        "      - alert: OnlyAnnotation\n"
        "        expr: vector(1)\n"
        "        annotations:\n"
        "          severity: critical\n",
    )
    violations = checker.severity_violations(rules)
    assert any("missing" in item and "OnlyAnnotation" in item for item in violations)


def test_expr_first_alert_without_severity_is_rejected(tmp_path: Path) -> None:
    checker = _checker()
    rules = _write_rules(
        tmp_path,
        "groups:\n"
        "  - name: g\n"
        "    rules:\n"
        "      - expr: vector(1)\n"
        "        alert: ExprFirst\n",
    )
    violations = checker.severity_violations(rules)
    assert any("missing" in item and "ExprFirst" in item for item in violations)


def test_flow_style_bad_severity_is_rejected(tmp_path: Path) -> None:
    checker = _checker()
    rules = _write_rules(
        tmp_path,
        "groups:\n"
        "  - name: g\n"
        "    rules:\n"
        "      - alert: FlowBad\n"
        "        expr: vector(1)\n"
        "        labels: {severity: page}\n",
    )
    violations = checker.severity_violations(rules)
    assert any("page" in item and "FlowBad" in item for item in violations)


def test_flow_style_info_severity_is_accepted(tmp_path: Path) -> None:
    checker = _checker()
    rules = _write_rules(
        tmp_path,
        "groups:\n"
        "  - name: g\n"
        "    rules:\n"
        "      - alert: FlowGood\n"
        "        expr: vector(1)\n"
        "        labels: {severity: info}\n",
    )
    assert checker.severity_violations(rules) == []


def test_non_string_severity_is_rejected(tmp_path: Path) -> None:
    checker = _checker()
    rules = _write_rules(
        tmp_path,
        "groups:\n"
        "  - name: g\n"
        "    rules:\n"
        "      - alert: NumericSeverity\n"
        "        expr: vector(1)\n"
        "        labels:\n"
        "          severity: 1\n",
    )
    violations = checker.severity_violations(rules)
    assert any("NumericSeverity" in item for item in violations)
