"""Offline Kalshi tests: generated throwaway keys and a network guard."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "kalshi"
TEST_KEY_ID = "kalshi-demo-test-key-id"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Kalshi tests attempted network access")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    try:
        import urllib.request

        monkeypatch.setattr(urllib.request, "urlopen", no_network)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", no_network)
    except ImportError:  # pragma: no cover
        pass


@pytest.fixture
def rsa_private_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )


@pytest.fixture
def demo_key_files(
    tmp_path: Path, rsa_private_pem: bytes, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, Path]]:
    key_id_path = tmp_path / "kalshi_demo_key_id"
    private_path = tmp_path / "kalshi_demo_private_key"
    key_id_path.write_text(TEST_KEY_ID + "\n", encoding="utf-8")
    private_path.write_bytes(rsa_private_pem)
    key_id_path.chmod(0o600)
    private_path.chmod(0o600)
    monkeypatch.setenv("KALSHI_DEMO_KEY_ID_FILE", str(key_id_path))
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_FILE", str(private_path))
    monkeypatch.delenv("KALSHI_DEMO_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_DEMO_PRIVATE_KEY", raising=False)
    yield key_id_path, private_path
