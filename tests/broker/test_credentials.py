from __future__ import annotations

import logging
import os
import signal
import traceback
from pathlib import Path

import pytest
from broker_helpers import TEST_CREDENTIALS, ScriptedTransport, json_response

from jev_trading_lab.broker.alpaca_paper import (
    KEY_ID_ENV,
    KEY_ID_FILE_ENV,
    SECRET_ENV,
    SECRET_FILE_ENV,
    AlpacaCredentials,
    AlpacaPaperAdapter,
    load_alpaca_credentials,
)
from jev_trading_lab.broker.credentials import (
    AlpacaCredentials as CredentialsModuleCredentials,
)
from jev_trading_lab.broker.credentials import (
    load_alpaca_credentials as load_credentials_from_module,
)
from jev_trading_lab.broker.http import BrokerConfigError

SECRET_VALUE = "super-secret-key-do-not-leak"
KEY_VALUE = "visible-looking-key-id-do-not-leak"


def test_credentials_are_reexported_from_alpaca_paper() -> None:
    assert AlpacaCredentials is CredentialsModuleCredentials
    assert load_alpaca_credentials is load_credentials_from_module


def _assert_secret_path_not_leaked(error: BaseException, path: Path) -> None:
    rendered = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )
    blob = " ".join((repr(error), str(error), rendered))
    assert error.__cause__ is None
    assert error.__context__ is None
    assert str(path) not in blob


def _write_secret(path: Path, value: str, mode: int = 0o600) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(mode)
    return path


def test_missing_keys_fail_closed_and_name_the_variable() -> None:
    with pytest.raises(BrokerConfigError, match=KEY_ID_ENV) as missing:
        load_alpaca_credentials({})
    assert SECRET_VALUE not in str(missing.value)
    assert KEY_VALUE not in str(missing.value)


def test_secret_file_preferred_over_env(tmp_path: Path) -> None:
    key_file = _write_secret(tmp_path / "key", KEY_VALUE)
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)
    creds = load_alpaca_credentials(
        {
            KEY_ID_FILE_ENV: str(key_file),
            SECRET_FILE_ENV: str(secret_file),
            KEY_ID_ENV: "env-key-should-not-win",
            SECRET_ENV: "env-secret-should-not-win",
        }
    )
    assert creds.key_id == KEY_VALUE
    assert creds.secret_key == SECRET_VALUE
    rendered = repr(creds) + repr(
        AlpacaPaperAdapter(
            transport=ScriptedTransport([]),
            credentials=creds,
        )
    )
    assert KEY_VALUE not in rendered
    assert SECRET_VALUE not in rendered


@pytest.mark.parametrize("mode", (0o644, 0o640, 0o660))
def test_group_or_other_readable_secret_file_is_rejected(
    tmp_path: Path, mode: int
) -> None:
    key_file = _write_secret(tmp_path / "key", KEY_VALUE, mode=mode)
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)
    with pytest.raises(BrokerConfigError, match=KEY_ID_FILE_ENV) as error:
        load_alpaca_credentials(
            {
                KEY_ID_FILE_ENV: str(key_file),
                SECRET_FILE_ENV: str(secret_file),
            }
        )
    assert KEY_VALUE not in str(error.value)
    assert str(key_file) not in str(error.value)


def test_symlink_secret_file_is_rejected(tmp_path: Path) -> None:
    real = _write_secret(tmp_path / "real", KEY_VALUE)
    link = tmp_path / "link"
    link.symlink_to(real)
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)
    with pytest.raises(BrokerConfigError, match=KEY_ID_FILE_ENV) as error:
        load_alpaca_credentials(
            {
                KEY_ID_FILE_ENV: str(link),
                SECRET_FILE_ENV: str(secret_file),
            }
        )
    assert KEY_VALUE not in str(error.value)


def test_hardlink_secret_file_is_rejected(tmp_path: Path) -> None:
    real = _write_secret(tmp_path / "real", KEY_VALUE)
    linked = tmp_path / "linked"
    os.link(real, linked)
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)
    with pytest.raises(BrokerConfigError, match=KEY_ID_FILE_ENV):
        load_alpaca_credentials(
            {
                KEY_ID_FILE_ENV: str(linked),
                SECRET_FILE_ENV: str(secret_file),
            }
        )


