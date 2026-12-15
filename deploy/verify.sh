#!/usr/bin/env bash
# Verifies a running compose stack. Reads .env (never prints secret values).
# Usage: deploy/verify.sh   (from the repo root, after "docker compose up -d")
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
fail=0
ok()  { echo "PASS  $1"; }
bad() { echo "FAIL  $1"; fail=1; }

# 1. every long-running service healthy. db-roles and mlflow-grants are one-shots
#    (exit 0) and are not part of this health list (`ps` without -a omits them).
unhealthy="$(docker compose ps --format '{{.Service}} {{.Health}}' | grep -Ev '^(db-roles|mlflow-grants) ' | grep -v ' healthy$' || true)"
running="$(docker compose ps --format '{{.Service}}' | grep -Ev '^(db-roles|mlflow-grants)$' | wc -l)"
if [ -z "$unhealthy" ] && [ "$running" -ge 5 ]; then
  ok "all services healthy"
else bad "services not healthy: $unhealthy"; fi
oneshot_ok() {
  local id state
  id="$(docker compose ps -aq "$1")"
  state="$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$id" 2>/dev/null || true)"
  if [ "$state" = "exited 0" ]; then ok "$1 exited 0"
  else bad "$1 state: ${state:-missing}"; fi
}
oneshot_ok db-roles
oneshot_ok mlflow-grants

# 2. BASELINE, before any migration is applied. The owner creates a probe table.
#    Init grants no privileges on trader objects (those grants come from the
#    migrations; CONNECT on the database is separate), so the app role has no
#    implicit privilege on an owner-created table. This is NOT a check of
#    trial_registry; step 3 does that after migrate.sh.
pg() { # pg <role> <password> <sql>  -> prints psql output (errors included)
  PGPASSWORD="$2" docker compose exec -T -e PGPASSWORD postgres \
    psql -X -h 127.0.0.1 -U "$1" -d trader -v ON_ERROR_STOP=0 -c "$3" 2>&1
}
pgdb() { # pgdb <role> <password> <database> <sql>
  PGPASSWORD="$2" docker compose exec -T -e PGPASSWORD postgres \
    psql -X -h 127.0.0.1 -U "$1" -d "$3" -v ON_ERROR_STOP=0 -c "$4" 2>&1
}
pgq() { # pgq <role> <password> <sql>  -> bare value, fails loudly on error
  PGPASSWORD="$2" docker compose exec -T -e PGPASSWORD postgres \
    psql -X -q -tA -h 127.0.0.1 -U "$1" -d trader -v ON_ERROR_STOP=1 -c "$3"
}
pg trader_owner "$TRADER_OWNER_PASSWORD" "DROP TABLE IF EXISTS compose_probe" >/dev/null
pg trader_owner "$TRADER_OWNER_PASSWORD" "CREATE TABLE compose_probe(id int primary key, v text)" >/dev/null
pg trader_owner "$TRADER_OWNER_PASSWORD" "INSERT INTO compose_probe VALUES (1,'x')" >/dev/null
for stmt in "INSERT INTO compose_probe VALUES (2,'y')" \
            "UPDATE compose_probe SET v='z'" \
            "DELETE FROM compose_probe" \
            "TRUNCATE compose_probe" \
            "CREATE TABLE app_made(i int)"; do
  out="$(pg trader_app "$TRADER_APP_PASSWORD" "$stmt")"
  if grep -q 'permission denied' <<<"$out"; then
    ok "baseline (probe table, no grants): trader_app denied (permission denied): $stmt"
  else bad "baseline: trader_app NOT denied: $stmt"; fi
done
pg trader_owner "$TRADER_OWNER_PASSWORD" "DROP TABLE compose_probe" >/dev/null

# 3. REAL trial_registry grants. Apply the migrations as trader_owner, then check
#    what trader_app can and cannot do on the real tables and functions.
if deploy/migrate.sh; then ok "migrations applied (deploy/migrate.sh)"
else bad "deploy/migrate.sh failed"; fi

