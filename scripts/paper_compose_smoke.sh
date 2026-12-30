#!/usr/bin/env bash
# Fail-closed compose smoke for the paper-trader profile.
# Uses fake secrets only. Never talks to a live broker or live LLM.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export TRADER_IMAGE_TAG="${TRADER_IMAGE_TAG:-paper-smoke}"
export JEV_MLFLOW_RUN_ID="${JEV_MLFLOW_RUN_ID:-paper-smoke}"
export SECRETS_DIR="${SECRETS_DIR:-$ROOT/.tmp/paper-smoke-secrets}"

mkdir -p "$SECRETS_DIR"
umask 077
for name in \
  postgres_password \
  trader_owner_password \
  trader_app_password \
  mlflow_db_password \
  grafana_ro_password \
  grafana_admin_password \
  alpaca_api_key_id \
  alpaca_api_secret_key
do
  if [[ ! -f "$SECRETS_DIR/$name" ]]; then
    printf 'smoke-%s\n' "$name" > "$SECRETS_DIR/$name"
  fi
done

docker compose --profile paper config >/dev/null

if [[ "${JEV_PAPER_COMPOSE_START:-0}" != "1" ]]; then
  exit 0
fi

cleanup() {
  docker compose --profile paper down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker compose up -d postgres
for _ in $(seq 1 40); do
  if docker compose exec -T postgres pg_isready -q -h 127.0.0.1 -U postgres -d trader; then
    break
  fi
  sleep 2
done

pg_psql() {
  # Read the Compose secret inside the container and pass it via PGPASSFILE.
  # Do not put the password in the host environment or on the psql argv.
  docker compose exec -T postgres sh -c '
    set -eu
    umask 077
    pgpass=/tmp/jev-paper-smoke.pgpass
    pass=$(tr -d "\r\n" < /run/pg-secrets/postgres_password)
    printf "127.0.0.1:5432:*:postgres:%s\n" "$pass" > "$pgpass"
    PGPASSFILE="$pgpass" psql -h 127.0.0.1 -U postgres -d trader -v ON_ERROR_STOP=1
    rm -f "$pgpass"
  '
}

for sql in \
  migrations/001_trial_registry.sql \
  migrations/002_paper_risk_state.sql \
  migrations/003_paper_journal.sql \
  migrations/004_paper_equity_state.sql
do
  pg_psql < "$sql"
done

set +e
output="$(docker compose --profile paper run --rm --no-deps paper-trader jev-lab paper run --strategy baseline --mlflow-run-id "$JEV_MLFLOW_RUN_ID" --cycles 1 2>&1)"
status=$?
set -e
printf '%s\n' "$output"
if [[ "$status" -eq 0 ]]; then
  echo "paper compose smoke: expected fail-closed exit" >&2
  exit 1
fi
if [[ "$output" != *"broker is unreachable"* && "$output" != *"reconcile"* && "$output" != *"paper run failed"* ]]; then
  echo "paper compose smoke: unexpected failure output" >&2
  exit 1
fi
