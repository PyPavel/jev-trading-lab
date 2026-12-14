# Docker Compose stack (P1 skeleton)

Local stack for the trading lab: **postgres 16**, **mlflow**, **prometheus**, **grafana** and a **trader** placeholder. Everything is defined in `compose.yaml`; configuration is **environment only** (no defaults for any secret).

| Service | Purpose | Host port (127.0.0.1 only) |
|---|---|---|
| `postgres` | DB `trader` (owner role `trader_owner`, app role `trader_app`) and DB `mlflow` (role `mlflow`) | none (use `docker compose exec postgres psql`) |
| `mlflow` | Tracking server; Postgres backend store, artifacts in the `mlflow-artifacts` volume | 5000 (`MLFLOW_HOST_PORT`) |
| `prometheus` | Scrapes `trader:9108/metrics` | 9090 (`PROMETHEUS_HOST_PORT`) |
| `grafana` | Provisioned Prometheus datasource (uid `prometheus`), empty "Jev Trading Lab" dashboard folder | 3000 (`GRAFANA_HOST_PORT`) |
| `trader` | Built from `Dockerfile`. **Placeholder** command: runs `jev-lab --help`, then serves an empty `/metrics` on 9108. Replace `CMD` when the real service/exporter exists. | none |

## Bring-up

```bash
cp .env.example .env        # .env is gitignored; never commit it
chmod 600 .env
# fill in every empty value; generate each secret separately, e.g.: openssl rand -hex 24
# (use hex/alphanumeric: the passwords are embedded in connection URLs)
docker compose config -q    # fails closed if any required variable is missing/empty
docker compose up -d --build --wait
deploy/verify.sh
```

Target: under 15 minutes on a clean machine (first start pulls images and builds two small ones).

> The Postgres init script (`deploy/postgres/init/10-roles-and-databases.sh`) runs **only on an empty data volume**. Changing a password in `.env` later does not change the role's password; rotate it with `ALTER ROLE` (as `postgres`) or recreate the volume (destroys data).

## Password rotation

The init script runs **only on an empty data volume**, so editing `.env` later does not change any role's password. Rotate with `ALTER ROLE`, without putting the new password on a command line or in logs:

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
3. Recreate the services that read the password from the environment so they use the new value: `docker compose up -d --force-recreate mlflow trader` (after rotating `MLFLOW_DB_PASSWORD` or `TRADER_APP_PASSWORD`), and `docker compose up -d --force-recreate grafana` after rotating `GRAFANA_ADMIN_PASSWORD`.
4. Grafana stores the admin password in its own database, so changing `GF_SECURITY_ADMIN_PASSWORD` alone does not change it for an existing volume. Also reset it with `grafana cli admin reset-admin-password`, feeding the new value through stdin/environment rather than a visible argument, or accept that the old password stays valid.
5. Verify with `deploy/verify.sh` and check `docker compose logs` for authentication failures.

Rotating `POSTGRES_SUPERUSER_PASSWORD` works the same way (`ALTER ROLE postgres PASSWORD ...`). Do not use `docker compose down -v` to "rotate": it destroys all data.

## Roles and privileges

The init script only **creates** roles and databases. It runs no `GRANT`/`REVOKE`/`ALTER DEFAULT PRIVILEGES` on trader objects: **all trader grants come from the migrations (PR #5)**, the single source of truth for permissions. Do not add grants here.

- `trader_owner` — owns the `trader` database and creates the trader objects. **For migrations only.** Not passed to the `trader` service.
- `trader_app` — what the application uses (`TRADER_PG_DSN`). It has no privileges on trader objects until the migrations grant them; the intended design is SELECT + EXECUTE only, with writes through owner-owned `SECURITY DEFINER` functions created by PR #5's migrations.
- `mlflow` — owns the separate `mlflow` database (not trader permissions).

**Triggers and append-only guards do not protect against the owner role.** The owner can disable triggers, drop or rewrite tables. Keep `trader_owner` for migrations only, never hand its password to the running application, and treat any use of it as an audited operation.

## Verification

`deploy/verify.sh` checks (secret values are never printed):

1. all services are `healthy`;
2. **baseline only**: as `trader_app`, INSERT, UPDATE, DELETE, TRUNCATE and CREATE TABLE against a probe table created by `trader_owner` fail with `permission denied` (no grants exist at init time; the probe table is dropped afterwards). This does not prove the privileges on `trial_registry`. The real check comes after the PR #5 migrations are applied: a direct INSERT into `trial_registry` as `trader_app` must get `permission denied`, and the write-function call must succeed;
3. the MLflow API responds (and reads its Postgres backend);
4. the Prometheus target `trader` is up;
5. Grafana's provisioned datasource reports health `OK` (the placeholder trader serves no series yet, so dashboards are empty);
6. no password value appears in `docker compose logs`.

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

- Metric names come from `docs/metrics_dictionary.yaml` v1.1 and `src/jev_trading_lab/exporter.py` (`trader_` + dictionary name).
- `for: 1m` on the main rule ignores a single bad evaluation; a real drop is still reported within about 75 s (1m plus one 15 s evaluation). The secondary rules fire on the first evaluation.
- Retention is `--storage.tsdb.retention.time=30d` (was 90d), which matches the 30d window of the main rule. Samples older than 30 days are not available to `max_over_time`.
- Unit tests: `deploy/prometheus/tests/trial_registry_test.yml`, run by the CI job `prometheus-rules` with `promtool` from the same digest-pinned `prom/prometheus:v3.5.0` image as compose:

  ```bash
  docker run --rm --entrypoint promtool -v "$PWD/deploy/prometheus:/etc/prometheus:ro" \
    prom/prometheus:v3.5.0@sha256:63805ebb8d2b3920190daf1cb14a60871b16fd38bed42b857a3182bc621f4996 \
    test rules /etc/prometheus/tests/trial_registry_test.yml
  ```

- Loaded rules: `curl -s http://127.0.0.1:${PROMETHEUS_HOST_PORT:-9090}/api/v1/rules`.
- **Known gap:** the `trader` container still serves an empty placeholder `/metrics`, because the phase-1 exporter is not wired into compose. Prometheus therefore does not scrape `trader_trial_registry_rows` yet, and these alerts cannot fire until the exporter runs in the stack.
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
- The trader service and Prometheus exporter (placeholder only; the exporter from #8 is not wired into compose), Alertmanager, dashboards, TLS and reverse proxy, backups/restore drills.
