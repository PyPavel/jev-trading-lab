# Docker Compose stack (P1 skeleton)

Local stack for the trading lab: **postgres 16**, **mlflow**, **prometheus**, **grafana** and the **trader** metrics process. Everything is defined in `compose.yaml`. Non-secret configuration comes from `.env`. Passwords come from local Compose secret files, never from environment variables and never from git.

| Service | Purpose | Host port (127.0.0.1 only) |
|---|---|---|
| `postgres` | DB `trader` (owner role `trader_owner`, app role `trader_app`) and DB `mlflow` (role `mlflow`) | none (use `docker compose exec postgres psql`) |
| `mlflow` | Tracking server; Postgres backend store, artifacts in the `mlflow-artifacts` volume | 5000 (`MLFLOW_HOST_PORT`) |
| `prometheus` | Scrapes `trader:9108/metrics` | 9090 (`PROMETHEUS_HOST_PORT`) |
| `grafana` | Provisioned Prometheus datasource (uid `prometheus`), empty "Jev Trading Lab" dashboard folder | 3000 (`GRAFANA_HOST_PORT`) |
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
openssl rand -hex 24 > secrets/grafana_admin_password
chmod 600 secrets/*

docker compose config -q    # fails closed if TRADER_IMAGE_TAG or a secret file is missing
docker compose up -d --build --wait
deploy/verify.sh    # applies the migrations (deploy/migrate.sh), then checks them
```

`TRADER_IMAGE_TAG` is required. Compose refuses to fall back to `:dev` or `:latest`. The image is tagged `jev-trading-lab/trader:<git-sha>`.

Secret files live under `${SECRETS_DIR:-./secrets}` and are mounted at `/run/secrets/<name>`. Create each file with mode `0600`. Never commit the `secrets/` directory or any password file.

Target: under 15 minutes on a clean machine (first start pulls images and builds two small ones).

> The Postgres init script (`deploy/postgres/init/10-roles-and-databases.sh`) runs **only on an empty data volume**. Changing a password file later does not change the role's password; rotate it with `ALTER ROLE` (as `postgres`) or recreate the volume (destroys data).

## Postgres authentication

Postgres is initialized with `scram-sha-256` for both local (Unix socket) and host (TCP) connections:

- `POSTGRES_HOST_AUTH_METHOD: scram-sha-256`
- `POSTGRES_INITDB_ARGS: --auth-host=scram-sha-256 --auth-local=scram-sha-256`
- mounted read-only `deploy/postgres/pg_hba.conf` at `/etc/postgresql/pg_hba.conf`, selected with `hba_file=/etc/postgresql/pg_hba.conf`

`POSTGRES_HOST_AUTH_METHOD` applies only on a fresh `initdb`. The mounted `hba_file` is what the running server uses, including after an upgrade of an existing volume, so leftover `trust` rules in `$PGDATA/pg_hba.conf` are not active. The active file contains no `trust` lines. `psql -U postgres` without a password is rejected on the socket and on `127.0.0.1`. Healthchecks stay credential-free: `pg_isready` never sends a password. Role passwords created by the init script use `password_encryption = scram-sha-256`. Empty secret files fail closed at container start.

The official Postgres image reads the superuser password from `POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password`. Init scripts read the role passwords from files (via `\getenv` after loading those files) with statement logging disabled.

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

The init script runs **only on an empty data volume**, so editing a secret file later does not change any role's password. Rotate with `ALTER ROLE`, without putting the new password on a command line or in logs:

1. Generate a new secret (`openssl rand -hex 24`) and write it to the matching file under `secrets/`, mode `0600`.
2. Change the role password as the superuser. The new value is copied into the container as a private temporary file and read by psql from that file (`\set new_pw` followed by a backtick-quoted `cat`); statement logging is disabled for the session so a failed statement cannot be logged with the password:

   ```bash
   # example for trader_app; do the same for trader_owner / mlflow
   umask 077
   docker compose cp secrets/trader_app_password postgres:/tmp/rotate-pw
   docker compose exec -T postgres sh -c 'chmod 600 /tmp/rotate-pw'
   docker compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
   SET log_statement = 'none';
   SET log_min_error_statement = 'panic';
   \set new_pw `tr -d '\n' < /tmp/rotate-pw`
   ALTER ROLE trader_app PASSWORD :'new_pw';
   SQL
   docker compose exec -T postgres rm -f /tmp/rotate-pw
   ```

   The password is never an argument of `psql` or `docker`, and is not echoed. The superuser session itself needs a password: run the `ALTER ROLE` from a shell that has already loaded `PGPASSWORD` from `/run/pg-secrets` or from `POSTGRES_PASSWORD_FILE`, or use `docker compose exec` after the entrypoint has started the server (the official image does not leave `POSTGRES_PASSWORD` in the container config).
3. Recreate the services that read the password from the secret files so they use the new value: `docker compose up -d --force-recreate mlflow trader` (after rotating `mlflow_db_password` or `trader_app_password`), and `docker compose up -d --force-recreate grafana` after rotating `grafana_admin_password`. Recreate `postgres` as well so `/run/pg-secrets` is refreshed.
4. Grafana stores the admin password in its own database, so changing the secret file alone does not change it for an existing volume. Also reset it with `grafana cli admin reset-admin-password`, feeding the new value through stdin rather than a visible argument, or accept that the old password stays valid.
5. Verify with `deploy/verify.sh` and check `docker compose logs` for authentication failures.

Rotating the Postgres superuser password works the same way (`ALTER ROLE postgres PASSWORD ...`) after updating `secrets/postgres_password`. Do not use `docker compose down -v` to "rotate": it destroys all data.

The rotation `psql` invocation above still needs an authenticated superuser session. With `scram-sha-256`, load the current superuser password inside the container first:

```bash
docker compose exec -T postgres sh -c '
  PGPASSWORD="$(cat /run/secrets/postgres_password)"
  export PGPASSWORD
  exec psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U postgres -d postgres
' <<'SQL'
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
\set new_pw `tr -d '\n' < /tmp/rotate-pw`
ALTER ROLE trader_app PASSWORD :'new_pw';
SQL
```

## Roles and privileges

The init script only **creates** roles and databases. It runs no `GRANT`/`REVOKE`/`ALTER DEFAULT PRIVILEGES` on trader objects: **all trader grants come from the migrations (PR #5)**, the single source of truth for permissions. Do not add grants here.

- `trader_owner` — owns the `trader` database and creates the trader objects. **For migrations only.** Not passed to the `trader` service.
- `trader_app` — what the application uses. The exporter reads the password from the process environment after the trader entrypoint loads `/run/secrets/trader_app_password`, and opens the database from `TRADER_PG_HOST`, `TRADER_PG_PORT`, and `TRADER_PG_DATABASE`. The password is not written into compose, CI, or this document. `trader_app` has no privileges on trader objects until the migrations grant them. After `001_trial_registry.sql` it has `SELECT` on `trial_registry` and `trial_registry_event` and `EXECUTE` on `trial_registry_append` / `trial_registry_event_append` (owner-owned `SECURITY DEFINER` functions); nothing else.
- `mlflow` — owns the separate `mlflow` database (not trader permissions). The tracking server builds `MLFLOW_BACKEND_STORE_URI` at startup from `/run/secrets/mlflow_db_password`.

**Triggers and append-only guards do not protect against the owner role.** The owner can disable triggers, drop or rewrite tables. Keep `trader_owner` for migrations only, never hand its password to the running application, and treat any use of it as an audited operation.

## Verification

`deploy/verify.sh` checks (secret values are never printed; every check prints `PASS`/`FAIL`, and the exit code is non-zero if any `FAIL`):

1. all services are `healthy`;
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
6. Grafana's provisioned datasource reports health `OK` (no dashboard panels are provisioned yet);
7. no password value appears in `docker compose logs`;
8. `SHOW hba_file` is `/etc/postgresql/pg_hba.conf`, that file contains no `trust` lines, and unauthenticated `psql -U postgres` is rejected on the local socket and on `127.0.0.1`;
9. no password value appears in `docker compose config` or in container environment from `docker inspect`;
10. the running trader image tag equals `${TRADER_IMAGE_TAG}`.

The registry is append-only by design, so every run of `verify.sh` **adds 2 trials and 2 events** that it cannot remove. Use a throwaway stack (`docker compose down -v` afterwards), not a registry with real data. Denied statements and the owner checks run inside `BEGIN ... ROLLBACK`, so a missing guard cannot alter existing rows.

Host requirements for check 3: `uv` (preferred) or Python >= 3.12, and GNU `stdbuf` (coreutils; used by the repo's `PsqlSession`). Without `uv`, `deploy/verify.sh` uses system `python3`, which must be >= 3.12 (fails on Debian 12's 3.11). No Postgres client is needed on the host: `psql` runs inside the container. Use a unique `COMPOSE_PROJECT_NAME` and free `MLFLOW_HOST_PORT` / `PROMETHEUS_HOST_PORT` / `GRAFANA_HOST_PORT` in `.env` if another stack runs on the same machine.

Manual checks: Grafana at `http://127.0.0.1:3000` (admin user `GRAFANA_ADMIN_USER`, password from `secrets/grafana_admin_password`), MLflow at `http://127.0.0.1:5000`.

## Secrets handling

- Only `.env.example` (empty placeholders, no passwords) is committed. `.env` and `secrets/` are in `.gitignore` and `.dockerignore`.
- Passwords live in local files with mode `0600`. Compose mounts those files at `/run/secrets/<name>`.
- Native `*_FILE` settings are used where the image supports them: `POSTGRES_PASSWORD_FILE` and Grafana `GF_SECURITY_ADMIN_PASSWORD__FILE` (Grafana's suffix is `__FILE`, verified against the 11.6 image). Grafana's official process runs as uid 472, so a small entrypoint copies the 0600 file to a grafana-owned path and then drops privileges before `run.sh` reads it.
- Services without native file support (`mlflow`, `trader`, Postgres init) read `/run/secrets/...` at startup, strip a trailing newline, URL-encode passwords that are embedded in URIs, and never print secret values.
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
- Dashboard panels, TLS and reverse proxy, backups/restore drills, and Alertmanager. The trader process serves `/metrics` on 9108.
- A CI job that runs `deploy/verify.sh` against a compose stack (the `trial-registry` CI job only tests the migration against a plain Postgres service).
