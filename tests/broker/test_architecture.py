from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src/jev_trading_lab"


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
            modules.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def test_llm_and_risk_do_not_import_broker() -> None:
    for package in ("llm", "risk"):
        for path in sorted((SRC / package).rglob("*.py")):
            for module in _imported_modules(path):
                assert "broker" not in module.split("."), (
                    f"{path.relative_to(ROOT)} imports {module}"
                )
                assert "alpaca" not in module.casefold()


def test_broker_does_not_import_llm() -> None:
    for path in sorted((SRC / "broker").rglob("*.py")):
        for module in _imported_modules(path):
            segments = module.split(".")
            assert "llm" not in segments, f"{path.name} imports {module}"
            assert not module.startswith("jev_trading_lab.llm")
