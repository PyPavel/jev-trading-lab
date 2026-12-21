"""Static contract tests for P2-1c Grafana provisioning and smoke-backtest dashboard."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS_DIR = ROOT / "deploy/grafana/dashboards"
SMOKE_DASHBOARD = DASHBOARDS_DIR / "smoke-backtest.json"
MLFLOW_DS_YML = ROOT / "deploy/grafana/provisioning/datasources/mlflow-ro.yml"
DASHBOARDS_YML = ROOT / "deploy/grafana/provisioning/dashboards/dashboards.yml"

_ALLOWED_MLFLOW_TABLES = frozenset({"public.runs", "public.metrics", "public.params"})
_FORBIDDEN_SQL_TOKENS = (
    "experiments",
    "tags",
    "trial_registry",
    "insert ",
    "update ",
    "delete ",
    "drop ",
    "alter ",
    "truncate ",
    "create ",
)
_TABLE_REF_RE = re.compile(r"\b(?:from|join)\s+(public\.[a-z_]+)\b", re.IGNORECASE)


def test_mlflow_datasource_has_explicit_uid() -> None:
    text = MLFLOW_DS_YML.read_text(encoding="utf-8")
    assert "uid: mlflow-ro" in text
    assert "user: grafana_ro" in text
    assert "database: mlflow" in text
    assert "$__file{/run/grafana-secrets/grafana_ro_password}" in text


def test_dashboard_provisioning_points_to_mounted_dir() -> None:
    text = DASHBOARDS_YML.read_text(encoding="utf-8")
    assert "path: /var/lib/grafana/dashboards" in text
    assert "allowUiUpdates: false" in text


def test_smoke_backtest_dashboard_json_contract() -> None:
    files = sorted(DASHBOARDS_DIR.glob("*.json"))
    assert SMOKE_DASHBOARD in files

    data = json.loads(SMOKE_DASHBOARD.read_text(encoding="utf-8"))
    assert data["uid"] == "smoke-backtest"
    assert isinstance(data["title"], str) and data["title"].strip()
    assert isinstance(data["schemaVersion"], int) and data["schemaVersion"] >= 39
    assert data["editable"] is False

    panels = data["panels"]
    assert isinstance(panels, list) and len(panels) >= 3

    all_tables: set[str] = set()
    for panel in panels:
        assert panel["datasource"] == {"type": "postgres", "uid": "mlflow-ro"}
        targets = panel["targets"]
        assert isinstance(targets, list) and len(targets) >= 1
        for target in targets:
            assert target["datasource"] == {"type": "postgres", "uid": "mlflow-ro"}
            assert target["format"] == "table"
            assert target["rawQuery"] is True
            sql = target["rawSql"]
            assert isinstance(sql, str) and sql.strip()
            lowered = sql.casefold()
            for forbidden in _FORBIDDEN_SQL_TOKENS:
                assert forbidden not in lowered, (
                    f"forbidden SQL token {forbidden!r} in panel {panel['id']}"
                )
            tables = {m.lower() for m in _TABLE_REF_RE.findall(sql)}
            assert tables, (
                f"panel {panel['id']} SQL must query explicit public.* tables"
            )
            assert tables <= _ALLOWED_MLFLOW_TABLES, (
                f"panel {panel['id']} queries non-allowlisted tables: "
                f"{sorted(tables - _ALLOWED_MLFLOW_TABLES)}"
            )
            assert "strategy_id" in sql and "'smoke_swing'" in sql, (
                f"panel {panel['id']} must filter active smoke runs via strategy_id"
            )
            all_tables |= tables

    # Panels 1 and 2 read metrics and must deduplicate multi-step rows via DISTINCT ON.
    for panel_id in (1, 2):
        panel = next(p for p in panels if p["id"] == panel_id)
        sql = panel["targets"][0]["rawSql"]
        assert "DISTINCT ON" in sql
        assert "m.step DESC, m.timestamp DESC" in sql

    assert all_tables == _ALLOWED_MLFLOW_TABLES
