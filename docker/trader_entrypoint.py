"""Load the trader_app password from a Compose secret, then drop privileges.

The exporter still reads TRADER_APP_PASSWORD from the process environment.
The value is never taken from the container config, never printed, and is
set only after the secret file is read. PID 1 then becomes the unprivileged
trader user.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_SECRET_PATH = Path("/run/secrets/trader_app_password")
_UID = 10001
_GID = 10001


def _read_secret(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        sys.stderr.write("trader: password secret is missing or unreadable\n")
        raise SystemExit(1) from None
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n") or raw.endswith(b"\r"):
        raw = raw[:-1]
    if not raw:
        sys.stderr.write("trader: password secret is empty\n")
        raise SystemExit(1)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        sys.stderr.write("trader: password secret is not valid UTF-8\n")
        raise SystemExit(1) from None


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
    _drop_privileges()
    if len(sys.argv) < 2:
        sys.stderr.write("trader: missing command\n")
        raise SystemExit(1)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
