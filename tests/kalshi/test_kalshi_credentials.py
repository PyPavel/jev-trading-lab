"""Fail-closed Kalshi demo credential loading from files and secret redaction."""

from __future__ import annotations

import logging
import os
import signal
import traceback
from pathlib import Path

import pytest

from jev_trading_lab.kalshi.client import load_credentials


def _assert_secret_path_not_leaked(error: BaseException, path: Path) -> None:
    rendered = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )
    blob = " ".join((repr(error), str(error), rendered))
    assert error.__cause__ is None
    assert error.__context__ is None
    assert str(path) not in blob


def test_missing_key_id_fails_closed_naming_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rsa_private_pem: bytes
) -> None:
    private_path = tmp_path / "kalshi_demo_private_key"
    private_path.write_bytes(rsa_private_pem)
    private_path.chmod(0o600)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(private_path))
    with pytest.raises(ValueError, match="KALSHI_DEMO_KEY_ID") as caught:
        load_credentials()
    text = str(caught.value)
    assert "BEGIN" not in text
    assert rsa_private_pem.decode("utf-8") not in text


def test_missing_private_key_fails_closed_naming_variable(
    demo_key_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE") as caught:
        load_credentials()
    assert "kalshi-demo-test-key-id" not in str(caught.value)


def test_invalid_private_key_fails_closed_without_leaking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    private_path = tmp_path / "bad.key"
    sentinel = "NOT-A-REAL-KEY-MATERIAL-SENTINEL"
    private_path.write_text(sentinel, encoding="utf-8")
    private_path.chmod(0o600)
    key_id_path = tmp_path / "kalshi_demo_key_id"
    key_id_path.write_text("kid\n", encoding="utf-8")
    key_id_path.chmod(0o600)
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID_FILE", str(key_id_path))
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(private_path))
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE") as caught:
        load_credentials()
    assert sentinel not in str(caught.value)
    assert sentinel not in repr(caught.value)


def test_credentials_repr_and_logs_redact_secrets(
    demo_key_files: tuple[Path, Path],
    rsa_private_pem: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    credentials = load_credentials()
    rendered = repr(credentials) + str(credentials)
    pem_text = rsa_private_pem.decode("utf-8")
    assert "kalshi-demo-test-key-id" not in rendered
    assert pem_text not in rendered
    assert "BEGIN" not in rendered
    assert "<redacted>" in rendered
    logger = logging.getLogger("jev_trading_lab.kalshi")
    with caplog.at_level(logging.DEBUG, logger="jev_trading_lab.kalshi"):
        logger.debug("loaded credentials %s", credentials)
    joined = " ".join(record.getMessage() for record in caplog.records)
    assert pem_text not in joined
    assert "kalshi-demo-test-key-id" not in joined


def test_raw_env_alongside_file_vars_is_rejected(
    demo_key_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "env-should-not-win")
    with pytest.raises(ValueError, match="KALSHI_DEMO_KEY_ID_FILE") as caught:
        load_credentials()
    text = str(caught.value)
    assert "use KALSHI_DEMO_KEY_ID_FILE" in text
    assert "env-should-not-win" not in text
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY", "raw-private-should-not-win")
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE") as caught:
        load_credentials()
    text = str(caught.value)
    assert "use KALSHI_DEMO_PRIVATE_KEY_FILE" in text
    assert "raw-private-should-not-win" not in text


def test_world_readable_key_file_is_rejected(
    demo_key_files: tuple[Path, Path],
) -> None:
    _key_id_path, private_path = demo_key_files
    private_path.chmod(0o644)
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE"):
        load_credentials()


def test_symlink_key_file_is_rejected(
    demo_key_files: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key_id_path, private_path = demo_key_files
    link = tmp_path / "private_link"
    link.symlink_to(private_path)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(link))
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE"):
        load_credentials()


def test_hardlink_key_file_is_rejected(
    demo_key_files: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _key_id_path, private_path = demo_key_files
    hard = tmp_path / "private_hard"
    hard.hardlink_to(private_path)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(hard))
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE"):
        load_credentials()


@pytest.mark.parametrize("kind", ("symlink", "missing", "fifo"))
def test_secret_file_errors_clear_cause_context_and_path(
    demo_key_files: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    _key_id_path, private_path = demo_key_files
    if kind == "symlink":
        bad_path = tmp_path / "private_link"
        bad_path.symlink_to(private_path)
    elif kind == "missing":
        bad_path = tmp_path / "missing-private-key"
    else:
        bad_path = tmp_path / "private_fifo"
        os.mkfifo(bad_path, 0o600)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(bad_path))

    def _on_alarm(_signum: int, _frame: object) -> None:
        raise TimeoutError("FIFO secret open hung")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(2)
    try:
        with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY_FILE") as caught:
            load_credentials()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    _assert_secret_path_not_leaked(caught.value, bad_path)
