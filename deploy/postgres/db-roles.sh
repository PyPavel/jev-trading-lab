#!/bin/bash
# One-shot, idempotent. Runs on every `docker compose up` after postgres is
# healthy, including when the data volume already exists (init does not re-run).
# Connects as the postgres superuser.
# Creates grafana_ro LOGIN if missing, then always sets its password from
# GRAFANA_RO_PASSWORD so a rotation does not need a new volume.
# Revokes CONNECT on database trader from grafana_ro and PUBLIC, and grants it
# to the only non-superuser roles that connect to trader: trader_owner
# (migrations) and trader_app (exporter and verify). The superuser bypasses
# CONNECT. On database mlflow, CONNECT is revoked from PUBLIC and granted to
# mlflow and grafana_ro.
# Every up also sets grafana_ro default_transaction_read_only and
# statement_timeout. The role is created without a password (\gexec); the
# password is applied only by ALTER ROLE. psql does not substitute :'var'
# inside DO $$ blocks, so the password is never placed there.
# The password is never printed, never placed on the psql command line, and
# never echoed (no ECHO, -a, or -e). \getenv substitutes it inside psql.
# log_statement is none for this session so the server log cannot capture
# ALTER ROLE ... PASSWORD. password_encryption is scram-sha-256.
set -Eeuo pipefail

for var in POSTGRES_SUPERUSER_PASSWORD GRAFANA_RO_PASSWORD; do
  if [ -z "${!var:-}" ]; then
    echo "db-roles: required variable $var is not set" >&2
    exit 1
  fi
done

export PGHOST="${PGHOST:-postgres}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"
export PGDATABASE="${PGDATABASE:-postgres}"
export PGSSLMODE="${PGSSLMODE:-disable}"
export PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD"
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
GRANT CONNECT ON DATABASE mlflow TO mlflow, grafana_ro;
COMMIT;
SQL

echo "db-roles: grafana_ro ensured, CONNECT locked on trader and mlflow"
