"""Strict JSON decoding for broker and market-data payloads."""

from __future__ import annotations

import json
from collections.abc import Callable

from jev_trading_lab.broker.http import BrokerProtocolError


def _reject_json_constant(token: str) -> object:
    raise BrokerProtocolError("broker JSON constant is forbidden")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BrokerProtocolError("broker JSON contains a duplicate key")
        result[key] = value
    return result


def load_broker_json(
    raw: bytes,
    *,
    parse_float: Callable[[str], object] | None = None,
) -> object:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BrokerProtocolError("broker response is not UTF-8") from error
    try:
        if parse_float is None:
            return json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_keys,
            )
        return json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=parse_float,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except BrokerProtocolError:
        raise
    except json.JSONDecodeError as error:
        raise BrokerProtocolError("broker response is not valid JSON") from error
