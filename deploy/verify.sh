#!/usr/bin/env bash
# Verifies a running compose stack. Reads .env (never prints secret values).
# Usage: deploy/verify.sh   (from the repo root, after "docker compose up -d")
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
fail=0
ok()  { echo "PASS  $1"; }
bad() { echo "FAIL  $1"; fail=1; }

# 1. every service healthy
unhealthy="$(docker compose ps --format '{{.Service}} {{.Health}}' | grep -v ' healthy$' || true)"
if [ -z "$unhealthy" ] && [ "$(docker compose ps -q | wc -l)" -ge 5 ]; then
  ok "all services healthy"
else bad "services not healthy: $unhealthy"; fi

# 2. BASELINE ONLY. The owner creates a probe table and init grants nothing
#    (grants come from the migrations, PR #5), so the app role is denied writes.
#    This shows the skeleton starts from "no grants"; it says nothing about the
#    privileges on trial_registry.
#    TODO(after PR #5 migrations are applied): the real P1 check is that, as
#    trader_app, a direct INSERT INTO trial_registry gets permission denied and
#    the owner-owned SECURITY DEFINER write function call succeeds.
pg() { # pg <role> <password> <sql>  -> prints psql output (errors included)
  PGPASSWORD="$2" docker compose exec -T -e PGPASSWORD postgres \
    psql -X -h 127.0.0.1 -U "$1" -d trader -v ON_ERROR_STOP=0 -c "$3" 2>&1
}
pg trader_owner "$TRADER_OWNER_PASSWORD" "CREATE TABLE compose_probe(id int primary key, v text)" >/dev/null
pg trader_owner "$TRADER_OWNER_PASSWORD" "INSERT INTO compose_probe VALUES (1,'x')" >/dev/null
for stmt in "INSERT INTO compose_probe VALUES (2,'y')" \
            "UPDATE compose_probe SET v='z'" \
            "DELETE FROM compose_probe" \
            "TRUNCATE compose_probe" \
            "CREATE TABLE app_made(i int)"; do
  out="$(pg trader_app "$TRADER_APP_PASSWORD" "$stmt")"
  if grep -q 'permission denied' <<<"$out"; then
    ok "baseline (no grants yet): trader_app denied (permission denied): $stmt"
  else bad "trader_app NOT denied: $stmt"; fi
done
pg trader_owner "$TRADER_OWNER_PASSWORD" "DROP TABLE compose_probe" >/dev/null

# 3. MLflow answers and is wired to Postgres
base="http://127.0.0.1:${MLFLOW_HOST_PORT:-5000}"
if curl -fsS "$base/health" >/dev/null && \
   curl -fsS -X POST -H 'Content-Type: application/json' -d '{"max_results":1}' \
     "$base/ajax-api/2.0/mlflow/experiments/search" >/dev/null; then
  ok "mlflow UI/API responds and reads its Postgres backend"; else bad "mlflow not responding"; fi

# 4. Prometheus scrapes the trader metrics port
targets="$(curl -fsS "http://127.0.0.1:${PROMETHEUS_HOST_PORT:-9090}/api/v1/targets" | tr -d ' \n')"
if grep -q '"job":"trader".*"health":"up"' <<<"$targets"; then
  ok "prometheus target trader is up"; else bad "prometheus target trader not up"; fi

# 5. Grafana provisioned datasource works (password via stdin config, not argv)
gf="http://127.0.0.1:${GRAFANA_HOST_PORT:-3000}"
resp="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
  | curl -fsS -K - "$gf/api/datasources/uid/prometheus/health" || true)"
if echo "$resp" | tr -d ' ' | grep -q '"status":"OK"'; then
  ok "grafana datasource 'prometheus' health OK"; else bad "grafana datasource unhealthy: $resp"; fi

# 6. no secret value appears in any container log
logs="$(docker compose logs --no-color 2>&1)"
if grep -qF -f <(printf '%s\n' \
     "$POSTGRES_SUPERUSER_PASSWORD" "$TRADER_OWNER_PASSWORD" "$TRADER_APP_PASSWORD" \
     "$MLFLOW_DB_PASSWORD" "$GRAFANA_ADMIN_PASSWORD") <<<"$logs"; then
  bad "a password value appears in compose logs"; else ok "no password values in compose logs"; fi

exit "$fail"
