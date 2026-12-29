"""Read-only architecture: no order surface, import boundaries, network guard."""

from __future__ import annotations

import ast
import socket
from pathlib import Path

import pytest

from tests._import_boundaries import scan_imported_modules_from_path

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
KALSHI_DIR = ROOT / "src/jev_trading_lab/kalshi"
LLM_DIR = ROOT / "src/jev_trading_lab/llm"

_ORDER_MARKERS = (
    "/portfolio/orders",
    "/portfolio/events/orders",
    "place_order",
    "cancel_order",
    "amend_order",
    "create_order",
)

_FORBIDDEN_BROKER = ("jev_trading_lab.broker",)
_FORBIDDEN_LLM_IMPORTS = (
    "jev_trading_lab.broker",
    "jev_trading_lab.kalshi",
    "jev_trading_lab.kalshi.client",
)


def _assert_no_forbidden_imports(directory: Path, forbidden: tuple[str, ...]) -> None:
    files = sorted(directory.rglob("*.py"))
    assert files, f"expected Python sources under {directory}"
    for path in files:
        scan = scan_imported_modules_from_path(path, src_root=SRC_ROOT)
        assert not scan.non_literal_dynamic_imports, (
            f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
            f"{scan.non_literal_dynamic_imports}"
        )
        for name in scan.modules:
            assert not any(
                name == item or name.startswith(item + ".") for item in forbidden
            ), f"{path.name} imports {name}"


def test_kalshi_package_exposes_no_order_methods_or_endpoints() -> None:
    files = sorted(KALSHI_DIR.rglob("*.py"))
    assert files, "expected Kalshi collector sources"
    for path in files:
        text = path.read_text(encoding="utf-8")
        lowered = text.casefold()
        for marker in _ORDER_MARKERS:
            assert marker.casefold() not in lowered, f"{path.name} contains {marker}"
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value == "POST":
                raise AssertionError(f"{path.name} contains HTTP POST")
            if isinstance(node, ast.FunctionDef):
                assert "order" not in node.name.casefold() or node.name.casefold() in {
                    "orderbook"
                }


def test_kalshi_does_not_import_broker() -> None:
    _assert_no_forbidden_imports(KALSHI_DIR, _FORBIDDEN_BROKER)


def test_llm_does_not_import_broker_or_kalshi_request_layer() -> None:
    _assert_no_forbidden_imports(LLM_DIR, _FORBIDDEN_LLM_IMPORTS)


def test_network_guard_blocks_sockets() -> None:
    with pytest.raises(AssertionError, match="network"):
        socket.socket()