def test_fifo_secret_file_fails_immediately_without_writer(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)

    def _on_alarm(_signum: int, _frame: object) -> None:
        raise TimeoutError("FIFO secret open hung")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(2)
    try:
        with pytest.raises(BrokerConfigError, match=KEY_ID_FILE_ENV) as error:
            load_alpaca_credentials(
                {
                    KEY_ID_FILE_ENV: str(fifo),
                    SECRET_FILE_ENV: str(secret_file),
                }
            )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert SECRET_VALUE not in str(error.value)
    assert str(fifo) not in str(error.value)


@pytest.mark.parametrize("kind", ("symlink", "missing", "fifo"))
def test_secret_file_errors_clear_cause_context_and_path(
    tmp_path: Path, kind: str
) -> None:
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)
    if kind == "symlink":
        real = _write_secret(tmp_path / "real", KEY_VALUE)
        bad_path = tmp_path / "link"
        bad_path.symlink_to(real)
    elif kind == "missing":
        bad_path = tmp_path / "missing-secret-file"
    else:
        bad_path = tmp_path / "fifo"
        os.mkfifo(bad_path, 0o600)

    def _on_alarm(_signum: int, _frame: object) -> None:
        raise TimeoutError("FIFO secret open hung")

    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(2)
    try:
        with pytest.raises(BrokerConfigError, match=KEY_ID_FILE_ENV) as error:
            load_alpaca_credentials(
                {
                    KEY_ID_FILE_ENV: str(bad_path),
                    SECRET_FILE_ENV: str(secret_file),
                }
            )
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    _assert_secret_path_not_leaked(error.value, bad_path)


def test_wrong_owner_secret_file_is_rejected_when_feasible(tmp_path: Path) -> None:
    if os.geteuid() != 0:
        pytest.skip("changing file owner requires root")
    key_file = _write_secret(tmp_path / "key", KEY_VALUE)
    secret_file = _write_secret(tmp_path / "secret", SECRET_VALUE)
    os.chown(key_file, 1, -1)
    with pytest.raises(BrokerConfigError, match=KEY_ID_FILE_ENV):
        load_alpaca_credentials(
            {
                KEY_ID_FILE_ENV: str(key_file),
                SECRET_FILE_ENV: str(secret_file),
            }
        )


@pytest.mark.parametrize(
    ("key_id", "secret", "variable"),
    (
        ("good-key", "bad\r\nsecret", SECRET_ENV),
        ("bad\nkey", "good-secret", KEY_ID_ENV),
        ("good-key", "sécret", SECRET_ENV),
        ("kéy", "good-secret", KEY_ID_ENV),
        ("good-key", "bad\x00secret", SECRET_ENV),
    ),
)
def test_control_or_non_ascii_credentials_name_the_bad_field(
    key_id: str, secret: str, variable: str
) -> None:
    with pytest.raises(BrokerConfigError, match=variable) as error:
        AlpacaCredentials(key_id=key_id, secret_key=secret)
    assert key_id not in str(error.value)
    assert secret not in str(error.value)
    with pytest.raises(BrokerConfigError, match=variable) as loaded:
        load_alpaca_credentials({KEY_ID_ENV: key_id, SECRET_ENV: secret})
    assert key_id not in str(loaded.value)
    assert secret not in str(loaded.value)


def test_keys_never_appear_in_logs_repr_or_exceptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    creds = AlpacaCredentials(key_id=KEY_VALUE, secret_key=SECRET_VALUE)
    transport = ScriptedTransport(
        [json_response(401, {"message": f"bad key {SECRET_VALUE}"})]
    )
    adapter = AlpacaPaperAdapter(transport=transport, credentials=creds)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(Exception) as error:
            adapter.get_account()
    blob = " ".join(
        [
            repr(creds),
            repr(adapter),
            str(error.value),
            repr(error.value),
            caplog.text,
        ]
    )
    assert KEY_VALUE not in blob
    assert SECRET_VALUE not in blob
    assert TEST_CREDENTIALS.key_id not in repr(adapter)