deny() { # deny <role> <password> <regex> <label> <sql>
  # Wrapped in BEGIN/ROLLBACK so a missing guard can never change the registry.
  local out
  out="$(pg "$1" "$2" "BEGIN; $5; ROLLBACK")"
  if grep -Eq "$3" <<<"$out"; then ok "$4"
  else bad "$4 (got: $(head -c 160 <<<"$out" | tr '\n' ' '))"; fi
}
app_pw="$TRADER_APP_PASSWORD"; own_pw="$TRADER_OWNER_PASSWORD"
n0="$(pgq trader_app "$app_pw" "SELECT count(*) FROM trial_registry" || true)"
e0="$(pgq trader_app "$app_pw" "SELECT count(*) FROM trial_registry_event" || true)"
if [[ "$n0" =~ ^[0-9]+$ && "$e0" =~ ^[0-9]+$ ]]; then
  ok "trader_app can SELECT trial_registry ($n0 rows) and trial_registry_event ($e0 rows)"
else bad "trader_app cannot read the registry tables"; n0=0; e0=0; fi

for t in trial_registry trial_registry_event; do
  for stmt in "INSERT INTO $t DEFAULT VALUES" "UPDATE $t SET row_hash = row_hash" \
              "DELETE FROM $t" "TRUNCATE $t"; do
    deny trader_app "$app_pw" "permission denied for table $t" \
      "trader_app denied (permission denied) on $t: ${stmt%% *}" "$stmt"
  done
  deny trader_app "$app_pw" "must be owner of table $t" \
    "trader_app denied (must be owner) on $t: DROP TABLE" "DROP TABLE $t"
  deny trader_app "$app_pw" "must be owner of table $t" \
    "trader_app denied (must be owner) on $t: ALTER TABLE ... DISABLE TRIGGER ALL" \
    "ALTER TABLE $t DISABLE TRIGGER ALL"
done
deny trader_app "$app_pw" "permission denied for sequence trial_registry_trial_id_seq" \
  "trader_app denied (permission denied): nextval trial_registry_trial_id_seq" \
  "SELECT nextval('trial_registry_trial_id_seq')"
deny trader_app "$app_pw" "permission denied for sequence trial_registry_event_event_id_seq" \
  "trader_app denied (permission denied): nextval trial_registry_event_event_id_seq" \
  "SELECT nextval('trial_registry_event_event_id_seq')"
deny trader_app "$app_pw" "permission denied for function trial_registry_hash" \
  "trader_app denied (permission denied): trial_registry_hash()" \
  "SELECT public.trial_registry_hash('x', '1')"
deny trader_app "$app_pw" "permission denied for function trial_registry_json_string" \
  "trader_app denied (permission denied): trial_registry_json_string()" \
  "SELECT public.trial_registry_json_string('x')"
deny trader_app "$app_pw" "permission denied for schema public" \
  "trader_app denied (permission denied): CREATE TABLE in public" \
  "CREATE TABLE public.app_made(i int)"
deny trader_app "$app_pw" "must be owner of function trial_registry_append" \
  "trader_app denied (must be owner): DROP FUNCTION trial_registry_append" \
  "DROP FUNCTION trial_registry_append(text,text,text,text,text,text,text,text,text,text,text,text,bigint,date,date,text)"
n1="$(pgq trader_app "$app_pw" "SELECT count(*) FROM trial_registry" || true)"
e1="$(pgq trader_app "$app_pw" "SELECT count(*) FROM trial_registry_event" || true)"
if [ "$n1" = "$n0" ] && [ "$e1" = "$e0" ]; then
  ok "row counts unchanged by every denied statement ($n1 trials, $e1 events)"
else bad "row counts changed during denied statements ($n0/$e0 -> $n1/$e1)"; fi

