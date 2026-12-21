#!/usr/bin/env bash
# Verifies a running compose stack. Reads .env and the local secrets directory
# (never prints secret values).
# Usage: deploy/verify.sh   (from the repo root, after "docker compose up -d")
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
fail=0
ok()  { echo "PASS  $1"; }
bad() { echo "FAIL  $1"; fail=1; }

secrets_dir="${SECRETS_DIR:-./secrets}"

read_secret() { # read_secret <file>  -> prints the password with a trailing newline stripped
  local path="$1" value=""
  if [ ! -r "$path" ]; then
    echo "verify: secret file is missing or unreadable" >&2
    return 1
  fi
  IFS= read -r value <"$path" || true
  if [ -z "$value" ]; then
    echo "verify: secret file is empty" >&2
    return 1
  fi
  printf '%s' "$value"
}

POSTGRES_SUPERUSER_PASSWORD="$(read_secret "$secrets_dir/postgres_password")" || exit 1
TRADER_OWNER_PASSWORD="$(read_secret "$secrets_dir/trader_owner_password")" || exit 1
TRADER_APP_PASSWORD="$(read_secret "$secrets_dir/trader_app_password")" || exit 1
MLFLOW_DB_PASSWORD="$(read_secret "$secrets_dir/mlflow_db_password")" || exit 1
GRAFANA_ADMIN_PASSWORD="$(read_secret "$secrets_dir/grafana_admin_password")" || exit 1
export POSTGRES_SUPERUSER_PASSWORD TRADER_OWNER_PASSWORD TRADER_APP_PASSWORD
export MLFLOW_DB_PASSWORD GRAFANA_ADMIN_PASSWORD

secret_name_for_role() {
  case "$1" in
    postgres) printf '%s' postgres_password ;;
    trader_owner) printf '%s' trader_owner_password ;;
    trader_app) printf '%s' trader_app_password ;;
    mlflow) printf '%s' mlflow_db_password ;;
    *) return 1 ;;
  esac
}

# 1. every service healthy
unhealthy="$(docker compose ps --format '{{.Service}} {{.Health}}' | grep -v ' healthy$' || true)"
if [ -z "$unhealthy" ] && [ "$(docker compose ps -q | wc -l)" -ge 5 ]; then
  ok "all services healthy"
else bad "services not healthy: $unhealthy"; fi

# 2. BASELINE, before any migration is applied. The owner creates a probe table
#    and init grants nothing (all grants come from the migrations), so the app
#    role has no implicit privilege on an owner-created table. This is NOT a
#    check of trial_registry; step 3 does that after migrate.sh.
pg() { # pg <role> <sql>  -> prints psql output (errors included)
  local role="$1" sql="$2" secret
  secret="$(secret_name_for_role "$role")"
  docker compose exec -T postgres sh -c '
    role="$1"; secret="$2"; sql="$3"
    pwfile="/run/pg-secrets/$secret"
    PGPASSWORD="$(cat "$pwfile")"
    export PGPASSWORD
    exec psql -X -h 127.0.0.1 -U "$role" -d trader -v ON_ERROR_STOP=0 -c "$sql"
  ' sh "$role" "$secret" "$sql" 2>&1
}
pgq() { # pgq <role> <sql>  -> bare value, fails loudly on error
  local role="$1" sql="$2" secret
  secret="$(secret_name_for_role "$role")"
  docker compose exec -T postgres sh -c '
    role="$1"; secret="$2"; sql="$3"
    pwfile="/run/pg-secrets/$secret"
    PGPASSWORD="$(cat "$pwfile")"
    export PGPASSWORD
    exec psql -X -q -tA -h 127.0.0.1 -U "$role" -d trader -v ON_ERROR_STOP=1 -c "$sql"
  ' sh "$role" "$secret" "$sql"
}
pg trader_owner "DROP TABLE IF EXISTS compose_probe" >/dev/null
pg trader_owner "CREATE TABLE compose_probe(id int primary key, v text)" >/dev/null
pg trader_owner "INSERT INTO compose_probe VALUES (1,'x')" >/dev/null
for stmt in "INSERT INTO compose_probe VALUES (2,'y')" \
            "UPDATE compose_probe SET v='z'" \
            "DELETE FROM compose_probe" \
            "TRUNCATE compose_probe" \
            "CREATE TABLE app_made(i int)"; do
  out="$(pg trader_app "$stmt")"
  if grep -q 'permission denied' <<<"$out"; then
    ok "baseline (probe table, no grants): trader_app denied (permission denied): $stmt"
  else bad "baseline: trader_app NOT denied: $stmt"; fi
done
pg trader_owner "DROP TABLE compose_probe" >/dev/null

