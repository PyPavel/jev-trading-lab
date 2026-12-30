"""Two paper-loop instances: exactly one holds the Postgres advisory lock."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from jev_trading_lab.paper.lock import PaperLoopLock, PaperLoopLockError

DSN = os.environ.get("TRADER_PG_DSN")


def _target(database: str) -> str:
    assert DSN is not None
    head, _slash, _database = DSN.rpartition("/")
    return f"{head}/{database}"


def _psql(database: str, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["psql", _target(database), "-v", "ON_ERROR_STOP=1", "-tAc", sql],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def database() -> str:
    if not DSN:
        pytest.skip("TRADER_PG_DSN is not set")
    name = "paper_loop_lock"
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    created = _psql("postgres", f"CREATE DATABASE {name}")
    assert created.returncode == 0, created.stderr
    yield name
    _psql("postgres", f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest.mark.skipif(not DSN, reason="TRADER_PG_DSN is not set")
def test_second_paper_loop_instance_exits_when_lock_held(database: str) -> None:
    dsn = _target(database)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys, time\n"
                "from jev_trading_lab.paper.lock import PaperLoopLock\n"
                "lock = PaperLoopLock(sys.argv[1])\n"
                "lock.acquire()\n"
                "print('held', flush=True)\n"
                "time.sleep(30)\n"
            ),
            dsn,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline()
        assert line.strip() == "held", holder.stderr.read() if holder.stderr else ""
        second = PaperLoopLock(dsn)
        with pytest.raises(PaperLoopLockError, match="already running"):
            second.acquire()
    finally:
        holder.terminate()
        holder.wait(timeout=10)
    second = PaperLoopLock(dsn)
    second.acquire()
    second.release()
