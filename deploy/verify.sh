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

read_secret() { # read_secret <file>  -> prints the password with \r/\n stripped
  local path="$1" value=""
  if [ ! -r "$path" ]; then
    echo "verify: secret file is missing or unreadable" >&2
    return 1
  fi
  value="$(tr -d '\r\n' <"$path")"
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
GRAFANA_RO_PASSWORD="$(read_secret "$secrets_dir/grafana_ro_password")" || exit 1
GRAFANA_ADMIN_PASSWORD="$(read_secret "$secrets_dir/grafana_admin_password")" || exit 1
export POSTGRES_SUPERUSER_PASSWORD TRADER_OWNER_PASSWORD TRADER_APP_PASSWORD
export MLFLOW_DB_PASSWORD GRAFANA_RO_PASSWORD GRAFANA_ADMIN_PASSWORD

secret_name_for_role() {
  case "$1" in
    postgres) printf '%s' postgres_password ;;
    trader_owner) printf '%s' trader_owner_password ;;
    trader_app) printf '%s' trader_app_password ;;
    mlflow) printf '%s' mlflow_db_password ;;
    *) return 1 ;;
  esac
}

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
pg() { # pg <role> <sql>  -> prints psql output (errors included) on db trader
  local role="$1" sql="$2" secret
  secret="$(secret_name_for_role "$role")"
  docker compose exec -T postgres sh -c '
    role="$1"; secret="$2"; sql="$3"
    pwfile="/run/pg-secrets/$secret"
    PGPASSWORD="$(tr -d "\r\n" < "$pwfile")"
    export PGPASSWORD
    exec psql -X -h 127.0.0.1 -U "$role" -d trader -v ON_ERROR_STOP=0 -c "$sql"
  ' sh "$role" "$secret" "$sql" 2>&1
}
pgdb_secret() { # pgdb_secret <role> <database> <sql>
  local role="$1" db="$2" sql="$3" secret
  secret="$(secret_name_for_role "$role")"
  docker compose exec -T postgres sh -c '
    role="$1"; secret="$2"; db="$3"; sql="$4"
    pwfile="/run/pg-secrets/$secret"
    PGPASSWORD="$(tr -d "\r\n" < "$pwfile")"
    export PGPASSWORD
    exec psql -X -h 127.0.0.1 -U "$role" -d "$db" -v ON_ERROR_STOP=0 -c "$sql"
  ' sh "$role" "$secret" "$db" "$sql" 2>&1
}
pgdb_secret_q() { # pgdb_secret_q <role> <database> <sql>  -> bare value, fails loudly on error
  local role="$1" db="$2" sql="$3" secret
  secret="$(secret_name_for_role "$role")"
  docker compose exec -T postgres sh -c '
    role="$1"; secret="$2"; db="$3"; sql="$4"
    pwfile="/run/pg-secrets/$secret"
    PGPASSWORD="$(tr -d "\r\n" < "$pwfile")"
    export PGPASSWORD
    exec psql -X -q -tA -h 127.0.0.1 -U "$role" -d "$db" -v ON_ERROR_STOP=1 -c "$sql"
  ' sh "$role" "$secret" "$db" "$sql"
}
pgdb_pw() { # pgdb_pw <role> <password> <database> <sql>
  PGPASSWORD="$2" docker compose exec -T -e PGPASSWORD postgres \
    psql -X -h 127.0.0.1 -U "$1" -d "$3" -v ON_ERROR_STOP=0 -c "$4" 2>&1
}
pgq() { # pgq <role> <sql>  -> bare value, fails loudly on error
  local role="$1" sql="$2" secret
  secret="$(secret_name_for_role "$role")"
  docker compose exec -T postgres sh -c '
    role="$1"; secret="$2"; sql="$3"
    pwfile="/run/pg-secrets/$secret"
    PGPASSWORD="$(tr -d "\r\n" < "$pwfile")"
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
shim="$(mktemp -d)"
seed_run_id=""
seed_run_deleted=1
cleanup() {
  if [ -n "${seed_run_id:-}" ] && [ "${seed_run_deleted:-1}" -eq 0 ] && [ -n "${base:-}" ]; then
    curl -fsS -X POST -H 'Content-Type: application/json' \
      -d "{\"run_id\":\"${seed_run_id}\"}" \
      "${base}/api/2.0/mlflow/runs/delete" >/dev/null 2>&1 || true
    seed_run_deleted=1
  fi
  rm -rf "${shim:-}"
}
trap cleanup EXIT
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
  PGPASSWORD="$(tr -d "\r\n" < "$pwfile")"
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

# 6. Grafana provisioned datasources, grafana_ro FU-12 privilege allowlist, and
#    P2-1c smoke-backtest dashboard & panel query verification
gf="http://127.0.0.1:${GRAFANA_HOST_PORT:-3000}"
resp="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
  | curl -fsS -K - "$gf/api/datasources/uid/prometheus/health" || true)"
