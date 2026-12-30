"""Stocks import boundaries: no LLM, no Kalshi, no broker order APIs."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests._import_boundaries import (
    ImportRecord,
    scan_imported_modules_from_path,
    scan_imported_modules_from_source,
)

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
STOCKS_DIR = ROOT / "src/jev_trading_lab/stocks"
STOCKS_PACKAGE = "jev_trading_lab.stocks"
ALPACA_QUOTES = STOCKS_DIR / "alpaca_quotes.py"

_CREDENTIALS = "jev_trading_lab.broker.credentials"
_JSONIO = "jev_trading_lab.broker.jsonio"
_DATA_TRANSPORT = "jev_trading_lab.broker.data_transport"
_ADAPTER = "jev_trading_lab.broker.adapter"

_MODULE_ALLOWLIST: dict[str, frozenset[str]] = {
    _CREDENTIALS: frozenset(
        {
            "AlpacaCredentials",
            "DEFAULT_KEY_ID_FILE",
            "DEFAULT_SECRET_FILE",
            "KEY_ID_FILE_ENV",
            "SECRET_FILE_ENV",
            "load_alpaca_credentials",
        }
    ),
    _JSONIO: frozenset({"load_broker_json"}),
    _DATA_TRANSPORT: frozenset(
        {
            "DATA_BASE_URL",
            "BrokerAuthError",
            "BrokerConfigError",
            "BrokerHttpError",
            "BrokerProtocolError",
            "BrokerRedirectError",
            "HttpRequest",
            "HttpResponse",
            "HttpTransport",
            "RetryingHttpClient",
            "RetryPolicy",
            "make_data_transport",
            "validate_broker_request_path",
            "validate_data_base_url",
        }
    ),
    _ADAPTER: frozenset({"normalize_symbol"}),
}

_ALLOWED_IMPORTLIB = frozenset({"importlib.resources"})
_FORBIDDEN_ATTRS = frozenset({"__globals__", "__dict__", "__subclasses__", "_inner"})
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


def _record_violations(record: ImportRecord) -> list[str]:
    violations: list[str] = []
    module = record.module or ""
    names = record.names
    segments = module.split(".") if module else []
    imported = [module, *[f"{module}.{name}" if module else name for name in names]]
    for name in imported:
        parts = name.split(".")
        if "llm" in parts or name.startswith("jev_trading_lab.llm"):
            violations.append(f"llm import {name}")
        if "kalshi" in parts or name.startswith("jev_trading_lab.kalshi"):
            violations.append(f"kalshi import {name}")
        if "alpaca_paper" in parts:
            violations.append(f"alpaca_paper import {name}")
        if name.endswith(".SecureHttpTransport") or name == "SecureHttpTransport":
            violations.append(f"SecureHttpTransport import {name}")
        leaf = parts[-1]
        if leaf in _FORBIDDEN_ORDER_NAMES:
            violations.append(f"broker order API {name}")
    if record.star:
        violations.append(f"star import {record.raw}")
    if record.kind == "import":
        for name in names:
            if name == "jev_trading_lab" or name.startswith("jev_trading_lab."):
                violations.append(f"bare module import {name}")
            if name.startswith("jev_trading_lab.broker"):
                violations.append(f"bare module import {name}")
    if record.kind == "from" and module in {
        "jev_trading_lab.broker",
        "jev_trading_lab",
    }:
        for name in names:
            violations.append(f"bare module import {module}.{name}")
    if module.startswith("jev_trading_lab.broker"):
        allowed = _MODULE_ALLOWLIST.get(module)
        if allowed is None:
            violations.append(f"broker module not allowlisted {module}")
        else:
            if record.kind != "from" or record.star:
                violations.append(f"bare module import {module}")
            for name in names:
                if name != "*" and name not in allowed:
                    violations.append(f"broker name not allowlisted {module}.{name}")
    if module == "importlib" or module.startswith("importlib."):
        if module not in _ALLOWED_IMPORTLIB:
            violations.append(f"importlib import {module}")
        for name in names:
            qualified = f"{module}.{name}" if module else name
            if module == "importlib" and f"importlib.{name}" not in _ALLOWED_IMPORTLIB:
                violations.append(f"importlib import {qualified}")
            if name == "metadata" or qualified.startswith("importlib.metadata"):
                violations.append(f"importlib.metadata import {qualified}")
    if module == "pkgutil" or module.startswith("pkgutil."):
        if "resolve_name" in names or module == "pkgutil.resolve_name":
            violations.append(f"pkgutil.resolve_name import {record.raw}")
    if module == "importlib.metadata" or (
        module is not None and module.startswith("importlib.metadata.")
    ):
        violations.append(f"importlib.metadata import {record.raw}")
    if "sys" in segments or module == "sys" or "sys" in names:
        violations.append(f"sys import {record.raw}")
    return violations


def _dynamic_violations(tree: ast.AST) -> list[str]:
    violations: list[str] = []
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.asname or alias.name.split(".", 1)[0])
                imported_modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    imported_modules.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__import__":
            violations.append("__import__")
        elif isinstance(node, ast.Attribute) and node.attr == "__import__":
            violations.append("__import__")
        elif isinstance(node, ast.Attribute) and node.attr == "modules":
            if isinstance(node.value, ast.Name) and node.value.id == "sys":
                violations.append("sys.modules")
        elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_ATTRS:
            violations.append(node.attr)
        elif isinstance(node, ast.Attribute) and node.attr == "metadata":
            if isinstance(node.value, ast.Name) and node.value.id == "importlib":
                violations.append("importlib.metadata")
        elif isinstance(node, ast.Attribute) and node.attr == "resolve_name":
            if isinstance(node.value, ast.Name) and node.value.id == "pkgutil":
                violations.append("pkgutil.resolve_name")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "getattr" and node.args:
                target = node.args[0]
                if isinstance(target, ast.Name) and target.id in imported_modules:
                    violations.append(f"getattr on imported module {target.id}")
                if len(node.args) >= 2:
                    attr = node.args[1]
                    if (
                        isinstance(attr, ast.Constant)
                        and attr.value in _FORBIDDEN_ATTRS
                    ):
                        violations.append(f"getattr {attr.value}")
            if isinstance(func, ast.Name) and func.id in {
                "__import__",
                "import_module",
            }:
                violations.append(func.id)
            if isinstance(func, ast.Attribute) and func.attr in {
                "__import__",
                "import_module",
            }:
                violations.append(func.attr)
    return violations


def stocks_source_violations(
    source: str, *, package: str = STOCKS_PACKAGE
) -> list[str]:
    try:
        scan = scan_imported_modules_from_source(source, package=package)
    except ValueError as error:
        return [f"unresolvable import: {error}"]
    violations: list[str] = []
    if scan.non_literal_dynamic_imports:
        violations.append(
            "non-literal dynamic import: " + ", ".join(scan.non_literal_dynamic_imports)
        )
    for record in scan.records:
        violations.extend(_record_violations(record))
    tree = ast.parse(source)
    violations.extend(_dynamic_violations(tree))
    return violations


def test_stocks_package_respects_import_boundaries() -> None:
    files = sorted(STOCKS_DIR.rglob("*.py"))
    assert files, "expected stocks sources"
    assert ALPACA_QUOTES in files
    for path in files:
        source = path.read_text(encoding="utf-8")
        package = (
            STOCKS_PACKAGE if path.name != "__init__.py" else "jev_trading_lab.stocks"
        )
        if path.parent != STOCKS_DIR:
            package = "jev_trading_lab.stocks." + path.parent.name
        violations = stocks_source_violations(source, package=package)
        scan = scan_imported_modules_from_path(path, src_root=SRC_ROOT)
        assert not scan.non_literal_dynamic_imports, (
            f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
            f"{scan.non_literal_dynamic_imports}"
        )
        assert not violations, f"{path.relative_to(ROOT)}: {violations}"


def test_alpaca_quotes_imports_only_allowed_broker_helpers() -> None:
    scan = scan_imported_modules_from_path(ALPACA_QUOTES, src_root=SRC_ROOT)
    imported = set(scan.modules)
    assert "jev_trading_lab.broker.jsonio.load_broker_json" in imported
    assert "jev_trading_lab.broker.credentials.load_alpaca_credentials" in imported
    assert "jev_trading_lab.broker.data_transport.make_data_transport" in imported
    assert "jev_trading_lab.broker.adapter.normalize_symbol" in imported
    source = ALPACA_QUOTES.read_text(encoding="utf-8")
    assert "SecureHttpTransport" not in source
    assert not stocks_source_violations(source)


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
        "from ..broker import alpaca_paper\n",
        "from ..broker import http\n",
        "import jev_trading_lab.broker.alpaca_paper as ap\n",
        "from ..broker.http import SecureHttpTransport\n",
        "from ... import *\n",
        "from ..broker.credentials import *\n",
    ),
)
def test_stocks_boundary_detects_forbidden_imports(source: str) -> None:
    assert stocks_source_violations(source), source


_MUTATIONS: tuple[tuple[str, str], ...] = (
    ("bare alpaca_paper import", "import jev_trading_lab.broker.alpaca_paper as ap\n"),
    ("from broker import alpaca_paper", "from ..broker import alpaca_paper\n"),
    ("from broker import http", "from ..broker import http\n"),
    ("star import", "from ... import *\n"),
    (
        "relative alpaca_paper names",
        "from ..broker.alpaca_paper import AlpacaCredentials\n",
    ),
    (
        "absolute alpaca_paper module",
        "from jev_trading_lab.broker.alpaca_paper import load_broker_json\n",
    ),
    (
        "SecureHttpTransport direct use",
        "from ..broker.http import SecureHttpTransport\nSecureHttpTransport()\n",
    ),
    (
        "getattr bypass",
        "from ..broker import data_transport as dt\n"
        'getattr(dt, "SecureHttpTransport")\n',
    ),
    ("sys.modules bypass", 'import sys\nsys.modules["jev_trading_lab.broker.http"]\n'),
    (
        "importlib bypass",
        'import importlib\nimportlib.import_module("jev_trading_lab.broker.http")\n',
    ),
    ("dunder import bypass", '__import__("jev_trading_lab.broker.http")\n'),
    (
        "relative http SecureHttpTransport",
        "from ..broker.http import RetryingHttpClient\n",
    ),
    ("import jev_trading_lab", "import jev_trading_lab\n"),
    ("import jev_trading_lab as alias", "import jev_trading_lab as pkg\n"),
    (
        "import jev_trading_lab submodule",
        "import jev_trading_lab.broker.http\n",
    ),
    (
        "import jev_trading_lab submodule as alias",
        "import jev_trading_lab.stocks.slice as sl\n",
    ),
    ("importlib.metadata module", "import importlib.metadata\n"),
    (
        "from importlib.metadata import",
        "from importlib.metadata import version\n",
    ),
    ("from importlib import metadata", "from importlib import metadata\n"),
    (
        "pkgutil.resolve_name",
        "import pkgutil\npkgutil.resolve_name('jev_trading_lab.broker.http')\n",
    ),
    (
        "from pkgutil import resolve_name",
        "from pkgutil import resolve_name\n",
    ),
    ("__globals__ attribute", "make_data_transport.__globals__\n"),
    ("__dict__ attribute", "make_data_transport.__dict__\n"),
    ("__subclasses__ attribute", "QuoteRejected.__subclasses__()\n"),
    ("_inner attribute", "transport._inner\n"),
    ("getattr __dict__", 'getattr(make_data_transport, "__dict__")\n'),
    ("getattr _inner", 'getattr(transport, "_inner")\n'),
    ("getattr __globals__", 'getattr(make_data_transport, "__globals__")\n'),
    (
        "getattr __subclasses__",
        'getattr(QuoteRejected, "__subclasses__")\n',
    ),
)


def test_unmodified_alpaca_quotes_passes_boundary_checker() -> None:
    source = ALPACA_QUOTES.read_text(encoding="utf-8")
    assert not stocks_source_violations(source)


@pytest.mark.parametrize(("label", "injection"), _MUTATIONS)
def test_alpaca_quotes_mutations_are_flagged(label: str, injection: str) -> None:
    source = ALPACA_QUOTES.read_text(encoding="utf-8")
    mutated = source + "\n" + injection
    violations = stocks_source_violations(mutated)
    assert violations, f"{label} was not flagged"
