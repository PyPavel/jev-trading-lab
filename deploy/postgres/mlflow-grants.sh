#!/bin/bash
# One-shot, idempotent grants for role grafana_ro on database mlflow.
# Compose starts this after mlflow is healthy and db-roles has exited 0, so
# MLflow's alembic has already created the tables and grafana_ro exists.
# Connects as mlflow, the table owner, using /run/secrets/mlflow_db_password.
# No ALTER DEFAULT PRIVILEGES: a later MLflow upgrade that recreates runs,
# metrics, or params is covered by the next run of this service, and verify.sh
# fails if the panel query can no longer read them.
# The password comes from the Compose secret file and is never printed. The SQL
# below contains no secrets. mlflow is not a superuser, so this script does not
# touch logging parameters (those are superuser-only).
set -Eeuo pipefail

src=/run/secrets/mlflow_db_password
if [ ! -r "$src" ]; then
  echo "mlflow-grants: secret ${src} is missing or unreadable" >&2
  exit 1
fi
PGPASSWORD="$(tr -d '\r\n' <"$src")"
if [ -z "$PGPASSWORD" ]; then
  echo "mlflow-grants: secret ${src} is empty" >&2
  exit 1
fi

export PGHOST="${PGHOST:-postgres}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-mlflow}"
export PGDATABASE="${PGDATABASE:-mlflow}"
export PGSSLMODE="${PGSSLMODE:-disable}"
export PGPASSWORD
export PSQL_HISTORY=/dev/null

role_exists="$(psql -X -q -tA -w -v ON_ERROR_STOP=1 \
  -c "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'grafana_ro'")"
if [ "$role_exists" != "1" ]; then
  echo "mlflow-grants: role grafana_ro does not exist; db-roles must create it before these grants run" >&2
  exit 1
fi

psql -X -q -w -v ON_ERROR_STOP=1 <<'SQL'
GRANT CONNECT ON DATABASE mlflow TO grafana_ro;
GRANT USAGE ON SCHEMA public TO grafana_ro;
GRANT SELECT ON runs, metrics, params TO grafana_ro;
SQL

unset PGPASSWORD

echo "mlflow-grants: CONNECT, USAGE, and SELECT on runs, metrics, params granted to grafana_ro"
