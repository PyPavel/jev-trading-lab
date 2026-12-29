#!/usr/bin/env python3
"""Fail closed unless every Prometheus alert severity is a lowercase enum value."""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).absolute().parent.parent
RULES_DIR = ROOT / "deploy/prometheus/rules"
ALLOWED_SEVERITIES = frozenset({"critical", "warning", "info"})


def _rule_files(rules_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in rules_dir.glob("*")
        if path.is_file() and path.suffix in {".yml", ".yaml"}
    )


def _alert_name(rule: dict[str, Any]) -> str:
    alert = rule.get("alert")
    return alert if isinstance(alert, str) else repr(alert)


def severity_violations(rules_dir: Path) -> list[str]:
    violations: list[str] = []
    rule_files = _rule_files(rules_dir)
    if not rule_files:
        return [f"{rules_dir}: no Prometheus rule files found"]

    for path in rule_files:
        relative = path.as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            violations.append(f"{relative}: unreadable rule file: {error}")
            continue
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as error:
            violations.append(f"{relative}: invalid YAML: {error}")
            continue
        if not isinstance(data, dict):
            violations.append(f"{relative}: rule file must be a mapping")
            continue
        groups = data.get("groups")
        if not isinstance(groups, list):
            violations.append(f"{relative}: groups must be a list")
            continue
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict):
                violations.append(f"{relative}: group {group_index} must be a mapping")
                continue
            rules = group.get("rules")
            if not isinstance(rules, list):
                violations.append(
                    f"{relative}: group {group_index} rules must be a list"
                )
                continue
            for rule_index, rule in enumerate(rules):
                if not isinstance(rule, dict):
                    violations.append(
                        f"{relative}: group {group_index} rule {rule_index} "
                        "must be a mapping"
                    )
                    continue
                if "alert" not in rule:
                    continue
                alert = _alert_name(rule)
                labels = rule.get("labels")
                if not isinstance(labels, dict) or "severity" not in labels:
                    violations.append(
                        f"{relative}: alert {alert!r} is missing a severity label"
                    )
                    continue
                severity = labels["severity"]
                if type(severity) is not str or severity not in ALLOWED_SEVERITIES:
                    violations.append(
                        f"{relative}: alert {alert!r} severity {severity!r} is not in "
                        "{critical, warning, info}"
                    )
    return violations


def check_rules(rules_dir: Path) -> int:
    violations = severity_violations(rules_dir)
    if violations:
        for violation in violations:
            print(f"prometheus severity gate: {violation}", file=sys.stderr, flush=True)
        return 1
    print("Prometheus rule severity labels are valid.", flush=True)
    return 0


def negative_control() -> int:
    clean = check_rules(RULES_DIR)
    if clean != 0:
        print(
            "prometheus severity gate: clean rules did not pass",
            file=sys.stderr,
            flush=True,
        )
        return 1

    work = Path(tempfile.mkdtemp(prefix="jev-prom-severity-"))
    try:
        planted_dir = work / "rules"
        shutil.copytree(RULES_DIR, planted_dir)
        planted = planted_dir / "negative_control_bad_severity.yml"
        planted.write_text(
            "groups:\n"
            "  - name: negative_control\n"
            "    rules:\n"
            "      - alert: PlantedBadSeverity\n"
            "        expr: vector(1)\n"
            "        labels:\n"
            "          severity: page\n",
            encoding="utf-8",
        )
        planted_code = check_rules(planted_dir)
        if planted_code == 0:
            print(
                "prometheus severity gate: planted bad severity was not rejected",
                file=sys.stderr,
                flush=True,
            )
            return 1
        print(
            "OK: severity gate rejected the planted bad-severity fixture",
            flush=True,
        )
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--negative-control",
        action="store_true",
        help="require clean rules to pass and a planted bad severity to fail",
    )
    parser.add_argument(
        "--rules-dir",
        type=Path,
        default=RULES_DIR,
        help="directory of Prometheus rule files",
    )
    args = parser.parse_args(argv)
    if args.negative_control:
        return negative_control()
    return check_rules(args.rules_dir)


if __name__ == "__main__":
    raise SystemExit(main())
