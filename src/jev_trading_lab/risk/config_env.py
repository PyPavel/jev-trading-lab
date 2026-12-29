"""Strict environment parsing for deterministic risk cutoffs."""

from __future__ import annotations

import os
from typing import Final

MAX_QUOTE_AGE_ENV: Final[str] = "JEV_MAX_QUOTE_AGE_S"
DEFAULT_MAX_QUOTE_AGE_S: Final[int] = 60
_MAX_QUOTE_AGE_S: Final[int] = 9_223_372_036_854


def read_max_quote_age_s(environ: dict[str, str] | None = None) -> int:
    """Return ``JEV_MAX_QUOTE_AGE_S`` as a strict positive ``int``.

    Unset uses the default of ``60``. Empty, non-integer, zero, negative, and
    float values raise ``ValueError`` naming the variable without echoing it.
    """
    source = os.environ if environ is None else environ
    if MAX_QUOTE_AGE_ENV not in source:
        return DEFAULT_MAX_QUOTE_AGE_S
    raw = source[MAX_QUOTE_AGE_ENV]
    if type(raw) is not str or raw == "" or raw != raw.strip():
        raise ValueError(f"{MAX_QUOTE_AGE_ENV} is invalid")
    if raw[0] == "+" or raw[0] == "-" or not raw.isascii() or not raw.isdigit():
        raise ValueError(f"{MAX_QUOTE_AGE_ENV} is invalid")
    if len(raw) > 1 and raw[0] == "0":
        raise ValueError(f"{MAX_QUOTE_AGE_ENV} is invalid")
    value = int(raw)
    if value <= 0 or value > _MAX_QUOTE_AGE_S:
        raise ValueError(f"{MAX_QUOTE_AGE_ENV} is invalid")
    return value