if echo "$resp" | tr -d ' ' | grep -q '"status":"OK"'; then
  ok "grafana datasource 'prometheus' health OK"; else bad "grafana datasource unhealthy: $resp"; fi
resp="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
  | curl -fsS -K - "$gf/api/datasources/uid/mlflow-ro/health" || true)"
if echo "$resp" | tr -d ' ' | grep -q '"status":"OK"'; then
  ok "grafana datasource 'mlflow-ro' health OK"; else bad "grafana datasource mlflow-ro unhealthy: $resp"; fi

# FU-12: exact table-grant allowlist for grafana_ro in database mlflow.
# Any missing OR extra grant MUST fail verification.
expected_grants="$(printf '%s\n' \
  'public|metrics|SELECT' \
  'public|params|SELECT' \
  'public|runs|SELECT')"
actual_grants="$(pgdb_secret_q postgres mlflow \
  "SELECT table_schema || '|' || table_name || '|' || privilege_type
   FROM information_schema.role_table_grants
   WHERE grantee = 'grafana_ro'
   ORDER BY table_schema, table_name, privilege_type" || true)"
if [ "$actual_grants" = "$expected_grants" ]; then
  ok "FU-12: grafana_ro table grants in mlflow match exact allowlist (public.metrics, public.params, public.runs SELECT only)"
else
  bad "FU-12: grafana_ro table grants in mlflow differ from allowlist (got: $(printf '%s' "$actual_grants" | tr '\n' ','))"
fi

# FU-12: exact column-privilege allowlist for grafana_ro in database mlflow.
# Catches column-level grants (e.g. GRANT SELECT (experiment_id) ON public.experiments)
# that do not appear in information_schema.role_table_grants.
actual_col_grants="$(pgdb_secret_q postgres mlflow \
  "SELECT DISTINCT table_schema || '|' || table_name || '|' || privilege_type
   FROM information_schema.column_privileges
   WHERE grantee = 'grafana_ro'
   ORDER BY 1" || true)"
if [ "$actual_col_grants" = "$expected_grants" ]; then
  ok "FU-12: grafana_ro column privileges in mlflow match exact allowlist (public.metrics, public.params, public.runs SELECT only)"
else
  bad "FU-12: grafana_ro column privileges in mlflow differ from allowlist (got: $(printf '%s' "$actual_col_grants" | tr '\n' ','))"
fi

# FU-12: TEMP privilege on database mlflow must be revoked from grafana_ro (and PUBLIC).
has_temp="$(pgdb_secret_q postgres mlflow "SELECT has_database_privilege('grafana_ro', 'mlflow', 'TEMP')" || true)"
if [ "$has_temp" = "f" ]; then
  ok "FU-12: has_database_privilege('grafana_ro', 'mlflow', 'TEMP') is false"
else
  bad "FU-12: has_database_privilege('grafana_ro', 'mlflow', 'TEMP') is '${has_temp}', expected 'f'"
fi

# FU-12: SELECT on other mlflow tables must be denied for grafana_ro.
for denied_tbl in public.experiments public.tags; do
  denied_out="$(pgdb_pw grafana_ro "$GRAFANA_RO_PASSWORD" mlflow "SELECT 1 FROM ${denied_tbl} LIMIT 1")"
  if grep -q "permission denied for table ${denied_tbl#public.}" <<<"$denied_out"; then
    ok "FU-12: grafana_ro denied SELECT on mlflow.${denied_tbl}"
  else
    bad "FU-12: grafana_ro NOT denied SELECT on mlflow.${denied_tbl} (got: $(printf '%s' "$denied_out" | head -c 160 | tr '\n' ' '))"
  fi
done

