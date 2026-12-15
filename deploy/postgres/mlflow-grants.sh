#!/bin/bash
# One-shot, idempotent grants for role grafana_ro on database mlflow.
# Compose starts this after mlflow is healthy, so MLflow's alembic has already
# created the tables. Connects as mlflow, the table owner.
# No ALTER DEFAULT PRIVILEGES: a later MLflow upgrade that recreates runs,
# metrics, or params is covered by the next run of this service, and verify.sh
# fails if the panel query can no longer read them.
# The password comes from the environment and is never printed. The SQL below
# contains no secrets. mlflow is not a superuser, so this script does not touch
# logging parameters (those are superuser-only).
set -Eeuo pipefail

if [ -z "${MLFLOW_DB_PASSWORD:-}" ]; then
  echo "mlflow-grants: MLFLOW_DB_PASSWORD is not set" >&2
  exit 1
fi

export PGHOST="${PGHOST:-postgres}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-mlflow}"
export PGDATABASE="${PGDATABASE:-mlflow}"
export PGSSLMODE="${PGSSLMODE:-disable}"
export PGPASSWORD="$MLFLOW_DB_PASSWORD"

psql -X -w -v ON_ERROR_STOP=1 <<'SQL'
GRANT CONNECT ON DATABASE mlflow TO grafana_ro;
GRANT USAGE ON SCHEMA public TO grafana_ro;
GRANT SELECT ON runs, metrics, params TO grafana_ro;
SQL

echo "mlflow-grants: CONNECT, USAGE, and SELECT on runs, metrics, params granted to grafana_ro"