# Appends through the SECURITY DEFINER functions, chain verification with the
# repository's own Python verifier, and a rolled-back tamper negative control.
shim="$(mktemp -d)"; trap 'rm -rf "$shim"' EXIT
cat >"$shim/psql" <<'SH'
#!/bin/sh
# Stand-in for PsqlSession: run psql in the compose postgres container.
# $1 is the (ignored) DSN; role and password come from the environment.
shift
exec docker compose exec -T -e PGPASSWORD postgres \
  psql -X -h 127.0.0.1 -U "$TRIAL_PSQL_USER" -d trader "$@"
SH
chmod +x "$shim/psql"
if command -v uv >/dev/null 2>&1; then
  pyrun=(uv run -q --frozen --no-dev python -B)
elif python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
  pyrun=(env PYTHONPATH=src python3 -B)
else pyrun=(); fi
if [ "${#pyrun[@]}" -eq 0 ]; then
  bad "trial_registry append/verify checks need uv or python3 >= 3.12 on the host"
else
  PATH="$shim:$PATH" "${pyrun[@]}" deploy/verify_trial_registry.py || fail=1
fi
# The owner is stopped by the reject triggers (they do NOT stop an owner who disables
# them; that is what the negative control above shows). Row-level triggers only fire
# on existing rows, so this runs after the appends. Both tables are truncated together
# because a foreign key would otherwise reject the TRUNCATE before the trigger runs.
for stmt in "UPDATE trial_registry SET seed = seed" "DELETE FROM trial_registry" \
            "TRUNCATE trial_registry, trial_registry_event"; do
  deny trader_owner "$own_pw" "trial_registry (UPDATE|DELETE|TRUNCATE) is rejected" \
    "trader_owner blocked by the reject trigger: ${stmt%% *}" "$stmt"
done
n2="$(pgq trader_app "$app_pw" "SELECT count(*) FROM trial_registry" || true)"
e2="$(pgq trader_app "$app_pw" "SELECT count(*) FROM trial_registry_event" || true)"
if [ "$n2" = "$((n0 + 2))" ] && [ "$e2" = "$((e0 + 2))" ]; then
  ok "row counts are monotonic: $n0 -> $n2 trials, $e0 -> $e2 events (+2 each, no loss)"
else bad "row counts not as expected: trials $n0 -> $n2, events $e0 -> $e2"; fi

# 4. MLflow answers and is wired to Postgres
base="http://127.0.0.1:${MLFLOW_HOST_PORT:-5000}"
if curl -fsS "$base/health" >/dev/null && \
   curl -fsS -X POST -H 'Content-Type: application/json' -d '{"max_results":1}' \
     "$base/ajax-api/2.0/mlflow/experiments/search" >/dev/null; then
  ok "mlflow UI/API responds and reads its Postgres backend"; else bad "mlflow not responding"; fi

# 5. Prometheus scrapes the trader metrics port
targets="$(curl -fsS "http://127.0.0.1:${PROMETHEUS_HOST_PORT:-9090}/api/v1/targets" | tr -d ' \n')"
if grep -q '"job":"trader".*"health":"up"' <<<"$targets"; then
  ok "prometheus target trader is up"; else bad "prometheus target trader not up"; fi

# 6. Grafana provisioned datasource works (password via stdin config, not argv)
gf="http://127.0.0.1:${GRAFANA_HOST_PORT:-3000}"
resp="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
  | curl -fsS -K - "$gf/api/datasources/uid/prometheus/health" || true)"
if echo "$resp" | tr -d ' ' | grep -q '"status":"OK"'; then
  ok "grafana datasource 'prometheus' health OK"; else bad "grafana datasource unhealthy: $resp"; fi
resp="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
  | curl -fsS -K - "$gf/api/datasources/uid/mlflow-ro/health" || true)"
if echo "$resp" | tr -d ' ' | grep -q '"status":"OK"'; then
  ok "grafana datasource 'mlflow-ro' health OK"; else bad "grafana datasource mlflow-ro unhealthy: $resp"; fi