# FU-12: CREATE on schema public must be denied for grafana_ro (catalog + live DDL).
has_create="$(pgdb_secret_q postgres mlflow "SELECT has_schema_privilege('grafana_ro', 'public', 'CREATE')" || true)"
if [ "$has_create" = "f" ]; then
  ok "FU-12: has_schema_privilege('grafana_ro', 'public', 'CREATE') is false"
else
  bad "FU-12: has_schema_privilege('grafana_ro', 'public', 'CREATE') is '${has_create}', expected 'f'"
fi
create_out="$(pgdb_pw grafana_ro "$GRAFANA_RO_PASSWORD" mlflow "BEGIN; SET TRANSACTION READ WRITE; CREATE TABLE public.grafana_ro_probe(id int); ROLLBACK")"
if grep -q 'permission denied for schema public' <<<"$create_out"; then
  ok "FU-12: grafana_ro denied live CREATE TABLE in schema public"
else
  bad "FU-12: grafana_ro live CREATE TABLE was not denied with permission denied (got: $(printf '%s' "$create_out" | head -c 160 | tr '\n' ' '))"
fi

# FU-12: writes (INSERT/UPDATE/DELETE) on runs, metrics, params must be denied
# both by default_transaction_read_only=on and by table ACLs under READ WRITE.
ro_default="$(PGPASSWORD="$GRAFANA_RO_PASSWORD" docker compose exec -T -e PGPASSWORD postgres \
  psql -X -q -tA -h 127.0.0.1 -U grafana_ro -d mlflow -v ON_ERROR_STOP=1 -c "SHOW default_transaction_read_only" || true)"
if [ "$ro_default" = "on" ]; then
  ok "FU-12: grafana_ro default_transaction_read_only is on"
else
  bad "FU-12: grafana_ro default_transaction_read_only is '${ro_default}', expected 'on'"
fi
ro="$(pgdb_pw grafana_ro "$GRAFANA_RO_PASSWORD" mlflow "BEGIN; INSERT INTO runs DEFAULT VALUES; ROLLBACK")"
if grep -q 'cannot execute INSERT in a read-only transaction' <<<"$ro"; then
  ok "grafana_ro write in a transaction rejected as read-only"
else
  bad "grafana_ro write was not rejected as read-only (got: $(printf '%s' "$ro" | head -c 160 | tr '\n' ' '))"
fi
for tbl in runs metrics params; do
  for stmt in "INSERT INTO public.${tbl} DEFAULT VALUES" \
              "UPDATE public.${tbl} SET run_uuid = run_uuid" \
              "DELETE FROM public.${tbl}"; do
    w_out="$(pgdb_pw grafana_ro "$GRAFANA_RO_PASSWORD" mlflow "BEGIN; SET TRANSACTION READ WRITE; ${stmt}; ROLLBACK")"
    if grep -q "permission denied for table ${tbl}" <<<"$w_out"; then
      ok "FU-12: grafana_ro denied ${stmt%% *} on mlflow.public.${tbl}"
    else
      bad "FU-12: grafana_ro NOT denied ${stmt%% *} on mlflow.public.${tbl} (got: $(printf '%s' "$w_out" | head -c 160 | tr '\n' ' '))"
    fi
  done
done

# FU-12: pg_roles flags for grafana_ro must be least-privilege.
role_flags="$(pgdb_secret_q postgres postgres \
  "SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolreplication, rolcanlogin
   FROM pg_catalog.pg_roles WHERE rolname = 'grafana_ro'" || true)"
if [ "$role_flags" = "f|f|f|f|f|t" ]; then
  ok "FU-12: grafana_ro pg_roles flags match least-privilege (f|f|f|f|f|t)"
else
  bad "FU-12: grafana_ro pg_roles flags unexpected (got: '${role_flags}', expected 'f|f|f|f|f|t')"
fi

st="$(PGPASSWORD="$GRAFANA_RO_PASSWORD" docker compose exec -T -e PGPASSWORD postgres \
  psql -X -q -tA -h 127.0.0.1 -U grafana_ro -d mlflow -v ON_ERROR_STOP=1 -c "SHOW statement_timeout" || true)"
if [ "$st" = "30s" ]; then
  ok "grafana_ro statement_timeout is 30s"
else
  bad "grafana_ro statement_timeout is not 30s (got: $(printf '%s' "$st" | head -c 80 | tr '\n' ' '))"
