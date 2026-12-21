#!/bin/bash
# Start as root so 0600 Compose secret files can be read, copy the role
# passwords into a postgres-owned directory, then hand off to the official
# Postgres entrypoint. Secret values are never printed.
set -euo pipefail

if [ "$(id -u)" = "0" ]; then
  install -d -m 700 -o postgres -g postgres /run/pg-secrets
  for name in trader_owner_password trader_app_password mlflow_db_password; do
    src="/run/secrets/${name}"
    dest="/run/pg-secrets/${name}"
    if [ ! -r "$src" ]; then
      echo "postgres: secret ${name} is missing or unreadable" >&2
      exit 1
    fi
    umask 077
    cat "$src" >"$dest"
    chown postgres:postgres "$dest"
    chmod 400 "$dest"
  done
  exec docker-entrypoint.sh "$@"
fi

exec docker-entrypoint.sh "$@"
