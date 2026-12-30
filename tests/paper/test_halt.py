"""HALT latch, resume, and HALT-file fallback."""

from __future__ import annotations

from pathlib import Path

from jev_trading_lab.paper.halt import InMemoryHaltStore, PaperHaltController


def test_operator_halt_and_resume(tmp_path: Path) -> None:
    halt_file = tmp_path / "PAPER_HALT"
    controller = PaperHaltController(InMemoryHaltStore(), halt_file=halt_file)
    assert controller.is_halted() is False
    controller.halt("operator stop", source="operator")
    assert controller.is_halted() is True
    assert controller.entries_blocked() is True
    assert halt_file.is_file()
    restarted = PaperHaltController(controller._store, halt_file=halt_file)
    assert restarted.is_halted() is True
    controller.resume("operator resume")
    assert controller.is_halted() is False
    assert halt_file.exists() is False


def test_halt_file_fallback_when_store_write_fails(tmp_path: Path) -> None:
    store = InMemoryHaltStore()
    store.fail_append = True
    halt_file = tmp_path / "PAPER_HALT"
    controller = PaperHaltController(store, halt_file=halt_file)
    controller.halt("store down", source="operator")
    assert halt_file.is_file()
    assert controller.is_halted() is True


def test_store_load_failure_fails_closed(tmp_path: Path) -> None:
    store = InMemoryHaltStore()
    store.fail_load = True
    controller = PaperHaltController(store, halt_file=tmp_path / "PAPER_HALT")
    assert controller.is_halted() is True
