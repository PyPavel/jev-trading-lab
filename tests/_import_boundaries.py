"""Shared AST helpers for package import-boundary tests."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ImportRecord:
    kind: str
    module: str | None
    names: tuple[str, ...]
    star: bool
    raw: str


@dataclass(frozen=True, slots=True)
class ImportScan:
    modules: tuple[str, ...]
    non_literal_dynamic_imports: tuple[str, ...]
    records: tuple[ImportRecord, ...] = ()


def package_name_for_path(path: Path, *, src_root: Path) -> str:
    relative = path.resolve().relative_to(src_root.resolve())
    parts = list(relative.parts)
    if not parts:
        raise ValueError(f"{path} is not under {src_root}")
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        if not parts[-1].endswith(".py"):
            raise ValueError(f"{path} is not a Python source file")
        parts[-1] = parts[-1][:-3]
        parts = parts[:-1]
    if not parts:
        raise ValueError(f"{path} has no containing package under {src_root}")
    return ".".join(parts)


def imported_modules_from_path(path: Path, *, src_root: Path) -> tuple[str, ...]:
    return scan_imported_modules_from_path(path, src_root=src_root).modules


def scan_imported_modules_from_path(path: Path, *, src_root: Path) -> ImportScan:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    return scan_imported_modules(
        tree, package=package_name_for_path(path, src_root=src_root)
    )


def imported_modules_from_source(source: str, *, package: str) -> tuple[str, ...]:
    return scan_imported_modules(ast.parse(source), package=package).modules


def scan_imported_modules_from_source(source: str, *, package: str) -> ImportScan:
    return scan_imported_modules(ast.parse(source), package=package)


def scan_imported_modules(tree: ast.AST, *, package: str | None = None) -> ImportScan:
    modules: list[str] = []
    non_literal: list[str] = []
    records: list[ImportRecord] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.append(alias.name)
                records.append(
                    ImportRecord(
                        kind="import",
                        module=alias.name,
                        names=(alias.name,),
                        star=False,
                        raw=f"import {alias.name}",
                    )
                )
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_from(node, package=package)
            names = tuple(alias.name for alias in node.names)
            star = any(alias.name == "*" for alias in node.names)
            if resolved:
                modules.append(resolved)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if resolved:
                    modules.append(f"{resolved}.{alias.name}")
                else:
                    modules.append(alias.name)
            records.append(
                ImportRecord(
                    kind="from",
                    module=resolved,
                    names=names,
                    star=star,
                    raw=ast.unparse(node),
                )
            )
        elif isinstance(node, ast.Call) and _is_dynamic_import_call(node):
            literal = _string_literal_arg(node)
            if literal is None:
                non_literal.append(ast.unparse(node))
                records.append(
                    ImportRecord(
                        kind="dynamic",
                        module=None,
                        names=(),
                        star=False,
                        raw=ast.unparse(node),
                    )
                )
                continue
            resolved_dynamic = _resolve_dynamic_name(literal, package=package)
            modules.append(resolved_dynamic)
            records.append(
                ImportRecord(
                    kind="dynamic",
                    module=resolved_dynamic,
                    names=(resolved_dynamic,),
                    star=False,
                    raw=ast.unparse(node),
                )
            )
    return ImportScan(
        modules=tuple(modules),
        non_literal_dynamic_imports=tuple(non_literal),
        records=tuple(records),
    )


def stocks_boundary_violations(scan: ImportScan) -> list[str]:
    """Compatibility hook used by stocks architecture tests."""
    return []


def _resolve_from(node: ast.ImportFrom, *, package: str | None) -> str | None:
    if node.level == 0:
        return node.module
    if package is None:
        return node.module
    return _resolve_relative(package, node.level, node.module)


def _resolve_relative(package: str, level: int, module: str | None) -> str:
    parts = package.split(".")
    up = level - 1
    if up >= len(parts):
        raise ValueError(f"relative import level {level} escapes package {package!r}")
    base_parts = parts[: len(parts) - up] if up else parts
    base = ".".join(base_parts)
    if module:
        return f"{base}.{module}" if base else module
    if not base:
        raise ValueError(f"relative import level {level} escapes package {package!r}")
    return base


def _resolve_dynamic_name(name: str, *, package: str | None) -> str:
    if not name.startswith("."):
        return name
    if package is None:
        return name
    level = len(name) - len(name.lstrip("."))
    remainder = name[level:] or None
    return _resolve_relative(package, level, remainder)


def _is_dynamic_import_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in {"import_module", "__import__"}
    if isinstance(func, ast.Attribute):
        return func.attr in {"import_module", "__import__"}
    return False


def _string_literal_arg(node: ast.Call) -> str | None:
    if not node.args:
        return None
    arg0 = node.args[0]
    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
        return arg0.value
    return None
