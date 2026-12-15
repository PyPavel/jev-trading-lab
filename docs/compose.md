# Docker Compose stack (P1 skeleton)

Local stack for the trading lab: **postgres 16**, **db-roles** (one-shot), **mlflow**, **mlflow-grants** (one-shot), **prometheus**, **grafana** and the **trader** metrics process. Everything is defined in `compose.yaml`; configuration is **environment only** (no defaults for any secret).

| Service | Purpose | Host port (127.0.0.1 only) |
|---|---|---|
| `postgres` | DB `trader` (owner role `trader_owner`, app role `trader_app`) and DB `mlflow` (role `mlflow`). Init does not create `grafana_ro`. | none (use `docker compose exec postgres psql`) |
| `db-roles` | One-shot, every `up`, after Postgres is healthy. Connects as `postgres`. Creates `grafana_ro` if missing (no password in that statement) and sets its password from `GRAFANA_RO_PASSWORD` as SCRAM-SHA-256. Sets `default_transaction_read_only=on` and `statement_timeout=30s`. Revokes `CONNECT` on `trader` from `grafana_ro` and `PUBLIC` (grants `trader_owner`, `trader_app`) and on `mlflow` from `PUBLIC` (grants `mlflow`, `grafana_ro`). Exits 0. | none |
| `mlflow` | Tracking server; Postgres backend store, artifacts in the `mlflow-artifacts` volume | 5000 (`MLFLOW_HOST_PORT`) |
| `mlflow-grants` | One-shot. After MLflow is healthy and `db-roles` has exited 0, connects as `mlflow` and grants `grafana_ro` `CONNECT` on database `mlflow`, `USAGE` on schema `public`, and `SELECT` on `runs`, `metrics`, and `params`. Exits 0. Idempotent; `docker compose up` runs it again. | none |
| `prometheus` | Scrapes `trader:9108/metrics` | 9090 (`PROMETHEUS_HOST_PORT`) |
| `grafana` | Prometheus datasource (uid `prometheus`) and PostgreSQL datasource `mlflow-ro` (uid `mlflow-ro`, database `mlflow`, user `grafana_ro`). No `trader` datasource. Empty "Jev Trading Lab" dashboard folder. | 3000 (`GRAFANA_HOST_PORT`) |
| `trader` | Built from `Dockerfile`. Runs `python -m jev_trading_lab.exporter` and serves `/metrics` on 9108. `TRADER_APP_PASSWORD` is passed in the environment, the same way as `TRADER_OWNER_PASSWORD`. | none |

## Bring-up

```bash
cp .env.example .env        # .env is gitignored; never commit it
chmod 600 .env
# fill in every empty value; generate each secret separately, e.g.: openssl rand -hex 24
# (use hex/alphanumeric: the passwords are embedded in connection URLs)
docker compose config -q    # fails closed if any required variable is missing/empty
docker compose up -d --build --wait
deploy/verify.sh    # applies the migrations (deploy/migrate.sh), then checks them
```

Upgrade an existing stack with plain `docker compose up -d --build --wait`; never `docker compose down -v` on a volume with live data (the trial registry is append-only).

Target: under 15 minutes on a clean machine (first start pulls images and builds two small ones).

> The Postgres init script (`deploy/postgres/init/10-roles-and-databases.sh`) runs **only on an empty data volume**. Changing `POSTGRES_SUPERUSER_PASSWORD`, `TRADER_OWNER_PASSWORD`, `TRADER_APP_PASSWORD`, or `MLFLOW_DB_PASSWORD` later does not change that role's password; rotate those with `ALTER ROLE` (as `postgres`) or recreate the volume (destroys data). `grafana_ro` is not in that set: `db-roles` creates it and sets its password on every `docker compose up`.

## Migrations

`deploy/migrate.sh` applies `migrations/*.sql` in filename order to the `trader` database **as `trader_owner`**, inside the running `postgres` container (the stack must be up and healthy):

```bash
deploy/migrate.sh
```

- Each file runs in **one transaction** together with the `INSERT` that records it (`psql -1`, `ON_ERROR_STOP=1`): a failing file leaves nothing applied and nothing recorded.
- Applied files are tracked in `schema_migrations(filename, sha256, applied_at)`, a table owned by `trader_owner` with no grant to `trader_app` or `PUBLIC`. Re-running skips applied files, so the script is safe to repeat even though the SQL itself (`CREATE TABLE`) is not idempotent. If an applied file's content changed, the script **fails** instead of silently skipping it: add a new numbered migration instead of editing an old one.
- File names must match `NNN_name.sql` (three digits, lowercase).
- The owner password is read **inside the container** from its own environment (`TRADER_OWNER_PASSWORD`, set by `compose.yaml`). It is never an argument of `docker`/`psql` and is never printed; the script does not read `.env`.
- There is no automatic down-migration. To roll back, restore from a backup or recreate the volume (`docker compose down -v`, destroys data).

## Password rotation

