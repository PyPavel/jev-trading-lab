"""Negative tests for AST import-boundary extraction."""

from __future__ import annotations

import ast

import pytest

from tests._import_boundaries import (
    imported_modules_from_source,
    scan_imported_modules,
)

_KALSHI_PACKAGE = "jev_trading_lab.kalshi"
_BROKER_PACKAGE = "jev_trading_lab.broker"


def _modules(source: str, *, package: str) -> set[str]:
    return set(imported_modules_from_source(source, package=package))


def test_relative_from_dotdot_broker_import_is_detected() -> None:
    imported = _modules("from ..broker import adapter\n", package=_KALSHI_PACKAGE)
    assert "jev_trading_lab.broker" in imported
    assert "jev_trading_lab.broker.adapter" in imported


def test_from_package_import_broker_is_detected() -> None:
    imported = _modules("from jev_trading_lab import broker\n", package=_KALSHI_PACKAGE)
    assert "jev_trading_lab.broker" in imported


def test_from_dotdot_import_broker_is_detected() -> None:
    imported = _modules("from .. import broker\n", package=_KALSHI_PACKAGE)
    assert "jev_trading_lab.broker" in imported


def test_from_dotdot_import_llm_is_detected() -> None:
    imported = _modules("from .. import llm\n", package=_BROKER_PACKAGE)
    assert "jev_trading_lab.llm" in imported


def test_importlib_import_module_literal_is_detected() -> None:
    imported = _modules(
        'import importlib\nimportlib.import_module("jev_trading_lab.broker")\n',
        package=_KALSHI_PACKAGE,
    )
    assert "jev_trading_lab.broker" in imported


def test_dunder_import_literal_is_detected() -> None:
    imported = _modules(
        '__import__("jev_trading_lab.llm")\n',
        package=_BROKER_PACKAGE,
    )
    assert "jev_trading_lab.llm" in imported


@pytest.mark.parametrize(
    "source",
    (
        "import importlib\nimportlib.import_module(name)\n",
        "__import__(module_name)\n",
        'import importlib\nimportlib.import_module(f"jev_trading_lab.{pkg}")\n',
    ),
)
def test_non_literal_dynamic_import_is_flagged(source: str) -> None:
    scan = scan_imported_modules(ast.parse(source), package=_KALSHI_PACKAGE)
    assert scan.non_literal_dynamic_imports


def test_star_import_is_recorded_per_node() -> None:
    scan = scan_imported_modules(
        ast.parse("from ... import *\n"), package="jev_trading_lab.stocks.alpaca_quotes"
    )
    assert scan.records
    assert scan.records[0].star
    assert scan.records[0].kind == "from"