fi

# FU-12: pg_default_acl (\ddp) is checked globally across the entire mlflow
# database (0 rows) so no role (including mlflow) has ALTER DEFAULT PRIVILEGES
# that could silently grant grafana_ro or PUBLIC access to future tables created
# by MLflow migrations.
default_acl_count="$(pgdb_secret_q postgres mlflow "SELECT count(*) FROM pg_catalog.pg_default_acl" || true)"
if [ "$default_acl_count" = "0" ]; then
  ok "FU-12: mlflow pg_default_acl is empty (0 rows)"
else
  bad "FU-12: mlflow pg_default_acl is not empty (got: '${default_acl_count}')"
fi

# Panel-style read of the MLflow store. Columns are pinned to this MLflow
# version: an upgrade that renames or drops them fails here. Empty is success.
panel_sql="SELECT r.run_uuid, m.key, m.value FROM runs AS r JOIN metrics AS m ON m.run_uuid = r.run_uuid LIMIT 5"
if panel_out="$(PGPASSWORD="$GRAFANA_RO_PASSWORD" docker compose exec -T -e PGPASSWORD postgres \
     psql -X -h 127.0.0.1 -U grafana_ro -d mlflow -v ON_ERROR_STOP=1 -c "$panel_sql" 2>&1)"; then
  ok "grafana_ro panel query joining runs and metrics on run_uuid succeeded"
else
  bad "grafana_ro panel query failed (got: $(printf '%s' "$panel_out" | head -c 200 | tr '\n' ' '))"
fi
conn="$(pgdb_pw grafana_ro "$GRAFANA_RO_PASSWORD" trader "SELECT 1")"
if grep -q 'permission denied for database "trader"' <<<"$conn"; then
  ok "grafana_ro denied connecting to database trader"
else
  bad "grafana_ro was not denied CONNECT on trader (got: $(printf '%s' "$conn" | head -c 200 | tr '\n' ' '))"
fi
app_mlflow="$(pgdb_secret trader_app mlflow "SELECT 1")"
if grep -q 'permission denied for database "mlflow"' <<<"$app_mlflow"; then
  ok "trader_app denied connecting to database mlflow"
else
  bad "trader_app was not denied CONNECT on mlflow (got: $(printf '%s' "$app_mlflow" | head -c 200 | tr '\n' ' '))"
fi
hash="$(pgdb_secret_q postgres postgres "SELECT rolpassword FROM pg_authid WHERE rolname = 'grafana_ro'" || true)"
if [[ "$hash" == SCRAM-SHA-256\$* && "$hash" != "$GRAFANA_RO_PASSWORD" ]]; then
  ok "grafana_ro password hash is SCRAM-SHA-256 and is not the password"
else
  bad "grafana_ro password hash is not a SCRAM-SHA-256 verifier"
fi

# P2-1c: validate provisioned Grafana dashboard JSON files statically.
dash_check="$(python3 -B - <<'PY' 2>&1
import glob
import json
import sys

files = sorted(glob.glob("deploy/grafana/dashboards/*.json"))
if not files:
    sys.exit("no dashboard JSON files found under deploy/grafana/dashboards/")
found_smoke = False
for path in files:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        sys.exit(f"{path}: root must be an object")
    uid = data.get("uid")
    if not isinstance(uid, str) or not uid:
        sys.exit(f"{path}: missing uid")
    if uid == "smoke-backtest":
        found_smoke = True
    panels = data.get("panels")
    if not isinstance(panels, list) or not panels:
        sys.exit(f"{path}: panels must be a non-empty list")
    for panel in panels:
        ds = panel.get("datasource") or {}
        if ds.get("uid") != "mlflow-ro":
            sys.exit(f"{path}: panel {panel.get('id')} datasource uid is {ds.get('uid')!r}, expected 'mlflow-ro'")
        targets = panel.get("targets") or []
        if not targets:
            sys.exit(f"{path}: panel {panel.get('id')} has no targets")
        for target in targets:
            tds = target.get("datasource") or {}
            if tds.get("uid") != "mlflow-ro":
                sys.exit(f"{path}: target datasource uid is {tds.get('uid')!r}, expected 'mlflow-ro'")
            sql = target.get("rawSql")
            if not isinstance(sql, str) or not sql.strip():
                sys.exit(f"{path}: panel {panel.get('id')} target missing rawSql")