The init script runs **only on an empty data volume**, so editing `.env` later does not change the `postgres`, `trader_owner`, `trader_app`, or `mlflow` password. Rotate those with `ALTER ROLE`, without putting the new password on a command line or in logs. `GRAFANA_RO_PASSWORD` is applied by `db-roles` on the next `docker compose up` (the role is created if the volume predates it). That same `up` recreates Grafana when the variable changed, so the `mlflow-ro` datasource uses the new password. No manual `ALTER ROLE` and no volume recreate for `grafana_ro`.

1. Generate a new secret (`openssl rand -hex 24`; hex/alphanumeric, because passwords are embedded in connection URLs) and put it in the matching variable of `.env`.
2. Change the role password as the superuser. The new value is copied into the container as a private temporary file and read by psql from that file (`\set new_pw` followed by a backtick-quoted `cat`); statement logging is disabled for the session so a failed statement cannot be logged with the password:

   ```bash
   # example for trader_app; do the same for trader_owner / mlflow (MLFLOW_DB_PASSWORD)
   umask 077
   sed -n 's/^TRADER_APP_PASSWORD=//p' .env > .rotate-pw
   docker compose cp .rotate-pw postgres:/tmp/rotate-pw
   rm -f .rotate-pw
   docker compose exec -T postgres sh -c 'chmod 600 /tmp/rotate-pw'
   docker compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
   SET log_statement = 'none';
   SET log_min_error_statement = 'panic';
   \set new_pw `cat /tmp/rotate-pw`
   ALTER ROLE trader_app PASSWORD :'new_pw';
   SQL
   docker compose exec -T postgres rm -f /tmp/rotate-pw
   ```

   The password is never an argument of `psql` or `docker`, and is not echoed. `.rotate-pw` is a temporary file in the repo directory: delete it (the commands above do) and never commit it.
3. Recreate the services that read the password from the environment so they use the new value: `docker compose up -d --force-recreate mlflow trader` (after rotating `MLFLOW_DB_PASSWORD` or `TRADER_APP_PASSWORD`), and `docker compose up -d --force-recreate grafana` after rotating `GRAFANA_ADMIN_PASSWORD`. Rotating `MLFLOW_DB_PASSWORD` is also what `mlflow-grants` uses to connect as `mlflow`; the next `docker compose up` runs that one-shot again. For `GRAFANA_RO_PASSWORD`, `docker compose up -d --wait` is enough.
4. Grafana stores the admin password in its own database, so changing `GF_SECURITY_ADMIN_PASSWORD` alone does not change it for an existing volume. Also reset it with `grafana cli admin reset-admin-password`, feeding the new value through stdin/environment rather than a visible argument, or accept that the old password stays valid.
5. Verify with `deploy/verify.sh` and check `docker compose logs` for authentication failures.

Rotating `POSTGRES_SUPERUSER_PASSWORD` works the same way (`ALTER ROLE postgres PASSWORD ...`). Do not use `docker compose down -v` to "rotate": it destroys all data.

## Roles and privileges