# Panel-style read of the MLflow store. Columns are pinned to this MLflow
# version: an upgrade that renames or drops them fails here. Empty is success.
panel_sql="SELECT r.run_uuid, m.key, m.value FROM runs AS r JOIN metrics AS m ON m.run_uuid = r.run_uuid LIMIT 5"
if panel_out="$(PGPASSWORD="$GRAFANA_RO_PASSWORD" docker compose exec -T -e PGPASSWORD postgres \
     psql -X -h 127.0.0.1 -U grafana_ro -d mlflow -v ON_ERROR_STOP=1 -c "$panel_sql" 2>&1)"; then
  ok "grafana_ro panel query joining runs and metrics on run_uuid succeeded"
else
  bad "grafana_ro panel query failed (got: $(printf '%s' "$panel_out" | head -c 200 | tr '\n' ' '))"
fi
ro="$(pgdb grafana_ro "$GRAFANA_RO_PASSWORD" mlflow "BEGIN; INSERT INTO runs DEFAULT VALUES; ROLLBACK")"
if grep -q 'cannot execute INSERT in a read-only transaction' <<<"$ro"; then
  ok "grafana_ro write in a transaction rejected as read-only"
else
  bad "grafana_ro write was not rejected as read-only (got: $(printf '%s' "$ro" | head -c 160 | tr '\n' ' '))"
fi
st="$(PGPASSWORD="$GRAFANA_RO_PASSWORD" docker compose exec -T -e PGPASSWORD postgres \
  psql -X -q -tA -h 127.0.0.1 -U grafana_ro -d mlflow -v ON_ERROR_STOP=1 -c "SHOW statement_timeout" || true)"
if [ "$st" = "30s" ]; then
  ok "grafana_ro statement_timeout is 30s"
else
  bad "grafana_ro statement_timeout is not 30s (got: $(printf '%s' "$st" | head -c 80 | tr '\n' ' '))"
fi
conn="$(pg grafana_ro "$GRAFANA_RO_PASSWORD" "SELECT 1")"
if grep -q 'permission denied for database "trader"' <<<"$conn"; then
  ok "grafana_ro denied connecting to database trader"
else
  bad "grafana_ro was not denied CONNECT on trader (got: $(printf '%s' "$conn" | head -c 200 | tr '\n' ' '))"
fi
app_mlflow="$(pgdb trader_app "$TRADER_APP_PASSWORD" mlflow "SELECT 1")"
if grep -q 'permission denied for database "mlflow"' <<<"$app_mlflow"; then
  ok "trader_app denied connecting to database mlflow"
else
  bad "trader_app was not denied CONNECT on mlflow (got: $(printf '%s' "$app_mlflow" | head -c 200 | tr '\n' ' '))"
fi
hash="$(docker compose exec -T postgres psql -X -q -tA -h 127.0.0.1 -U postgres -d postgres -v ON_ERROR_STOP=1 \
  -c "SELECT rolpassword FROM pg_authid WHERE rolname = 'grafana_ro'" || true)"
if [[ "$hash" == SCRAM-SHA-256\$* && "$hash" != "$GRAFANA_RO_PASSWORD" ]]; then
  ok "grafana_ro password hash is SCRAM-SHA-256 and is not the password"
else
  bad "grafana_ro password hash is not a SCRAM-SHA-256 verifier"
fi

# 7. no secret value appears in any container log
logs="$(docker compose logs --no-color 2>&1)"
if grep -qF -f <(printf '%s\n' \
     "$POSTGRES_SUPERUSER_PASSWORD" "$TRADER_OWNER_PASSWORD" "$TRADER_APP_PASSWORD" \
     "$MLFLOW_DB_PASSWORD" "$GRAFANA_ADMIN_PASSWORD" "$GRAFANA_RO_PASSWORD") <<<"$logs"; then
  bad "a password value appears in compose logs"; else ok "no password values in compose logs"; fi

exit "$fail"