if not found_smoke:
    sys.exit("expected dashboard with uid 'smoke-backtest' not found")
print(f"validated {len(files)} dashboard file(s)")
PY
)"
if [ $? -eq 0 ]; then
  ok "P2-1c: dashboard JSON files valid ($dash_check)"
else
  bad "P2-1c: dashboard JSON validation failed ($dash_check)"
fi

# P2-1c: verify provisioned dashboard is loaded in Grafana via HTTP API.
printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
  | curl -fsS -K - "$gf/api/dashboards/uid/smoke-backtest" >"$shim/dash_api.json" 2>/dev/null || : >"$shim/dash_api.json"
dash_api_check="$(DASH_API_FILE="$shim/dash_api.json" python3 -B - <<'PY' 2>&1
import json
import os
import sys

with open(os.environ["DASH_API_FILE"], encoding="utf-8") as fh:
    raw = fh.read().strip()
if not raw:
    sys.exit("empty response from /api/dashboards/uid/smoke-backtest")
body = json.loads(raw)
dash = body.get("dashboard") or {}
meta = body.get("meta") or {}
if dash.get("uid") != "smoke-backtest":
    sys.exit(f"unexpected uid: {dash.get('uid')!r}")
if meta.get("provisioned") is not True:
    sys.exit(f"dashboard is not marked provisioned: {meta.get('provisioned')!r}")
panels = dash.get("panels") or []
if not panels:
    sys.exit("provisioned dashboard has no panels")
with open("deploy/grafana/dashboards/smoke-backtest.json", encoding="utf-8") as fh:
    local_dash = json.load(fh)
local_sqls = [t["rawSql"] for p in local_dash["panels"] for t in p["targets"]]
api_sqls = [t.get("rawSql") for p in panels for t in (p.get("targets") or [])]
if api_sqls != local_sqls:
    sys.exit("provisioned dashboard rawSql in Grafana differs from deploy/grafana/dashboards/smoke-backtest.json")
print(f"uid={dash['uid']} panels={len(panels)} provisioned=true")
PY
)"
if [ $? -eq 0 ]; then
  ok "P2-1c: Grafana HTTP API serves provisioned dashboard ($dash_api_check)"
else
  bad "P2-1c: Grafana HTTP API dashboard check failed ($dash_api_check)"
fi

# P2-1c: execute the ACTUAL rawSql queries from deploy/grafana/dashboards/smoke-backtest.json
# through Grafana /api/ds/query against mlflow-ro.
# Default mode (VERIFY_SEED_MLFLOW unset or != 1) is strictly read-only on MLflow:
# zero writes are made, and queries must return HTTP 200 with no errors.
# Opt-in mode (VERIFY_SEED_MLFLOW=1) seeds a temporary run in a separate
# 'verify-selftest' experiment (with no trial_id tag), asserts the dashboard
# queries return that run's run_uuid + metrics + params, and deletes the run
# via POST /api/2.0/mlflow/runs/delete (also guaranteed by the EXIT trap).
python3 -B - <<'PY' >"$shim/ds_query.json"
import json

with open("deploy/grafana/dashboards/smoke-backtest.json", encoding="utf-8") as fh:
    dash = json.load(fh)
queries = []
for idx, panel in enumerate(dash["panels"], start=1):
    for t_idx, target in enumerate(panel["targets"], start=1):
        queries.append(
            {
                "refId": f"P{idx}_{t_idx}",
                "datasource": target["datasource"],
                "rawSql": target["rawSql"],
                "format": target.get("format", "table"),
                "rawQuery": True,
            }
        )
print(json.dumps({"from": "now-7d", "to": "now", "queries": queries}))
PY

if [ "${VERIFY_SEED_MLFLOW:-0}" = "1" ]; then
  seed_run_id="$(MLFLOW_BASE="$base" python3 -B - <<'PY' 2>&1
import json
import os
import time
import urllib.error
import urllib.request

base = os.environ["MLFLOW_BASE"]


