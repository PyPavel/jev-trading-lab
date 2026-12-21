#!/bin/bash
# Runs once, on first start of an EMPTY data volume (docker-entrypoint-initdb.d).
# Creates ONLY: roles trader_owner (migration/owner), trader_app (application) and
# mlflow, and databases trader (owned by trader_owner) and mlflow (owned by mlflow).
# It deliberately contains NO GRANT/REVOKE/ALTER DEFAULT PRIVILEGES on trader objects:
# every trader grant lives in the migrations (PR #5), the single source of truth.
# grafana_ro and the CONNECT lockdowns live in deploy/postgres/db-roles.sh, which
# compose runs on every up (this init script does not see existing volumes).
# Passwords are read from Compose secret files (copied to /run/pg-secrets by the
# postgres entrypoint) and passed to psql via \getenv, so they are never on a
# command line, in this file, or echoed. Statement logging is disabled for the
# session and the error-statement log is silenced so a failure cannot dump a
# CREATE ROLE ... PASSWORD statement into the logs.
set -Eeuo pipefail

read_secret() {
  local path="$1"
  local value=""
  if [ ! -r "$path" ]; then
    echo "init: secret file is missing or unreadable" >&2
    exit 1
  fi
  value="$(tr -d '\r\n' <"$path")"
  if [ -z "$value" ]; then
    echo "init: secret file is empty" >&2
    exit 1
  fi
  printf '%s' "$value"
}

TRADER_OWNER_PASSWORD="$(read_secret /run/pg-secrets/trader_owner_password)" || exit 1
TRADER_APP_PASSWORD="$(read_secret /run/pg-secrets/trader_app_password)" || exit 1
MLFLOW_DB_PASSWORD="$(read_secret /run/pg-secrets/mlflow_db_password)" || exit 1
export TRADER_OWNER_PASSWORD TRADER_APP_PASSWORD MLFLOW_DB_PASSWORD

psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET password_encryption = 'scram-sha-256';

\getenv owner_pw TRADER_OWNER_PASSWORD
\getenv app_pw TRADER_APP_PASSWORD
\getenv mlflow_pw MLFLOW_DB_PASSWORD

-- Migration/owner role: owns the trader database. Use for migrations only.
CREATE ROLE trader_owner LOGIN PASSWORD :'owner_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- Application role: no privileges on trader objects until the migrations grant them.
CREATE ROLE trader_app LOGIN PASSWORD :'app_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- MLflow's own role (not trader permissions).
CREATE ROLE mlflow LOGIN PASSWORD :'mlflow_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

CREATE DATABASE trader OWNER trader_owner;
CREATE DATABASE mlflow OWNER mlflow;
SQL

unset TRADER_OWNER_PASSWORD TRADER_APP_PASSWORD MLFLOW_DB_PASSWORD

echo "init: roles trader_owner, trader_app, mlflow and databases trader, mlflow created"
