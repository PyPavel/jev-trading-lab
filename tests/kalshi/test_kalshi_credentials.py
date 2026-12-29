"""Fail-closed Kalshi demo credential loading and secret redaction."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from jev_trading_lab.kalshi.client import KalshiCredentials, load_credentials


def test_missing_key_id_fails_closed_naming_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rsa_private_pem: bytes
) -> None:
    private_path = tmp_path / "kalshi_demo_private_key"
    private_path.write_bytes(rsa_private_pem)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(private_path))
    with pytest.raises(ValueError, match="KALSHI_DEMO_KEY_ID") as caught:
        load_credentials()
    text = str(caught.value)
    assert "BEGIN" not in text
    assert rsa_private_pem.decode("utf-8") not in text


def test_missing_private_key_fails_closed_naming_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "visible-key-id")
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY_FILE", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    with pytest.raises(ValueError, match="KALSHI_DEMO_PRIVATE_KEY") as caught:
        load_credentials()
    assert "visible-key-id" not in str(caught.value)


def test_invalid_private_key_fails_closed_without_leaking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    private_path = tmp_path / "bad.key"
    sentinel = "NOT-A-REAL-KEY-MATERIAL-SENTINEL"
    private_path.write_text(sentinel, encoding="utf-8")
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "kid")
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


def test_file_path_is_preferred_over_env_value(
    demo_key_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID", "env-should-not-win")
    credentials = load_credentials()
    assert isinstance(credentials, KalshiCredentials)
    assert credentials.key_id == "kalshi-demo-test-key-id"
