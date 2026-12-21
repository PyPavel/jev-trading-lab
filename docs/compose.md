# Docker Compose stack (P1 skeleton)

Local stack for the trading lab: **postgres 16**, **db-roles** (one-shot), **mlflow**, **mlflow-grants** (one-shot), **prometheus**, **grafana** and the **trader** metrics process. Everything is defined in `compose.yaml`. Non-secret configuration comes from `.env`. Passwords come from local Compose secret files, never from environment variables and never from git.

| Service | Purpose | Host port (127.0.0.1 only) |
|---|---|---|
| `postgres` | DB `trader` (owner role `trader_owner`, app role `trader_app`) and DB `mlflow` (role `mlflow`). Init does not create `grafana_ro`. | none (use `docker compose exec postgres psql`) |
| `db-roles` | One-shot, every `up`, after Postgres is healthy. Connects as `postgres` using `/run/secrets/postgres_password`. Creates `grafana_ro` if missing (no password in that statement) and sets its password from `/run/secrets/grafana_ro_password` as SCRAM-SHA-256. Sets `default_transaction_read_only=on` and `statement_timeout=30s`. Revokes `CONNECT` on `trader` from `grafana_ro` and `PUBLIC` (grants `trader_owner`, `trader_app`), revokes `CONNECT` and `TEMP` on `mlflow` from `PUBLIC` (and `TEMP` from `grafana_ro`), and grants `CONNECT` on `mlflow` to `mlflow` and `grafana_ro`. Exits 0. | none |
| `mlflow` | Tracking server; Postgres backend store, artifacts in the `mlflow-artifacts` volume | 5000 (`MLFLOW_HOST_PORT`) |
| `mlflow-grants` | One-shot. After MLflow is healthy and `db-roles` has exited 0, connects as `mlflow` using `/run/secrets/mlflow_db_password` and grants `grafana_ro` `CONNECT` on database `mlflow`, `USAGE` on schema `public`, and `SELECT` on `runs`, `metrics`, and `params`. Exits 0. Idempotent; `docker compose up` runs it again. | none |
| `prometheus` | Scrapes `trader:9108/metrics` | 9090 (`PROMETHEUS_HOST_PORT`) |
| `grafana` | Prometheus datasource (uid `prometheus`) and PostgreSQL datasource `mlflow-ro` (uid `mlflow-ro`, database `mlflow`, user `grafana_ro`). No `trader` datasource. Provisioned "Smoke Backtest Runs" dashboard (`uid: smoke-backtest`, `deploy/grafana/dashboards/smoke-backtest.json`) in the "Jev Trading Lab" folder. | 3000 (`GRAFANA_HOST_PORT`) |
| `trader` | Built from `Dockerfile` and tagged `jev-trading-lab/trader:${TRADER_IMAGE_TAG}`. Runs `python -m jev_trading_lab.exporter` and serves `/metrics` on 9108. The `trader_app` password is read from `/run/secrets/trader_app_password` at startup. | none |

## Prerequisites

The host needs Docker Engine with the compose plugin (`docker compose`), and `git`.

## Bring-up

```bash
cp .env.example .env        # .env is gitignored; never commit it
chmod 600 .env
export TRADER_IMAGE_TAG=$(git rev-parse --short HEAD)
# write the same value into .env, or keep it exported for compose

mkdir -p secrets
chmod 700 secrets
umask 077
openssl rand -hex 24 > secrets/postgres_password
openssl rand -hex 24 > secrets/trader_owner_password
openssl rand -hex 24 > secrets/trader_app_password
openssl rand -hex 24 > secrets/mlflow_db_password
openssl rand -hex 24 > secrets/grafana_ro_password
openssl rand -hex 24 > secrets/grafana_admin_password
chmod 600 secrets/*

docker compose config -q    # fails closed if TRADER_IMAGE_TAG or a secret file is missing
docker compose up -d --build --wait
deploy/verify.sh    # applies the migrations (deploy/migrate.sh), then checks them
```

Upgrade an existing stack with plain `docker compose up -d --build --wait`; never `docker compose down -v` on a volume with live data (the trial registry is append-only).

`TRADER_IMAGE_TAG` is required. Compose refuses to fall back to `:dev` or `:latest`. The image is tagged `jev-trading-lab/trader:<git-sha>`.

Secret files live under `${SECRETS_DIR:-./secrets}` and are mounted at `/run/secrets/<name>`. Create each file with mode `0600`. Never commit the `secrets/` directory or any password file.

