"""Strict broker JSON loader lives outside the paper order adapter."""

from __future__ import annotations

from decimal import Decimal

import pytest

from jev_trading_lab.broker.alpaca_paper import (
    load_broker_json as paper_load_broker_json,
)
from jev_trading_lab.broker.http import BrokerProtocolError
from jev_trading_lab.broker.jsonio import load_broker_json


def test_load_broker_json_is_reexported_from_alpaca_paper() -> None:
    assert paper_load_broker_json is load_broker_json


def test_load_broker_json_rejects_duplicate_keys() -> None:
    with pytest.raises(BrokerProtocolError, match="duplicate"):
        load_broker_json(b'{"a": 1, "a": 2}')


def test_load_broker_json_rejects_nan_and_infinity() -> None:
    with pytest.raises(BrokerProtocolError, match="constant"):
        load_broker_json(b'{"px": NaN}')
    with pytest.raises(BrokerProtocolError, match="constant"):
        load_broker_json(b'{"px": Infinity}')


def test_load_broker_json_parse_float_decimal() -> None:
    payload = load_broker_json(b'{"px": 1.25}', parse_float=Decimal)
    assert isinstance(payload, dict)
    assert payload["px"] == Decimal("1.25")
    assert type(payload["px"]) is Decimal
