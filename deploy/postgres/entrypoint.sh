#!/bin/bash
# Start as root so 0600 Compose secret files can be read, copy the role
# passwords into a postgres-owned directory, then hand off to the official
# Postgres entrypoint. Secret values are never printed.
set -euo pipefail

require_secret() {
  local src="$1"
  local pw=""
  if [ ! -r "$src" ]; then
    echo "postgres: secret ${src} is missing or unreadable" >&2
    exit 1
  fi
  pw="$(tr -d '\r\n' <"$src")"
  if [ -z "$pw" ]; then
    echo "postgres: secret ${src} is empty" >&2
    exit 1
  fi
}

if [ "$(id -u)" = "0" ]; then
  install -d -m 700 -o postgres -g postgres /run/pg-secrets
  for name in postgres_password trader_owner_password trader_app_password mlflow_db_password; do
    src="/run/secrets/${name}"
    dest="/run/pg-secrets/${name}"
    require_secret "$src"
    install -m 400 -o postgres -g postgres "$src" "$dest"
  done
  exec docker-entrypoint.sh "$@"
fi

exec docker-entrypoint.sh "$@"