Target: under 15 minutes on a clean machine (first start pulls images and builds two small ones).

> The Postgres init script (`deploy/postgres/init/10-roles-and-databases.sh`) runs **only on an empty data volume**. Changing `secrets/postgres_password`, `secrets/trader_owner_password`, `secrets/trader_app_password`, or `secrets/mlflow_db_password` later does not change that role's password; rotate those with `ALTER ROLE` (as `postgres`) or recreate the volume (destroys data). `grafana_ro` is not in that set: `db-roles` creates it and sets its password from `/run/secrets/grafana_ro_password` on every `docker compose up`.

## Postgres authentication

Postgres is initialized with `scram-sha-256` for both local (Unix socket) and host (TCP) connections:

- `POSTGRES_HOST_AUTH_METHOD: scram-sha-256`
- `POSTGRES_INITDB_ARGS: --auth-host=scram-sha-256 --auth-local=scram-sha-256`
- mounted read-only `deploy/postgres/pg_hba.conf` at `/etc/postgresql/pg_hba.conf`, selected with `hba_file=/etc/postgresql/pg_hba.conf`

`POSTGRES_HOST_AUTH_METHOD` applies only on a fresh `initdb`. The mounted `hba_file` is what the running server uses, including after an upgrade of an existing volume, so leftover `trust` rules in `$PGDATA/pg_hba.conf` are not active. The active file contains no `trust` lines. `psql -U postgres` without a password is rejected on the socket and on `127.0.0.1`. Healthchecks stay credential-free: `pg_isready` never sends a password. Role passwords created by the init script and by `db-roles` use `password_encryption = scram-sha-256`. Empty or newline-only secret files fail closed at container start.

The official Postgres image reads the superuser password from `POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password`. Init scripts and `db-roles` read role passwords from secret files (via `\getenv` after loading those files) with statement logging disabled.

## Migrations

`deploy/migrate.sh` applies `migrations/*.sql` in filename order to the `trader` database **as `trader_owner`**, inside the running `postgres` container (the stack must be up and healthy):

```bash
deploy/migrate.sh
```

- Each file runs in **one transaction** together with the `INSERT` that records it (`psql -1`, `ON_ERROR_STOP=1`): a failing file leaves nothing applied and nothing recorded.
- Applied files are tracked in `schema_migrations(filename, sha256, applied_at)`, a table owned by `trader_owner` with no grant to `trader_app` or `PUBLIC`. Re-running skips applied files, so the script is safe to repeat even though the SQL itself (`CREATE TABLE`) is not idempotent. If an applied file's content changed, the script **fails** instead of silently skipping it: add a new numbered migration instead of editing an old one.
- File names must match `NNN_name.sql` (three digits, lowercase).
- The owner password is read **inside the container** from `/run/pg-secrets/trader_owner_password` (copied from the Compose secret at startup). It is never an argument of `docker`/`psql` and is never printed; the script does not read `.env`.
- There is no automatic down-migration. To roll back, restore from a backup or recreate the volume (`docker compose down -v`, destroys data).

## Password rotation

The init script runs **only on an empty data volume**, so editing a secret file later does not change the `postgres`, `trader_owner`, `trader_app`, or `mlflow` password. Rotate those with `ALTER ROLE`, without putting the new password on a command line or in logs. `secrets/grafana_ro_password` is applied by `db-roles` on every `docker compose up` (no manual `ALTER ROLE` and no volume recreate); recreate `db-roles` and `grafana` (`docker compose up -d --force-recreate --wait db-roles grafana`) so an atomic `mv` replacement cannot leave `db-roles` reading a stale inode and so Grafana copies the rotated secret file and re-provisions `mlflow-ro`.

1. Generate a new secret (`openssl rand -hex 24`) and write it to the matching file under `secrets/`, mode `0600`.
2. Change the role password as the superuser (not needed for `grafana_ro`, which `db-roles` updates automatically). The new value is copied into the container as a private temporary file and read by psql from that file (`\set new_pw` followed by a backtick-quoted `tr`); statement logging is disabled for the session so a failed statement cannot be logged with the password:

   ```bash
   # example for trader_app; do the same for trader_owner / mlflow
   umask 077
   docker compose cp secrets/trader_app_password postgres:/tmp/rotate-pw
   docker compose exec -T postgres sh -c 'chmod 600 /tmp/rotate-pw'
   docker compose exec -T postgres sh -c '
     PGPASSWORD="$(tr -d "\r\n" < /run/pg-secrets/postgres_password)"
     export PGPASSWORD
     exec psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U postgres -d postgres
   ' <<'SQL'
   SET log_statement = 'none';
   SET log_min_error_statement = 'panic';
   \set new_pw `tr -d '\r\n' < /tmp/rotate-pw`
   ALTER ROLE trader_app PASSWORD :'new_pw';
   SQL
   docker compose exec -T postgres rm -f /tmp/rotate-pw
   ```

   The password is never an argument of `psql` or `docker`, and is not echoed.