def post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get(path: str) -> dict:
    with urllib.request.urlopen(f"{base}{path}", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


exp_name = "verify-selftest"
try:
    exp = get(f"/api/2.0/mlflow/experiments/get-by-name?experiment_name={exp_name}")
    exp_id = exp["experiment"]["experiment_id"]
except urllib.error.HTTPError:
    exp_id = post("/api/2.0/mlflow/experiments/create", {"name": exp_name})["experiment_id"]

now_ms = int(time.time() * 1000)
created = post(
    "/api/2.0/mlflow/runs/create",
    {
        "experiment_id": exp_id,
        "start_time": now_ms,
    },
)
run_id = created["run"]["info"]["run_id"]
metrics = {
    "net_return": 0.0321,
    "sharpe": 2.15,
    "max_drawdown": 0.0112,
    "trades": 6.0,
    "hit_rate": 0.6667,
    "fees_total_usd": 0.75,
    "slippage_total_usd": 0.3,
    "llm_cost_total_usd": 0.0,
}
params = {
    "strategy_id": "smoke_swing",
    "strategy_version": "1",
    "git_commit": "0000000",
    "data_snapshot_hash": "verify-snapshot",
    "model_name": "none",
    "model_version": "0",
    "prompt_hash": "none",
    "cost_model_version": "v1",
    "thresholds_version": "v1",
    "window_start": "2026-01-01",
    "window_end": "2026-01-15",
    "seed": "7",
}
post(
    "/api/2.0/mlflow/runs/log-batch",
    {
        "run_id": run_id,
        "metrics": [
            {"key": k, "value": v, "timestamp": now_ms, "step": 0}
            for k, v in sorted(metrics.items())
        ],
        "params": [{"key": k, "value": v} for k, v in sorted(params.items())],
    },
)
post(
    "/api/2.0/mlflow/runs/update",
    {"run_id": run_id, "status": "FINISHED", "end_time": int(time.time() * 1000)},
)
print(run_id)
PY
)"
  if [ $? -eq 0 ] && [ -n "$seed_run_id" ]; then
    seed_run_deleted=0
    ok "P2-1c: seeded temporary verify-selftest MLflow run ($seed_run_id)"
    ds_http_code="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
      | curl -sS -o "$shim/ds_resp.json" -w '%{http_code}' -K - \
          -H 'Content-Type: application/json' \
          --data-binary @"$shim/ds_query.json" \
          "$gf/api/ds/query" || true)"
    ds_check="$(SEED_RUN_ID="$seed_run_id" DS_HTTP_CODE="$ds_http_code" DS_RESP_FILE="$shim/ds_resp.json" python3 -B - <<'PY' 2>&1
import json
import math
import os
import sys

code = os.environ["DS_HTTP_CODE"]
expected_run_id = os.environ["SEED_RUN_ID"]
if code != "200":
    sys.exit(f"expected HTTP 200 from /api/ds/query, got {code}")
with open(os.environ["DS_RESP_FILE"], encoding="utf-8") as fh:
    body = json.load(fh)
results = body.get("results") or {}
if not results:
    sys.exit("empty results object from /api/ds/query")


def rows_from_result(ref_id: str) -> list[dict]:
    res = results.get(ref_id)
    if not isinstance(res, dict):
        sys.exit(f"missing result for {ref_id}")
    if res.get("error"):
        sys.exit(f"query {ref_id} returned error: {res['error']}")
    frames = res.get("frames") or []
    if not frames:
        sys.exit(f"query {ref_id} returned no frames")
    frame = frames[0]
    fields = [f["name"] for f in (frame.get("schema") or {}).get("fields") or []]
    values = (frame.get("data") or {}).get("values") or []
    if not fields or not values or not values[0]:
        sys.exit(f"query {ref_id} returned empty frame data")
    row_count = len(values[0])
    return [
        {fields[col]: values[col][row] for col in range(len(fields))}
        for row in range(row_count)
    ]


p1_rows = rows_from_result("P1_1")
matched = [r for r in p1_rows if r.get("run_id") == expected_run_id]
if not matched:
    sys.exit(f"P1_1 did not return expected run_id {expected_run_id}")
row = matched[0]
if not math.isclose(float(row["net_return"]), 0.0321, rel_tol=0, abs_tol=1e-9):
    sys.exit(f"P1_1 net_return mismatch: {row['net_return']!r}")
if not math.isclose(float(row["sharpe"]), 2.15, rel_tol=0, abs_tol=1e-9):
    sys.exit(f"P1_1 sharpe mismatch: {row['sharpe']!r}")
