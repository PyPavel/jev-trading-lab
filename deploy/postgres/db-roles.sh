#!/bin/bash
# One-shot, idempotent. Runs on every `docker compose up` after postgres is
# healthy, including when the data volume already exists (init does not re-run).
# Connects as the postgres superuser using /run/secrets/postgres_password.
# Creates grafana_ro LOGIN if missing, then always sets its password from
# /run/secrets/grafana_ro_password so a rotation does not need a new volume.
# Revokes CONNECT on database trader from grafana_ro and PUBLIC, and grants it
# to the only non-superuser roles that connect to trader: trader_owner
# (migrations) and trader_app (exporter and verify). The superuser bypasses
# CONNECT. On database mlflow, CONNECT and TEMP are revoked from PUBLIC (and
# TEMP from grafana_ro), and CONNECT is granted to mlflow and grafana_ro.
# Every up also sets grafana_ro default_transaction_read_only and
# statement_timeout. The role is created without a password (\gexec); the
# password is applied only by ALTER ROLE. psql does not substitute :'var'
# inside DO $$ blocks, so the password is never placed there.
# Passwords come from Compose secret files (never compose env vars, never on
# the psql command line, never printed, and never echoed — no ECHO, -a, or -e).
# \getenv substitutes the password inside psql. log_statement is none for this
# session so the server log cannot capture ALTER ROLE ... PASSWORD.
# password_encryption is scram-sha-256.
set -Eeuo pipefail

read_secret() {
  local path="$1"
  local value=""
  if [ ! -r "$path" ]; then
    echo "db-roles: secret ${path} is missing or unreadable" >&2
    exit 1
  fi
  value="$(tr -d '\r\n' <"$path")"
  if [ -z "$value" ]; then
    echo "db-roles: secret ${path} is empty" >&2
    exit 1
  fi
  printf '%s' "$value"
}

PGPASSWORD="$(read_secret /run/secrets/postgres_password)" || exit 1
GRAFANA_RO_PASSWORD="$(read_secret /run/secrets/grafana_ro_password)" || exit 1

export PGHOST="${PGHOST:-postgres}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"
export PGDATABASE="${PGDATABASE:-postgres}"
export PGSSLMODE="${PGSSLMODE:-disable}"
export PGPASSWORD GRAFANA_RO_PASSWORD
export PSQL_HISTORY=/dev/null

psql -X -q -w -v ON_ERROR_STOP=1 <<'SQL'
SET password_encryption = 'scram-sha-256';
SET log_statement = 'none';
SET log_min_error_statement = 'panic';

\getenv grafana_ro_pw GRAFANA_RO_PASSWORD

BEGIN;
SELECT 'CREATE ROLE grafana_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro')
\gexec
ALTER ROLE grafana_ro PASSWORD :'grafana_ro_pw';
ALTER ROLE grafana_ro SET default_transaction_read_only = on;
ALTER ROLE grafana_ro SET statement_timeout = '30s';
REVOKE CONNECT ON DATABASE trader FROM grafana_ro, PUBLIC;
GRANT CONNECT ON DATABASE trader TO trader_owner, trader_app;
REVOKE CONNECT ON DATABASE mlflow FROM PUBLIC;
REVOKE TEMP ON DATABASE mlflow FROM PUBLIC;
REVOKE TEMP ON DATABASE mlflow FROM grafana_ro;
GRANT CONNECT ON DATABASE mlflow TO mlflow, grafana_ro;
COMMIT;
SQL

unset PGPASSWORD GRAFANA_RO_PASSWORD

echo "db-roles: grafana_ro ensured, CONNECT locked on trader and mlflow"
