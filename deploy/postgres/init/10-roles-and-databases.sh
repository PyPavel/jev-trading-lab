#!/bin/bash
# Runs once, on first start of an EMPTY data volume (docker-entrypoint-initdb.d).
# Creates ONLY: roles trader_owner (migration/owner), trader_app (application),
# mlflow, and grafana_ro (Grafana read-only), and databases trader (owned by
# trader_owner) and mlflow (owned by mlflow).
# It deliberately contains NO GRANT/REVOKE/ALTER DEFAULT PRIVILEGES on trader
# tables, sequences, or functions: every trader object grant lives in the
# migrations (PR #5), the single source of truth. It does revoke CONNECT on
# database trader from PUBLIC and grants it to trader_owner and trader_app, so
# grafana_ro cannot connect to trader. grafana_ro gets no mlflow privileges
# here; deploy/postgres/mlflow-grants.sh grants those after MLflow creates the
# tables.
# Passwords come from the container environment via \getenv, so they are never
# on a command line, in this file, or echoed. Statement logging is disabled for
# the session and the error-statement log is silenced so a failure cannot dump
# a CREATE ROLE ... PASSWORD statement into the logs.
set -Eeuo pipefail

for var in TRADER_OWNER_PASSWORD TRADER_APP_PASSWORD MLFLOW_DB_PASSWORD GRAFANA_RO_PASSWORD; do
  if [ -z "${!var:-}" ]; then
    echo "init: required variable $var is not set" >&2
    exit 1
  fi
done

psql -X -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET password_encryption = 'scram-sha-256';

\getenv owner_pw TRADER_OWNER_PASSWORD
\getenv app_pw TRADER_APP_PASSWORD
\getenv mlflow_pw MLFLOW_DB_PASSWORD
\getenv grafana_ro_pw GRAFANA_RO_PASSWORD

-- Migration/owner role: owns the trader database. Use for migrations only.
CREATE ROLE trader_owner LOGIN PASSWORD :'owner_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- Application role: no privileges on trader objects until the migrations grant them.
CREATE ROLE trader_app LOGIN PASSWORD :'app_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- MLflow's own role (not trader permissions).
CREATE ROLE mlflow LOGIN PASSWORD :'mlflow_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- Grafana read-only. No trader privileges; mlflow SELECT is granted later.
CREATE ROLE grafana_ro LOGIN PASSWORD :'grafana_ro_pw'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

CREATE DATABASE trader OWNER trader_owner;
CREATE DATABASE mlflow OWNER mlflow;

-- PUBLIC can connect to every new database. Lock trader down to the two
-- trader roles (postgres superuser bypasses CONNECT). grafana_ro must not
-- get in. Object grants stay in the migrations.
REVOKE CONNECT ON DATABASE trader FROM PUBLIC;
GRANT CONNECT ON DATABASE trader TO trader_owner, trader_app;
SQL

echo "init: roles trader_owner, trader_app, mlflow, grafana_ro and databases trader, mlflow created"
