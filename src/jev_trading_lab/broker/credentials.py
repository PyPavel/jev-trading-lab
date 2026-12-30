"""Alpaca API credentials loaded from secret files or environment names."""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from jev_trading_lab.broker.http import BrokerConfigError

KEY_ID_ENV: Final[str] = "ALPACA_API_KEY_ID"
SECRET_ENV: Final[str] = "ALPACA_API_SECRET_KEY"
KEY_ID_FILE_ENV: Final[str] = "ALPACA_API_KEY_ID_FILE"
SECRET_FILE_ENV: Final[str] = "ALPACA_API_SECRET_KEY_FILE"
DEFAULT_KEY_ID_FILE: Final[str] = "/run/secrets/alpaca_api_key_id"
DEFAULT_SECRET_FILE: Final[str] = "/run/secrets/alpaca_api_secret_key"
MAX_SECRET_BYTES: Final[int] = 4096


@dataclass(frozen=True, slots=True)
class AlpacaCredentials:
    """API key id and secret. Values are omitted from ``repr``."""

    key_id: str = field(repr=False)
    secret_key: str = field(repr=False)

    def __post_init__(self) -> None:
        _validate_credential_value(self.key_id, variable=KEY_ID_ENV)
        _validate_credential_value(self.secret_key, variable=SECRET_ENV)


def _credential_error(variable: str, *, missing: bool = False) -> BrokerConfigError:
    if missing:
        return BrokerConfigError(f"{variable} is missing")
    return BrokerConfigError(f"{variable} is invalid")


def _credential_chars_ok(value: str) -> bool:
    if not value.isascii():
        return False
    return all(ord(ch) >= 32 and ord(ch) != 127 for ch in value)


def _validate_credential_value(value: object, *, variable: str) -> str:
    if type(value) is not str:
        raise _credential_error(variable)
    if value == "":
        raise _credential_error(variable, missing=True)
    if value != value.strip() or not _credential_chars_ok(value):
        raise _credential_error(variable)
    return value


def _read_secret_file(path: str, *, variable: str) -> str:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    open_failed = False
    descriptor = -1
    try:
        descriptor = os.open(path, flags)
    except OSError:
        open_failed = True
    if open_failed:
        raise _credential_error(variable)
    read_failed = False
    decode_failed = False
    raw = b""
    metadata: os.stat_result | None = None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_nlink != 1
            or metadata.st_size <= 0
            or metadata.st_size > MAX_SECRET_BYTES
        ):
            raise _credential_error(variable)
        current_flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
        fcntl.fcntl(descriptor, fcntl.F_SETFL, current_flags & ~os.O_NONBLOCK)
        raw = os.read(descriptor, MAX_SECRET_BYTES + 1)
    except BrokerConfigError:
        raise
    except OSError:
        read_failed = True
    finally:
        os.close(descriptor)
    if read_failed or metadata is None:
        raise _credential_error(variable)
    if len(raw) != metadata.st_size:
        raise _credential_error(variable)
    if raw.endswith(b"\n"):
        raw = raw[:-1]
        if raw.endswith(b"\r"):
            raw = raw[:-1]
    if not raw or b"\n" in raw or b"\r" in raw or b"\x00" in raw:
        raise _credential_error(variable)
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        decode_failed = True
        value = ""
    if decode_failed:
        raise _credential_error(variable)
    return _validate_credential_value(value, variable=variable)


def _path_exists(path: str) -> bool:
    try:
        os.lstat(path)
    except OSError:
        return False
    return True


def _load_one_secret(
    *,
    file_variable: str,
    value_variable: str,
    default_path: str,
    environ: Mapping[str, str],
) -> str:
    file_override = environ.get(file_variable)
    if file_override is not None:
        if type(file_override) is not str or file_override.strip() == "":
            raise _credential_error(file_variable)
        return _read_secret_file(file_override, variable=file_variable)
    if _path_exists(default_path):
        return _read_secret_file(default_path, variable=file_variable)
    raw = environ.get(value_variable)
    if raw is None or raw == "":
        raise _credential_error(value_variable, missing=True)
    return _validate_credential_value(raw, variable=value_variable)


def load_alpaca_credentials(
    environ: Mapping[str, str] | None = None,
) -> AlpacaCredentials:
    """Load paper credentials from Docker secret files, then env names.

    Errors name the variable only. Secret values and file contents never appear.
    """
    source = os.environ if environ is None else environ
    key_id = _load_one_secret(
        file_variable=KEY_ID_FILE_ENV,
        value_variable=KEY_ID_ENV,
        default_path=DEFAULT_KEY_ID_FILE,
        environ=source,
    )
    secret = _load_one_secret(
        file_variable=SECRET_FILE_ENV,
        value_variable=SECRET_ENV,
        default_path=DEFAULT_SECRET_FILE,
        environ=source,
    )
    return AlpacaCredentials(key_id=key_id, secret_key=secret)
