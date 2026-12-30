"""Paper package import boundaries: no LLM, no Kalshi; LLM has no order tools."""

from __future__ import annotations

import ast
from pathlib import Path

from tests._import_boundaries import scan_imported_modules_from_path

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
PAPER_DIR = ROOT / "src/jev_trading_lab/paper"
LLM_DIR = ROOT / "src/jev_trading_lab/llm"

_ORDER_TOOLS = frozenset(
    {
        "submit_order",
        "cancel_order",
        "place_order",
        "AlpacaPaperAdapter",
        "BrokerAdapter",
        "OrderRequest",
    }
)


def test_paper_does_not_import_llm_or_kalshi() -> None:
    files = sorted(PAPER_DIR.rglob("*.py"))
    assert files, "expected paper sources"
    for path in files:
        scan = scan_imported_modules_from_path(path, src_root=SRC_ROOT)
        assert not scan.non_literal_dynamic_imports, (
            f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
            f"{scan.non_literal_dynamic_imports}"
        )
        for module in scan.modules:
            segments = module.split(".")
            assert "llm" not in segments, f"{path.name} imports {module}"
            assert "kalshi" not in segments, f"{path.name} imports {module}"
            assert not module.startswith("jev_trading_lab.llm")
            assert not module.startswith("jev_trading_lab.kalshi")


def test_llm_agents_never_get_order_placing_tools() -> None:
    files = sorted(LLM_DIR.rglob("*.py"))
    assert files, "expected llm sources"
    for path in files:
        scan = scan_imported_modules_from_path(path, src_root=SRC_ROOT)
        for module in scan.modules:
            leaf = module.split(".")[-1]
            assert leaf not in _ORDER_TOOLS, f"{path.name} imports {module}"
            assert "broker" not in module.split(".")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                assert node.name not in _ORDER_TOOLS
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"submit_order", "cancel_order", "place_order"}
