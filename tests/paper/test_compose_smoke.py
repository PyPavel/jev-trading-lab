"""Compose paper profile config smoke. Full start runs in CI when Docker exists."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


def test_paper_compose_profile_config(tmp_path: Path) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in (
        "postgres_password",
        "trader_owner_password",
        "trader_app_password",
        "mlflow_db_password",
        "grafana_ro_password",
        "grafana_admin_password",
        "alpaca_api_key_id",
        "alpaca_api_secret_key",
    ):
        (secrets / name).write_text(f"smoke-{name}\n", encoding="utf-8")
    env = os.environ.copy()
    env["TRADER_IMAGE_TAG"] = "smoke"
    env["JEV_MLFLOW_RUN_ID"] = "smoke-run"
    env["SECRETS_DIR"] = str(secrets)
    result = subprocess.run(
        ["docker", "compose", "--profile", "paper", "config"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "paper-trader" in result.stdout
    assert "ALPACA_API_KEY_ID_FILE" in result.stdout


def test_paper_compose_smoke_script_exists() -> None:
    script = ROOT / "scripts" / "paper_compose_smoke.sh"
    assert script.is_file()
