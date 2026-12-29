from __future__ import annotations

from pathlib import Path

from tests._import_boundaries import ImportScan, scan_imported_modules_from_path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src/jev_trading_lab"
SRC_ROOT = ROOT / "src"


def _scan(path: Path) -> ImportScan:
    return scan_imported_modules_from_path(path, src_root=SRC_ROOT)


def test_llm_and_risk_do_not_import_broker() -> None:
    for package in ("llm", "risk"):
        for path in sorted((SRC / package).rglob("*.py")):
            scan = _scan(path)
            assert not scan.non_literal_dynamic_imports, (
                f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
                f"{scan.non_literal_dynamic_imports}"
            )
            for module in scan.modules:
                assert "broker" not in module.split("."), (
                    f"{path.relative_to(ROOT)} imports {module}"
                )
                assert "alpaca" not in module.casefold()


def test_broker_does_not_import_llm() -> None:
    for path in sorted((SRC / "broker").rglob("*.py")):
        scan = _scan(path)
        assert not scan.non_literal_dynamic_imports, (
            f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
            f"{scan.non_literal_dynamic_imports}"
        )
        for module in scan.modules:
            segments = module.split(".")
            assert "llm" not in segments, f"{path.name} imports {module}"
            assert not module.startswith("jev_trading_lab.llm")


def test_broker_does_not_import_kalshi() -> None:
    for path in sorted((SRC / "broker").rglob("*.py")):
        scan = _scan(path)
        assert not scan.non_literal_dynamic_imports, (
            f"{path.relative_to(ROOT)} uses non-literal dynamic import: "
            f"{scan.non_literal_dynamic_imports}"
        )
        for module in scan.modules:
            segments = module.split(".")
            assert "kalshi" not in segments, f"{path.name} imports {module}"
            assert not module.startswith("jev_trading_lab.kalshi")
