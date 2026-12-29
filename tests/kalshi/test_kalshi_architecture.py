"""Read-only architecture: no order surface, import boundaries, network guard."""

from __future__ import annotations

import ast
import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KALSHI_DIR = ROOT / "src/jev_trading_lab/kalshi"
LLM_DIR = ROOT / "src/jev_trading_lab/llm"
BROKER_DIR = ROOT / "src/jev_trading_lab/broker"

_ORDER_MARKERS = (
    "/portfolio/orders",
    "/portfolio/events/orders",
    "place_order",
    "cancel_order",
    "amend_order",
    "create_order",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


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
    assert not BROKER_DIR.exists()
    for path in KALSHI_DIR.rglob("*.py"):
        imported = _imports(path)
        assert not any(
            name == "jev_trading_lab.broker"
            or name.startswith("jev_trading_lab.broker.")
            for name in imported
        )


def test_llm_does_not_import_broker_or_kalshi_request_layer() -> None:
    for path in LLM_DIR.rglob("*.py"):
        imported = _imports(path)
        forbidden = (
            "jev_trading_lab.broker",
            "jev_trading_lab.kalshi",
            "jev_trading_lab.kalshi.client",
        )
        for name in imported:
            assert not any(
                name == item or name.startswith(item + ".") for item in forbidden
            ), f"{path.name} imports {name}"


def test_network_guard_blocks_sockets() -> None:
    with pytest.raises(AssertionError, match="network"):
        socket.socket()
