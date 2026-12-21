"""Build the MLflow backend URI from a Compose secret, then drop privileges.

The database password is read from /run/secrets, stripped of a trailing
newline, URL-encoded, and placed only in this process environment. It is
never printed and never passed on the MLflow command line.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import quote

_SECRET_PATH = Path("/run/secrets/mlflow_db_password")
_UID = 10002
_GID = 10002


def _read_secret(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        sys.stderr.write("mlflow: password secret is missing or unreadable\n")
        raise SystemExit(1) from None
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n") or raw.endswith(b"\r"):
        raw = raw[:-1]
    if not raw:
        sys.stderr.write("mlflow: password secret is empty\n")
        raise SystemExit(1)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        sys.stderr.write("mlflow: password secret is not valid UTF-8\n")
        raise SystemExit(1) from None


def _drop_privileges() -> None:
    if os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(_GID)
    os.setuid(_UID)


def main() -> None:
    if os.environ.get("MLFLOW_BACKEND_STORE_URI"):
        sys.stderr.write(
            "mlflow: MLFLOW_BACKEND_STORE_URI must not be set "
            "in the container environment\n"
        )
        raise SystemExit(1)
    password = quote(_read_secret(_SECRET_PATH), safe="")
    os.environ["MLFLOW_BACKEND_STORE_URI"] = (
        f"postgresql+psycopg2://mlflow:{password}@postgres:5432/mlflow"
    )
    _drop_privileges()
    if len(sys.argv) < 2:
        sys.stderr.write("mlflow: missing command\n")
        raise SystemExit(1)
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