3. Recreate the services that read the password from the secret files so they use the new value: `docker compose up -d --force-recreate mlflow trader` (after rotating `mlflow_db_password` or `trader_app_password`), `docker compose up -d --force-recreate --wait grafana` after rotating `grafana_admin_password`, and `docker compose up -d --force-recreate --wait db-roles grafana` after rotating `grafana_ro_password` (recreating `db-roles` ensures an atomic `mv` replacement of the secret file cannot leave `db-roles` reading a stale inode). Recreate `postgres` as well when rotating `postgres_password`, `trader_owner_password`, `trader_app_password`, or `mlflow_db_password` so `/run/pg-secrets` is refreshed.
4. Grafana stores the admin password in its own database, so changing `secrets/grafana_admin_password` alone does not change it for an existing volume. Also reset it with `grafana cli admin reset-admin-password`, feeding the new value through stdin rather than a visible argument, or accept that the old password stays valid.
5. Verify with `deploy/verify.sh` and check `docker compose logs` for authentication failures.

Rotating the Postgres superuser password works the same way (`ALTER ROLE postgres PASSWORD ...`) after updating `secrets/postgres_password`. Do not use `docker compose down -v` to "rotate": it destroys all data.

## Roles and privileges

The init script **creates** `trader_owner`, `trader_app`, `mlflow`, and the two databases. It runs no `GRANT`/`REVOKE`/`ALTER DEFAULT PRIVILEGES`: **trader object grants come from the migrations (PR #5)**, the single source of truth. Do not add them to init. `db-roles` (every `up`, as superuser `postgres`) is the only place that creates `grafana_ro` and locks `CONNECT`. On `trader`, `CONNECT` is revoked from `grafana_ro` and `PUBLIC` and granted to `trader_owner` and `trader_app`. On `mlflow`, `CONNECT` and `TEMP` are revoked from `PUBLIC` (and `TEMP` from `grafana_ro`), and `CONNECT` is granted to `mlflow` and `grafana_ro`. The superuser `postgres` bypasses `CONNECT`. The revoke and grant run in one transaction. `grafana_ro` is created by `\gexec` with no password; `ALTER ROLE ... PASSWORD` runs only after `password_encryption=scram-sha-256` and `log_statement=none`.

- `trader_owner` — owns the `trader` database and creates the trader objects. **For migrations only.** Not passed to the `trader` service.
- `trader_app` — what the application uses. The exporter reads the password from the process environment after the trader entrypoint loads `/run/secrets/trader_app_password`, and opens the database from `TRADER_PG_HOST`, `TRADER_PG_PORT`, and `TRADER_PG_DATABASE`. The password is not written into compose, CI, or this document. `trader_app` has no privileges on trader objects until the migrations grant them. After `001_trial_registry.sql` it has `SELECT` on `trial_registry` and `trial_registry_event` and `EXECUTE` on `trial_registry_append` / `trial_registry_event_append` (owner-owned `SECURITY DEFINER` functions); nothing else.
- `mlflow` — owns the separate `mlflow` database (not trader permissions). The tracking server builds `MLFLOW_BACKEND_STORE_URI` at startup from `/run/secrets/mlflow_db_password`. MLflow's alembic creates `runs`, `metrics`, and `params` as this role.
- `grafana_ro` — Grafana's read-only login. `db-roles` creates it if missing and sets the password from `/run/secrets/grafana_ro_password` on every `up` (stored as SCRAM-SHA-256, never the literal), so an existing volume and a password rotation both take effect without recreating the volume. Each up also sets `default_transaction_read_only=on` and `statement_timeout=30s`. It cannot connect to database `trader`. `trader_app` cannot connect to database `mlflow`. On `mlflow`, `mlflow-grants` (after `db-roles` has exited 0 and MLflow is healthy) grants `CONNECT` on `mlflow`, `USAGE` on schema `public`, and `SELECT` on `runs`, `metrics`, and `params` only; if `grafana_ro` is missing it exits with an error that names `db-roles`. No `ALTER DEFAULT PRIVILEGES`. `grafana` depends on `mlflow-grants` with `condition: service_completed_successfully`, so `docker compose up --wait` waits for both one-shots to exit 0 and then for Grafana to become healthy. The `mlflow-ro` datasource password is `$__file{/run/grafana-secrets/grafana_ro_password}` (copied with mode `0400`, owned by `472:0` at Grafana startup), never in `compose.yaml` `environment:` or a literal. Inside `db-roles`, the password is read from `/run/secrets/grafana_ro_password` and substituted into psql via `\getenv`, never as a command-line argument.

**Triggers and append-only guards do not protect against the owner role.** The owner can disable triggers, drop or rewrite tables. Keep `trader_owner` for migrations only, never hand its password to the running application, and treat any use of it as an audited operation.

## Verification

`deploy/verify.sh` checks (secret values are never printed; every check prints `PASS`/`FAIL`, and the exit code is non-zero if any `FAIL`):

1. every long-running service is `healthy`, and the one-shots `db-roles` and `mlflow-grants` have exited 0;
2. **baseline only**, before any migration: as `trader_app`, INSERT, UPDATE, DELETE, TRUNCATE and CREATE TABLE against a probe table created by `trader_owner` fail with `permission denied` (init grants nothing; the probe table is dropped afterwards). This says nothing about `trial_registry`;
3. **real `trial_registry` grants**, after `deploy/migrate.sh` has applied the migrations. As `trader_app`:
   - `SELECT` on both registry tables works;
   - INSERT / UPDATE / DELETE / TRUNCATE on `trial_registry` and `trial_registry_event` fail with `permission denied for table`; DROP TABLE and `ALTER TABLE ... DISABLE TRIGGER ALL` fail with `must be owner of table`; DROP FUNCTION on the append function fails with `must be owner`;
   - `nextval` on both identity sequences, direct calls to `trial_registry_hash` and `trial_registry_json_string`, and CREATE TABLE in `public` fail with `permission denied`;
   - `trial_registry_append` and `trial_registry_event_append` succeed and chain, including under `DateStyle='SQL, DMY'`, `TimeZone='Asia/Tokyo'`, `extra_float_digits=0` (dates are stored as ISO);
   - the repository's Python `verify_trial_chain` / `verify_event_chain` (via `deploy/verify_trial_registry.py`) pass on the whole registry;
   - **negative control**: as `trader_owner`, inside a transaction that is always rolled back, the row triggers are disabled and a stored field is changed; the verifier must then fail with `row hash does not match its fields`. Afterwards the triggers must be enabled again, the chains must verify and the counts must be unchanged;
   - as `trader_owner`, UPDATE / DELETE / TRUNCATE are stopped by the reject triggers;
   - row counts are unchanged by every denied statement and grow by exactly the appended rows (monotonic);
4. the MLflow API responds (and reads its Postgres backend);
5. the Prometheus target `trader` is up;
6. Grafana provisioned datasources, FU-12 `grafana_ro` privilege allowlist, and P2-1c smoke-backtest dashboard verification:
   - provisioned datasources report health `OK` (Prometheus uid `prometheus` and PostgreSQL `mlflow-ro` uid `mlflow-ro`; no `trader` datasource);
   - **FU-12 `grafana_ro` privilege allowlist**: in database `mlflow`, both `information_schema.role_table_grants` and `information_schema.column_privileges` (distinct `(table_schema, table_name, privilege_type)`) for `grantee = 'grafana_ro'` match the exact set `{('public','metrics','SELECT'), ('public','params','SELECT'), ('public','runs','SELECT')}` (any missing or extra table-level or column-level grant fails); `has_database_privilege('grafana_ro', 'mlflow', 'TEMP')` is `false`; `SELECT` on `public.experiments` and `public.tags` is denied; `has_schema_privilege('grafana_ro', 'public', 'CREATE')` is `false` and live `CREATE TABLE` is denied; `default_transaction_read_only` is `on`, writes in a default transaction are rejected as read-only, and `INSERT`/`UPDATE`/`DELETE` on `runs`/`metrics`/`params` under `SET TRANSACTION READ WRITE` are denied by table ACLs; `pg_roles` flags are least-privilege (`rolsuper=f`, `rolcreatedb=f`, `rolcreaterole=f`, `rolbypassrls=f`, `rolreplication=f`, `rolcanlogin=t`); `SHOW statement_timeout` is `30s`; global `pg_default_acl` in `mlflow` has 0 rows; `pg_authid.rolpassword` is a `SCRAM-SHA-256$` verifier; connecting to `trader` is denied for `grafana_ro` and connecting to `mlflow` is denied for `trader_app`;
   - **P2-1c smoke-backtest dashboard**: all `deploy/grafana/dashboards/*.json` files parse cleanly and bind to datasource `mlflow-ro`; Grafana HTTP API `/api/dashboards/uid/smoke-backtest` serves the provisioned dashboard with matching `rawSql`; by default (`VERIFY_SEED_MLFLOW` unset or `!= 1`), `deploy/verify.sh` is **strictly read-only on MLflow** (zero MLflow writes) and executes every `rawSql` query from `deploy/grafana/dashboards/smoke-backtest.json` through Grafana `/api/ds/query` against `mlflow-ro`, asserting HTTP 200 and no query errors. Setting `VERIFY_SEED_MLFLOW=1` opts in to seeding a temporary smoke-schema run in a separate `verify-selftest` experiment (without any `trial_id` tag), asserting the panels return that run's `run_uuid`, 8 metrics, and 12 params, and deleting the run via `POST /api/2.0/mlflow/runs/delete` (guaranteed by an `EXIT` trap even on failure);
7. no password value appears in `docker compose logs` (all 6 secret files);
8. `SHOW hba_file` is `/etc/postgresql/pg_hba.conf`, that file contains no `trust` lines, and unauthenticated `psql -U postgres` is rejected on the local socket and on `127.0.0.1`;
9. no password value appears in `docker compose config` or in container environment from `docker inspect` (including one-shot containers);
10. the running trader image tag equals `${TRADER_IMAGE_TAG}`, and no `:dev` or `:latest` trader image is present.

The registry is append-only by design, so every run of `verify.sh` **adds 2 trials and 2 events** that it cannot remove. Use a throwaway stack (`docker compose down -v` afterwards), not a registry with real data. Denied statements and the owner checks run inside `BEGIN ... ROLLBACK`, so a missing guard cannot alter existing rows.

Host requirements for check 3: `uv` (preferred) or Python >= 3.12, and GNU `stdbuf` (coreutils; used by the repo's `PsqlSession`). Without `uv`, `deploy/verify.sh` uses system `python3`, which must be >= 3.12 (fails on Debian 12's 3.11). No Postgres client is needed on the host: `psql` runs inside the container. Use a unique `COMPOSE_PROJECT_NAME` and free `MLFLOW_HOST_PORT` / `PROMETHEUS_HOST_PORT` / `GRAFANA_HOST_PORT` in `.env` if another stack runs on the same machine.

Manual checks: Grafana at `http://127.0.0.1:3000` (admin user `GRAFANA_ADMIN_USER`, password from `secrets/grafana_admin_password`), MLflow at `http://127.0.0.1:5000`.

## Secrets handling

- Only `.env.example` (empty placeholders, no passwords) is committed. `.env` and `secrets/` are in `.gitignore` and `.dockerignore`.
- Passwords live in local files with mode `0600`. Compose mounts those files at `/run/secrets/<name>`.
- Native `*_FILE` / `$__file{...}` settings are used where the image supports them: `POSTGRES_PASSWORD_FILE`, Grafana `GF_SECURITY_ADMIN_PASSWORD__FILE` (Grafana's suffix is `__FILE`, verified against the 11.6 image), and `$__file{/run/grafana-secrets/grafana_ro_password}` in `mlflow-ro.yml`. Grafana's official process runs as uid 472, so `deploy/grafana/entrypoint.sh` copies both 0600 files to grafana-owned 0400 paths under `/run/grafana-secrets/` and then drops privileges before `run.sh` reads them.
- Services without native file support (`mlflow`, `trader`, Postgres init, `db-roles`, `mlflow-grants`) read `/run/secrets/...` at startup, strip trailing `\r\n`, fail closed on empty or newline-only files, URL-encode passwords that are embedded in URIs, and never print secret values.
- No secret is baked into any image; the trader and MLflow processes run as non-root after startup. Healthchecks use no credentials (`pg_isready`, unauthenticated HTTP endpoints).
- `docker compose config` and `docker inspect` show secret file paths, not password values.
- Images are pinned by tag and digest. The trader image tag is the git SHA in `TRADER_IMAGE_TAG`.

## Alerts (trial_registry)

`deploy/prometheus/rules/trial_registry.yml` holds the alert rules for the append-only trial registry. `prometheus.yml` loads it through `rule_files: /etc/prometheus/rules/*.yml`, and compose mounts `deploy/prometheus/rules` read-only. All rules are `severity: critical`.

| Alert | Expression | `for` | Role |
|---|---|---|---|
| `TrialRegistryRowsBelowMax` | `trader_trial_registry_rows < max_over_time(trader_trial_registry_rows[30d])` | 1m | **Main.** The registry only grows, so any count below its 30 day maximum means rows were deleted or lost. It also catches a drop that happened during a scrape gap of any length under 30 days, and keeps firing until the count is back at the earlier maximum. |
| `TrialRegistryRowsDecreaseObserved` | `increase(trader_trial_registry_rows_decrease_total[1h]) > 0` | 0m | Fast secondary signal from the exporter's drop counter (+1 per observed drop). Blind spots: drops while the exporter was down or across an exporter restart. |
| `TrialRegistryRowsAbsent` | `absent(trader_trial_registry_rows) or absent(trader_trial_registry_rows_decrease_total)` | 5m | The registry is not observed: the gauge or the drop counter is missing (exporter dead, target down, or the row gauge omitted after a failed refresh). While it fires, the two rules above cannot see deletions. |
| `TraderTargetDown` | `up{job="trader"} == 0` | 2m | The Prometheus scrape of the `trader` target fails. A target that answers without the registry series stays `up`, which is what `TrialRegistryRowsAbsent` covers. |

- Metric names come from `docs/metrics_dictionary.yaml` v1.1 and `src/jev_trading_lab/exporter.py` (`trader_` + dictionary name).
- `for: 1m` on the main rule ignores a single bad evaluation; a real drop is still reported within about 75 s (1m plus one 15 s evaluation). The secondary rules fire on the first evaluation.
- Retention stays `--storage.tsdb.retention.time=90d`, longer than the 30d window of the main rule, so the window is fully covered and metric history is kept for 90 days.
- Unit tests: `deploy/prometheus/tests/trial_registry_test.yml`, run by the CI job `prometheus-rules` with `promtool` from the same digest-pinned `prom/prometheus:v3.5.0` image as compose:

  ```bash
  docker run --rm --entrypoint promtool -v "$PWD/deploy/prometheus:/etc/prometheus:ro" \
    prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996 \
    test rules /etc/prometheus/tests/trial_registry_test.yml
  ```

- Test cases: 4 -> 3, 4 -> 2h gap -> 3, monotonic growth, counter increment, absent from the start, series present, series disappears, only the counter disappears, target down, **DB error** (rows stops after 2m while the decrease counter keeps coming: `TrialRegistryRowsAbsent` fires at 12m, because the last sample stays fresh for the 5m lookback; with a stale marker at 3m it fires at 8m), a **7 day gap** (4 -> 7d gap -> 3: `TrialRegistryRowsBelowMax` fires) and a **31 day gap** (it does not fire, because the earlier maximum is outside the 30d window).
- Loaded rules: `curl -s http://127.0.0.1:${PROMETHEUS_HOST_PORT:-9090}/api/v1/rules`.
- A wrong DB role (`current_user` != `trader_app`) breaks exporter startup, while an unavailable DB does not (the exporter keeps serving `/metrics` without `trader_trial_registry_rows` until the DB is back).
- **Alertmanager is not included yet.** Firing alerts are visible in the Prometheus UI (`/alerts`) and API only; there is no notification routing.

## Teardown and rollback

```bash
docker compose down        # stops and removes containers/network; KEEPS data volumes
docker compose down -v     # WARNING: also DELETES all volumes: Postgres data, MLflow artifacts,
                           # Prometheus history, Grafana state. Irreversible.
```

Rollback of a bad change: `git checkout` the previous commit, then `docker compose up -d --build` (data volumes are untouched unless you used `-v`). Back up first (`docker compose exec postgres pg_dump ...`) before anything that touches volumes.

## Not yet covered

- A clean-VM rehearsal of this stack under libvirt comes later; the timings and checks above were run on the developer PC.
- Additional Prometheus/strategy dashboard panels beyond the provisioned `smoke-backtest` dashboard, TLS and reverse proxy, backups/restore drills, and Alertmanager. The trader process serves `/metrics` on 9108.
- A CI job that runs `deploy/verify.sh` against a compose stack (the `trial-registry` CI job only tests the migration against a plain Postgres service).
