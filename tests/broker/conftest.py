"""Offline broker tests: refuse real sockets and HTTP openers."""

from __future__ import annotations

import http.client
import socket
import sys
import urllib.request
from pathlib import Path

import pytest

_BROKER_TEST_DIR = str(Path(__file__).resolve().parent)
if _BROKER_TEST_DIR not in sys.path:
    sys.path.insert(0, _BROKER_TEST_DIR)


@pytest.fixture(autouse=True)
def _network_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("broker tests attempted network access")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", no_network)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", no_network)
