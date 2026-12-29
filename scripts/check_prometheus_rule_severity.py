#!/usr/bin/env python3
"""Fail closed unless every Prometheus alert severity is a lowercase enum value."""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).absolute().parent.parent
RULES_DIR = ROOT / "deploy/prometheus/rules"
ALLOWED_SEVERITIES = frozenset({"critical", "warning", "info"})
_ALERT_RE = re.compile(r"^(\s*)-\s+alert:\s*(.+?)\s*$")
_RECORD_RE = re.compile(r"^(\s*)-\s+record:\s*(.+?)\s*$")
_SEVERITY_RE = re.compile(r"^\s*severity:\s*(.*?)\s*$")
_COMMENT_RE = re.compile(r"^\s*#")


def _strip_comment(line: str) -> str:
    if _COMMENT_RE.match(line):
        return ""
    return line.split(" #", 1)[0].rstrip()


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def severity_violations(rules_dir: Path) -> list[str]:
    violations: list[str] = []
    rule_files = sorted(
        path
        for path in rules_dir.glob("*")
        if path.is_file() and path.suffix in {".yml", ".yaml"}
    )
    if not rule_files:
        return [f"{rules_dir}: no Prometheus rule files found"]

    for path in rule_files:
        relative = path.as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            violations.append(f"{relative}: unreadable rule file: {error}")
            continue
        current_alert: str | None = None
        seen_severity = False
        for line_number, raw in enumerate(text.splitlines(), start=1):
            line = _strip_comment(raw)
            if not line:
                continue
            alert_match = _ALERT_RE.match(line)
            record_match = _RECORD_RE.match(line)
            if alert_match or record_match:
                if current_alert is not None and not seen_severity:
                    violations.append(
                        f"{relative}: alert {current_alert!r} is missing "
                        "a severity label"
                    )
                current_alert = (
                    _unquote(alert_match.group(2).strip()) if alert_match else None
                )
                seen_severity = False
                continue
            severity_match = _SEVERITY_RE.match(line)
            if severity_match is None:
                continue
            seen_severity = True
            severity = _unquote(severity_match.group(1).strip())
            if severity not in ALLOWED_SEVERITIES:
                location = (
                    f"alert {current_alert!r}"
                    if current_alert
                    else f"line {line_number}"
                )
                violations.append(
                    f"{relative}: {location} severity {severity!r} is not in "
                    "{critical, warning, info}"
                )
        if current_alert is not None and not seen_severity:
            violations.append(
                f"{relative}: alert {current_alert!r} is missing a severity label"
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
