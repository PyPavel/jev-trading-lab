"""Prepare Compose secrets and paper state, then drop privileges.

The exporter still reads TRADER_APP_PASSWORD from the process environment.
Paper trading reads secrets only from files. Bind-mounted secret files keep
the host uid, so this entrypoint copies them onto a tmpfs owned by uid 10001
with mode 0600 and points ``*_FILE`` at the copies. Secret values are never
printed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_SECRET_PATH = Path("/run/secrets/trader_app_password")
_UID = 10001
_GID = 10001
_PAPER_STATE = Path("/var/lib/jev-trading-lab")
_SECRET_COPY_DIR = Path("/run/jev-secrets")
_PAPER_SECRET_ENVS = (
    ("TRADER_APP_PASSWORD_FILE", _SECRET_PATH),
    ("ALPACA_API_KEY_ID_FILE", Path("/run/secrets/alpaca_api_key_id")),
    ("ALPACA_API_SECRET_KEY_FILE", Path("/run/secrets/alpaca_api_secret_key")),
)


def _read_secret(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        sys.stderr.write("trader: password secret is missing or unreadable\n")
        raise SystemExit(1) from None
    raw = raw.replace(b"\r", b"").replace(b"\n", b"")
    if not raw:
        sys.stderr.write("trader: password secret is empty\n")
        raise SystemExit(1)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        sys.stderr.write("trader: password secret is not valid UTF-8\n")
        raise SystemExit(1) from None


def _copy_secret(source: Path, destination: Path) -> None:
    raw = source.read_bytes()
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = os.open(destination, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        view = memoryview(raw)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("secret copy made no progress")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.chown(destination, _UID, _GID)


def _prepare_paper_runtime() -> None:
    if _PAPER_STATE.exists() or os.environ.get("JEV_PAPER_HALT_FILE"):
        _PAPER_STATE.mkdir(parents=True, exist_ok=True)
        os.chown(_PAPER_STATE, _UID, _GID)
        os.chmod(_PAPER_STATE, 0o750)
        for child in _PAPER_STATE.iterdir():
            os.chown(child, _UID, _GID)
    copies_needed = False
    for env_name, default_path in _PAPER_SECRET_ENVS:
        source = Path(os.environ.get(env_name, str(default_path)))
        if source.is_file():
            copies_needed = True
            break
    if not copies_needed:
        return
    _SECRET_COPY_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(_SECRET_COPY_DIR, _UID, _GID)
    os.chmod(_SECRET_COPY_DIR, 0o700)
    for env_name, default_path in _PAPER_SECRET_ENVS:
        source = Path(os.environ.get(env_name, str(default_path)))
        if not source.is_file():
            continue
        destination = _SECRET_COPY_DIR / source.name
        _copy_secret(source, destination)
        os.environ[env_name] = str(destination)


def _drop_privileges() -> None:
    if os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(_GID)
    os.setuid(_UID)


def main() -> None:
    if os.environ.get("TRADER_APP_PASSWORD"):
        sys.stderr.write(
            "trader: TRADER_APP_PASSWORD must not be set in the container environment\n"
        )
        raise SystemExit(1)
    os.environ["TRADER_APP_PASSWORD"] = _read_secret(_SECRET_PATH)
    if os.geteuid() == 0:
        _prepare_paper_runtime()
    _drop_privileges()
    if len(sys.argv) < 2:
        sys.stderr.write("trader: missing command\n")
        raise SystemExit(1)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