The init script **creates** `trader_owner`, `trader_app`, `mlflow`, and the two databases. It runs no `GRANT`/`REVOKE`/`ALTER DEFAULT PRIVILEGES`: **trader object grants come from the migrations (PR #5)**, the single source of truth. Do not add them to init. `db-roles` (every `up`, as superuser `postgres`) is the only place that creates `grafana_ro` and locks `CONNECT`. On `trader`, `CONNECT` is revoked from `grafana_ro` and `PUBLIC` and granted to `trader_owner` and `trader_app`. On `mlflow`, `CONNECT` is revoked from `PUBLIC` and granted to `mlflow` and `grafana_ro`. The superuser `postgres` bypasses `CONNECT`. The revoke and grant run in one transaction. `grafana_ro` is created by `\gexec` with no password; `ALTER ROLE ... PASSWORD` runs only after `password_encryption=scram-sha-256` and `log_statement=none`.

- `trader_owner` — owns the `trader` database and creates the trader objects. **For migrations only.** Not passed to the `trader` service.
- `trader_app` — what the application uses. The exporter reads `TRADER_APP_PASSWORD` from the environment, the same way `deploy/migrate.sh` reads `TRADER_OWNER_PASSWORD`, and opens the database from `TRADER_PG_HOST`, `TRADER_PG_PORT`, and `TRADER_PG_DATABASE`. The password is not written into compose, CI, or this document. `trader_app` has no privileges on trader objects until the migrations grant them. After `001_trial_registry.sql` it has `SELECT` on `trial_registry` and `trial_registry_event` and `EXECUTE` on `trial_registry_append` / `trial_registry_event_append` (owner-owned `SECURITY DEFINER` functions); nothing else.
- `mlflow` — owns the separate `mlflow` database (not trader permissions). MLflow's alembic creates `runs`, `metrics`, and `params` as this role.
- `grafana_ro` — Grafana's read-only login. `db-roles` creates it if missing and sets the password from `GRAFANA_RO_PASSWORD` on every `up` (stored as SCRAM-SHA-256, never the literal), so an existing volume and a password rotation both take effect without recreating the volume. Each up also sets `default_transaction_read_only=on` and `statement_timeout=30s`. It cannot connect to database `trader`. `trader_app` cannot connect to database `mlflow`. On `mlflow`, `mlflow-grants` (after `db-roles` has exited 0 and MLflow is healthy) grants `USAGE` on schema `public` and `SELECT` on `runs`, `metrics`, and `params` only; if `grafana_ro` is missing it exits with an error that names `db-roles`. No `ALTER DEFAULT PRIVILEGES`. `grafana` depends on `mlflow-grants` with `condition: service_completed_successfully`, so `docker compose up --wait` waits for both one-shots to exit 0 and then for Grafana to become healthy. The `mlflow-ro` datasource password is `$__env{GRAFANA_RO_PASSWORD}` in provisioning, not a literal. The password is passed into psql with `\getenv` and is not a command-line argument.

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
6. Grafana's provisioned datasources report health `OK`: Prometheus (uid `prometheus`) and PostgreSQL `mlflow-ro` (uid `mlflow-ro`). No dashboard panels are provisioned yet, and there is no `trader` datasource;
7. no password value appears in `docker compose logs` (including `GRAFANA_RO_PASSWORD`);
8. as `grafana_ro`, a panel-style query that joins `runs` and `metrics` on `run_uuid` succeeds (zero rows is success; an MLflow upgrade that changes those columns fails this check);
9. as `grafana_ro`, `INSERT` into `runs` inside a transaction fails with `cannot execute INSERT in a read-only transaction`; `SHOW statement_timeout` is `30s`; `pg_authid.rolpassword` starts with `SCRAM-SHA-256$` and is not the password; connecting to database `trader` fails with `permission denied for database "trader"`; as `trader_app`, connecting to database `mlflow` fails the same way.

The registry is append-only by design, so every run of `verify.sh` **adds 2 trials and 2 events** that it cannot remove. Use a throwaway stack (`docker compose down -v` afterwards), not a registry with real data. Denied statements and the owner checks run inside `BEGIN ... ROLLBACK`, so a missing guard cannot alter existing rows.

Host requirements for check 3: `uv` (preferred) or Python >= 3.12, and GNU `stdbuf` (coreutils; used by the repo's `PsqlSession`). No Postgres client is needed on the host: `psql` runs inside the container. Use a unique `COMPOSE_PROJECT_NAME` and free `MLFLOW_HOST_PORT` / `PROMETHEUS_HOST_PORT` / `GRAFANA_HOST_PORT` in `.env` if another stack runs on the same machine.

Manual checks: Grafana at `http://127.0.0.1:3000` (admin user `GRAFANA_ADMIN_USER`, password from `.env`), MLflow at `http://127.0.0.1:5000`.

## Secrets handling

- Only `.env.example` (empty placeholders) is committed; `.env` is in `.gitignore` and `.dockerignore`.
- No secret is baked into any image; the trader and MLflow images run as non-root. Healthchecks use no credentials (`pg_isready`, unauthenticated HTTP endpoints).
- Passwords are visible to the container they configure (`docker inspect` shows container env to anyone with Docker access on the host). Docker secrets files are the next hardening step.
- Images are pinned by tag and digest.

## Alerts (trial_registry)

`deploy/prometheus/rules/trial_registry.yml` holds the alert rules for the append-only trial registry. `prometheus.yml` loads it through `rule_files: /etc/prometheus/rules/*.yml`, and compose mounts `deploy/prometheus/rules` read-only. All rules are `severity: critical`.

| Alert | Expression | `for` | Role |
|---|---|---|---|
| `TrialRegistryRowsBelowMax` | `trader_trial_registry_rows < max_over_time(trader_trial_registry_rows[30d])` | 1m | **Main.** The registry only grows, so any count below its 30 day maximum means rows were deleted or lost. It also catches a drop that happened during a scrape gap of any length under 30 days, and keeps firing until the count is back at the earlier maximum. |
| `TrialRegistryRowsDropped` | `delta(trader_trial_registry_rows[10m]) < 0` | 0m | Fast secondary signal. Blind spot: a drop across a gap longer than 10 minutes. |
| `TrialRegistryRowsDecreaseObserved` | `increase(trader_trial_registry_rows_decrease_total[1h]) > 0` | 0m | Fast secondary signal from the exporter's drop counter (+1 per observed drop). Blind spots: drops while the exporter was down or across an exporter restart. |
| `TrialRegistryRowsAbsent` | `absent(trader_trial_registry_rows) or absent(trader_trial_registry_rows_decrease_total)` | 5m | The registry is not observed: the gauge or the drop counter is missing (exporter dead, target down, or the row gauge omitted after a failed refresh). While it fires, the three rules above cannot see deletions. |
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
- Dashboard panels, TLS and reverse proxy, backups/restore drills, and Alertmanager. The trader process serves `/metrics` on 9108.
- A CI job that runs `deploy/verify.sh` against a compose stack (the `trial-registry` CI job only tests the migration against a plain Postgres service).