if row.get("git_commit") != "0000000" or row.get("thresholds_version") != "v1" or str(row.get("seed")) != "7":
    sys.exit(f"P1_1 params mismatch: {row!r}")

p2_rows = rows_from_result("P2_1")
p2_map = {r["metric_key"]: float(r["metric_value"]) for r in p2_rows if r.get("run_id") == expected_run_id}
if len(p2_map) != 8 or not math.isclose(p2_map.get("net_return", -1.0), 0.0321, rel_tol=0, abs_tol=1e-9):
    sys.exit(f"P2_1 metrics mismatch: {p2_map!r}")

p3_rows = rows_from_result("P3_1")
p3_map = {r["param_key"]: r["param_value"] for r in p3_rows if r.get("run_id") == expected_run_id}
if len(p3_map) != 12 or p3_map.get("data_snapshot_hash") != "verify-snapshot":
    sys.exit(f"P3_1 params mismatch: {p3_map!r}")

print(f"HTTP 200; 3 panels returned non-empty frames matching run_id={expected_run_id}, 8 metrics, 12 params")
PY
)"
    if [ $? -eq 0 ]; then
      ok "P2-1c: Grafana /api/ds/query executes actual dashboard rawSql cleanly ($ds_check)"
    else
      bad "P2-1c: Grafana /api/ds/query verification failed ($ds_check)"
    fi
    del_code="$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
      -H 'Content-Type: application/json' \
      -d "{\"run_id\":\"${seed_run_id}\"}" \
      "${base}/api/2.0/mlflow/runs/delete" || true)"
    if [ "$del_code" = "200" ]; then
      seed_run_deleted=1
      ok "P2-1c: deleted temporary verify-selftest MLflow run ($seed_run_id)"
    else
      bad "P2-1c: failed to delete temporary verify-selftest MLflow run ($seed_run_id, HTTP $del_code)"
    fi
  else
    bad "P2-1c: failed to seed verify-selftest MLflow run ($seed_run_id)"
  fi
else
  ds_http_code="$(printf 'user = "%s:%s"\n' "${GRAFANA_ADMIN_USER:-admin}" "$GRAFANA_ADMIN_PASSWORD" \
    | curl -sS -o "$shim/ds_resp.json" -w '%{http_code}' -K - \
        -H 'Content-Type: application/json' \
        --data-binary @"$shim/ds_query.json" \
        "$gf/api/ds/query" || true)"
  ds_ro_check="$(DS_HTTP_CODE="$ds_http_code" DS_RESP_FILE="$shim/ds_resp.json" python3 -B - <<'PY' 2>&1
import json
import os
import sys

code = os.environ["DS_HTTP_CODE"]
if code != "200":
    sys.exit(f"expected HTTP 200 from /api/ds/query, got {code}")
with open(os.environ["DS_RESP_FILE"], encoding="utf-8") as fh:
    body = json.load(fh)
results = body.get("results") or {}
if not results:
    sys.exit("empty results object from /api/ds/query")
for ref_id in ("P1_1", "P2_1", "P3_1"):
    res = results.get(ref_id)
    if not isinstance(res, dict):
        sys.exit(f"missing result for {ref_id}")
    if res.get("error"):
        sys.exit(f"query {ref_id} returned error: {res['error']}")
    frames = res.get("frames")
    if not isinstance(frames, list) or not frames:
        sys.exit(f"query {ref_id} returned no frames")
print("HTTP 200; 3 panel queries executed read-only with 0 errors (zero MLflow writes)")
PY
)"
  if [ $? -eq 0 ]; then
    ok "P2-1c: Grafana /api/ds/query executes dashboard rawSql read-only cleanly ($ds_ro_check)"
  else
    bad "P2-1c: Grafana /api/ds/query read-only verification failed ($ds_ro_check)"
  fi
fi

# 7. no secret value appears in any container log
secret_blob="$(printf '%s\n' \
  "$POSTGRES_SUPERUSER_PASSWORD" "$TRADER_OWNER_PASSWORD" "$TRADER_APP_PASSWORD" \
  "$MLFLOW_DB_PASSWORD" "$GRAFANA_RO_PASSWORD" "$GRAFANA_ADMIN_PASSWORD")"
logs="$(docker compose logs --no-color 2>&1)"
if grep -qF -f <(printf '%s\n' "$secret_blob") <<<"$logs"; then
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
done < <(docker compose ps -aq)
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
