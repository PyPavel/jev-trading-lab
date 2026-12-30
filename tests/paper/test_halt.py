"""HALT latch, resume, and HALT-file fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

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


def test_resume_keeps_halt_when_store_is_not_writable(tmp_path: Path) -> None:
    store = InMemoryHaltStore()
    halt_file = tmp_path / "PAPER_HALT"
    controller = PaperHaltController(store, halt_file=halt_file)
    controller.halt("operator stop", source="operator")
    store.fail_append = True
    with pytest.raises(Exception):
        controller.resume("operator resume")
    assert controller.is_halted() is True
    assert halt_file.is_file()
    assert store.load()[-1].action == "HALT"


def test_resume_without_active_halt_is_noop(tmp_path: Path) -> None:
    store = InMemoryHaltStore()
    controller = PaperHaltController(store, halt_file=tmp_path / "PAPER_HALT")
    result = controller.resume("operator resume")
    assert result is None
    assert store.load() == ()
    assert controller.is_halted() is False


def test_reconcile_halt_resume_requires_ack(tmp_path: Path) -> None:
    store = InMemoryHaltStore()
    controller = PaperHaltController(store, halt_file=tmp_path / "PAPER_HALT")
    controller.halt("reconcile_mismatch:AAPL", source="reconcile")
    with pytest.raises(Exception, match="ack-reconcile"):
        controller.resume("operator resume")
    assert controller.is_halted() is True
    controller.resume("operator resume", ack_reconcile=True)
    assert controller.is_halted() is False


def test_parallel_halt_resume_ends_consistent_with_latest_command(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    store = InMemoryHaltStore()
    halt_file = tmp_path / "PAPER_HALT"
    controller = PaperHaltController(store, halt_file=halt_file)

    def _step(index: int) -> None:
        if index % 2 == 0:
            controller.halt(f"halt-{index}", source="operator")
        else:
            controller.resume(f"resume-{index}")

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_step, range(200)))
    commands = store.load()
    assert commands
    latest = commands[-1]
    if latest.action == "HALT":
        assert controller.is_halted() is True
        assert halt_file.is_file()
    else:
        assert controller.is_halted() is False
        assert halt_file.exists() is False


def test_non_regular_halt_paths_count_as_halted(tmp_path: Path) -> None:
    import os
    import stat

    store = InMemoryHaltStore()
    cases = {
        "dangling": tmp_path / "dangling",
        "symlink": tmp_path / "symlink",
        "directory": tmp_path / "directory",
        "fifo": tmp_path / "fifo",
    }
    cases["dangling"].symlink_to(tmp_path / "missing-target")
    target = tmp_path / "real-halt"
    target.write_text("halt\n", encoding="utf-8")
    cases["symlink"].symlink_to(target)
    cases["directory"].mkdir()
    os.mkfifo(cases["fifo"])
    for path in cases.values():
        controller = PaperHaltController(store, halt_file=path)
        assert controller.is_halted() is True
        assert not stat.S_ISREG(path.lstat().st_mode)


def test_halt_tmp_symlink_and_hardlink_leave_target_untouched(tmp_path: Path) -> None:
    import os

    halt_file = tmp_path / "PAPER_HALT"
    victim = tmp_path / "victim"
    victim.write_text("keep-me\n", encoding="utf-8")
    tmp_link = tmp_path / "PAPER_HALT.tmp"
    tmp_link.symlink_to(victim)
    controller = PaperHaltController(InMemoryHaltStore(), halt_file=halt_file)
    controller.halt("operator stop", source="operator")
    assert victim.read_text(encoding="utf-8") == "keep-me\n"
    assert halt_file.is_file()
    assert not halt_file.is_symlink()

    halt_file.unlink()
    hard_target = tmp_path / "hard-victim"
    hard_target.write_text("hard-keep\n", encoding="utf-8")
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.link(hard_target, tmp_link)
    controller.halt("operator stop again", source="operator")
    assert hard_target.read_text(encoding="utf-8") == "hard-keep\n"
    assert halt_file.read_text(encoding="utf-8").startswith("operator stop again")