# 3. REAL trial_registry grants. Apply the migrations as trader_owner, then check
#    what trader_app can and cannot do on the real tables and functions.
if deploy/migrate.sh; then ok "migrations applied (deploy/migrate.sh)"
else bad "deploy/migrate.sh failed"; fi

deny() { # deny <role> <regex> <label> <sql>
  # Wrapped in BEGIN/ROLLBACK so a missing guard can never change the registry.
  local out
  out="$(pg "$1" "BEGIN; $4; ROLLBACK")"
  if grep -Eq "$2" <<<"$out"; then ok "$3"
  else bad "$3 (got: $(head -c 160 <<<"$out" | tr '\n' ' '))"; fi
}
n0="$(pgq trader_app "SELECT count(*) FROM trial_registry" || true)"
e0="$(pgq trader_app "SELECT count(*) FROM trial_registry_event" || true)"
if [[ "$n0" =~ ^[0-9]+$ && "$e0" =~ ^[0-9]+$ ]]; then
  ok "trader_app can SELECT trial_registry ($n0 rows) and trial_registry_event ($e0 rows)"
else bad "trader_app cannot read the registry tables"; n0=0; e0=0; fi

for t in trial_registry trial_registry_event; do
  for stmt in "INSERT INTO $t DEFAULT VALUES" "UPDATE $t SET row_hash = row_hash" \
              "DELETE FROM $t" "TRUNCATE $t"; do
    deny trader_app "permission denied for table $t" \
      "trader_app denied (permission denied) on $t: ${stmt%% *}" "$stmt"
  done
  deny trader_app "must be owner of table $t" \
    "trader_app denied (must be owner) on $t: DROP TABLE" "DROP TABLE $t"
  deny trader_app "must be owner of table $t" \
    "trader_app denied (must be owner) on $t: ALTER TABLE ... DISABLE TRIGGER ALL" \
    "ALTER TABLE $t DISABLE TRIGGER ALL"
done
deny trader_app "permission denied for sequence trial_registry_trial_id_seq" \
  "trader_app denied (permission denied): nextval trial_registry_trial_id_seq" \
  "SELECT nextval('trial_registry_trial_id_seq')"
deny trader_app "permission denied for sequence trial_registry_event_event_id_seq" \
  "trader_app denied (permission denied): nextval trial_registry_event_event_id_seq" \
  "SELECT nextval('trial_registry_event_event_id_seq')"
deny trader_app "permission denied for function trial_registry_hash" \
  "trader_app denied (permission denied): trial_registry_hash()" \
  "SELECT public.trial_registry_hash('x', '1')"
deny trader_app "permission denied for function trial_registry_json_string" \
  "trader_app denied (permission denied): trial_registry_json_string()" \
  "SELECT public.trial_registry_json_string('x')"
deny trader_app "permission denied for schema public" \
  "trader_app denied (permission denied): CREATE TABLE in public" \
  "CREATE TABLE public.app_made(i int)"
deny trader_app "must be owner of function trial_registry_append" \
  "trader_app denied (must be owner): DROP FUNCTION trial_registry_append" \
  "DROP FUNCTION trial_registry_append(text,text,text,text,text,text,text,text,text,text,text,text,bigint,date,date,text)"
n1="$(pgq trader_app "SELECT count(*) FROM trial_registry" || true)"
e1="$(pgq trader_app "SELECT count(*) FROM trial_registry_event" || true)"
if [ "$n1" = "$n0" ] && [ "$e1" = "$e0" ]; then
  ok "row counts unchanged by every denied statement ($n1 trials, $e1 events)"
else bad "row counts changed during denied statements ($n0/$e0 -> $n1/$e1)"; fi

# Appends through the SECURITY DEFINER functions, chain verification with the
# repository's own Python verifier, and a rolled-back tamper negative control.
shim="$(mktemp -d)"; trap 'rm -rf "$shim"' EXIT
cat >"$shim/psql" <<'SH'
#!/bin/sh
# Stand-in for PsqlSession: run psql in the compose postgres container.
# $1 is the (ignored) DSN; role comes from TRIAL_PSQL_USER. The password is
# read inside the container from the Compose secret copy.
shift
case "${TRIAL_PSQL_USER}" in
  trader_app) secret=trader_app_password ;;
  trader_owner) secret=trader_owner_password ;;
  *) echo "verify: unexpected psql role" >&2; exit 1 ;;
esac
exec docker compose exec -T -e TRIAL_PSQL_USER postgres sh -c '
  secret="$1"; shift
  pwfile="/run/pg-secrets/$secret"
  PGPASSWORD="$(cat "$pwfile")"
  export PGPASSWORD
  exec psql -X -h 127.0.0.1 -U "$TRIAL_PSQL_USER" -d trader "$@"
