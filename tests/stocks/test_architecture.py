"""Stocks import boundaries: no LLM, no Kalshi, no broker order APIs."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._import_boundaries import (
    imported_modules_from_source,
    scan_imported_modules_from_path,
)

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
STOCKS_DIR = ROOT / "src/jev_trading_lab/stocks"
STOCKS_PACKAGE = "jev_trading_lab.stocks"

_ALPACA_PAPER = "jev_trading_lab.broker.alpaca_paper"
_ALLOWED_ALPACA_PAPER_NAMES = frozenset(
    {
        "AlpacaCredentials",
        "DEFAULT_KEY_ID_FILE",
        "DEFAULT_SECRET_FILE",
        "KEY_ID_FILE_ENV",
        "SECRET_FILE_ENV",
        "load_alpaca_credentials",
        "load_broker_json",
    }
)
_ALLOWED_ADAPTER_NAMES = frozenset({"normalize_symbol"})
_FORBIDDEN_ORDER_NAMES = frozenset(
    {
        "AlpacaPaperAdapter",
        "cancel_order",
        "map_reject_reason",
        "parse_account",
        "parse_broker_order",
        "parse_position",
        "require_order_matches_request",
        "submit_order",
    }
)


def _boundary_violations(modules: tuple[str, ...] | set[str]) -> list[str]:
    imported = tuple(modules)
    violations: list[str] = []
    paper_aliases: list[str] = []
    saw_paper_module = False
    for name in imported:
        segments = name.split(".")
        if "llm" in segments or name.startswith("jev_trading_lab.llm"):
            violations.append(f"llm import {name}")
        if "kalshi" in segments or name.startswith("jev_trading_lab.kalshi"):
            violations.append(f"kalshi import {name}")
        if name == _ALPACA_PAPER:
            saw_paper_module = True
            continue
        if name.startswith(_ALPACA_PAPER + "."):
            alias = name[len(_ALPACA_PAPER) + 1 :].split(".", 1)[0]
            paper_aliases.append(alias)
            forbidden = alias in _FORBIDDEN_ORDER_NAMES
            allowed = alias in _ALLOWED_ALPACA_PAPER_NAMES
            if forbidden or not allowed:
                violations.append(f"broker order import {name}")
        if name == "jev_trading_lab.broker.adapter":
            continue
        if name.startswith("jev_trading_lab.broker.adapter."):
            alias = name[len("jev_trading_lab.broker.adapter.") :].split(".", 1)[0]
            if alias not in _ALLOWED_ADAPTER_NAMES:
                violations.append(f"broker adapter import {name}")
        leaf = segments[-1]
        if leaf in _FORBIDDEN_ORDER_NAMES:
            violations.append(f"broker order API {name}")
    if saw_paper_module and not paper_aliases:
        violations.append(f"bare import {_ALPACA_PAPER}")
    return violations


def test_stocks_package_respects_import_boundaries() -> None:
    files = sorted(STOCKS_DIR.rglob("*.py"))
    assert files, "expected stocks sources"
    assert (STOCKS_DIR / "alpaca_quotes.py") in files
    for path in files:
        scan = scan_imported_modules_from_path(path, src_root=SRC_ROOT)
        assert not scan.non_literal_dynamic_imports, (
            f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
            f"{scan.non_literal_dynamic_imports}"
        )
        violations = _boundary_violations(scan.modules)
        assert not violations, f"{path.relative_to(ROOT)}: {violations}"


def test_alpaca_quotes_imports_only_allowed_broker_helpers() -> None:
    scan = scan_imported_modules_from_path(
        STOCKS_DIR / "alpaca_quotes.py", src_root=SRC_ROOT
    )
    imported = set(scan.modules)
    assert "jev_trading_lab.broker.alpaca_paper.load_broker_json" in imported
    assert "jev_trading_lab.broker.alpaca_paper.load_alpaca_credentials" in imported
    assert "jev_trading_lab.broker.http.SecureHttpTransport" in imported
    assert "jev_trading_lab.broker.adapter.normalize_symbol" in imported
    assert not _boundary_violations(scan.modules)


@pytest.mark.parametrize(
    "source",
    (
        "from .. import llm\n",
        "from jev_trading_lab import llm\n",
        "from ..llm import client\n",
        "import jev_trading_lab.llm\n",
        'import importlib\nimportlib.import_module("jev_trading_lab.llm")\n',
        '__import__("jev_trading_lab.llm")\n',
        "from .. import kalshi\n",
        "from jev_trading_lab import kalshi\n",
        'import importlib\nimportlib.import_module("jev_trading_lab.kalshi")\n',
        "from ..broker.alpaca_paper import AlpacaPaperAdapter\n",
        "from jev_trading_lab.broker.alpaca_paper import submit_order\n",
        "from ..broker.alpaca_paper import cancel_order\n",
        "import jev_trading_lab.broker.alpaca_paper\n",
        (
            "import importlib\n"
            'importlib.import_module("jev_trading_lab.broker.alpaca_paper")\n'
        ),
        "from ..broker.adapter import OrderRequest\n",
    ),
)
def test_stocks_boundary_detects_forbidden_imports(source: str) -> None:
    imported = imported_modules_from_source(source, package=STOCKS_PACKAGE)
    assert _boundary_violations(imported), source