' sh "$secret" "$@"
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
  deny trader_owner "trial_registry (UPDATE|DELETE|TRUNCATE) is rejected" \
    "trader_owner blocked by the reject trigger: ${stmt%% *}" "$stmt"
done
n2="$(pgq trader_app "SELECT count(*) FROM trial_registry" || true)"
e2="$(pgq trader_app "SELECT count(*) FROM trial_registry_event" || true)"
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

# 7. no secret value appears in any container log
logs="$(docker compose logs --no-color 2>&1)"
if grep -qF -f <(printf '%s\n' \
     "$POSTGRES_SUPERUSER_PASSWORD" "$TRADER_OWNER_PASSWORD" "$TRADER_APP_PASSWORD" \
     "$MLFLOW_DB_PASSWORD" "$GRAFANA_ADMIN_PASSWORD") <<<"$logs"; then
  bad "a password value appears in compose logs"; else ok "no password values in compose logs"; fi

# 8. Postgres authentication is scram-sha-256; unauthenticated local logins fail
hba_file="$(docker compose exec -T postgres sh -c '
  pwfile=/run/pg-secrets/postgres_password
  PGPASSWORD="$(tr -d "\r\n" < "$pwfile")"
  export PGPASSWORD
  exec psql -X -q -tA -h 127.0.0.1 -U postgres -d postgres -c "SHOW hba_file"
')"
if [ "$hba_file" = "/etc/postgresql/pg_hba.conf" ]; then
  ok "SHOW hba_file is /etc/postgresql/pg_hba.conf"
else bad "SHOW hba_file is '${hba_file}', expected /etc/postgresql/pg_hba.conf"; fi
hba="$(docker compose exec -T postgres cat /etc/postgresql/pg_hba.conf)"
trust_lines="$(grep -E '^[[:space:]]*[^#[:space:]].*[[:space:]]trust([[:space:]]|$)' <<<"$hba" || true)"
if [ -z "$trust_lines" ]; then
  ok "active hba_file has no trust authentication lines"
else bad "active hba_file still contains trust authentication"; fi

if docker compose exec -T -e PGPASSWORD= postgres \
     psql -X -U postgres -d postgres -c 'SELECT 1' >/dev/null 2>&1; then
  bad "unauthenticated local socket login as postgres succeeded"
else ok "unauthenticated local socket login as postgres is rejected"; fi

if docker compose exec -T -e PGPASSWORD= postgres \
     psql -X -h 127.0.0.1 -U postgres -d postgres -c 'SELECT 1' >/dev/null 2>&1; then
  bad "unauthenticated TCP login as postgres on 127.0.0.1 succeeded"
else ok "unauthenticated TCP login as postgres on 127.0.0.1 is rejected"; fi

# 9. passwords are absent from compose config and container inspect Env
config_status=0
config_out="$(docker compose config 2>/dev/null)" || config_status=$?
inspect_env=""
while IFS= read -r cid; do
  [ -n "$cid" ] || continue
  inspect_env="${inspect_env}$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$cid")"$'\n'
done < <(docker compose ps -q)
secret_blob="$(printf '%s\n' \
  "$POSTGRES_SUPERUSER_PASSWORD" "$TRADER_OWNER_PASSWORD" "$TRADER_APP_PASSWORD" \
  "$MLFLOW_DB_PASSWORD" "$GRAFANA_ADMIN_PASSWORD")"
if [ "$config_status" -ne 0 ] || [ -z "$config_out" ]; then
  bad "docker compose config failed or produced empty output"
elif grep -qF -f <(printf '%s\n' "$secret_blob") <<<"$config_out"; then
  bad "a password value appears in docker compose config"
else ok "no password values in docker compose config"; fi
if grep -qF -f <(printf '%s\n' "$secret_blob") <<<"$inspect_env"; then
  bad "a password value appears in docker inspect Env"
else ok "no password values in docker inspect Env"; fi

# 10. trader image tag is the required git SHA, never :dev or :latest
expected_image="jev-trading-lab/trader:${TRADER_IMAGE_TAG}"
actual_image="$(docker inspect --format '{{.Config.Image}}' "$(docker compose ps -q trader)")"
if [ -n "${TRADER_IMAGE_TAG:-}" ] && [ "$actual_image" = "$expected_image" ]; then
  ok "trader image tag matches TRADER_IMAGE_TAG (${TRADER_IMAGE_TAG})"
else bad "trader image tag is '${actual_image}', expected '${expected_image}'"; fi
if docker images --format '{{.Repository}}:{{.Tag}}' | grep -Eq '^jev-trading-lab/trader:(dev|latest)$'; then
  bad "a jev-trading-lab/trader:dev or :latest image is present"
else ok "no jev-trading-lab/trader:dev or :latest image"; fi

exit "$fail"
