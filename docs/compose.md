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

## Roles and privileges

The init script only **creates** roles and databases. It runs no `GRANT`/`REVOKE`/`ALTER DEFAULT PRIVILEGES` on trader objects: **all trader grants come from the migrations (PR #5)**, the single source of truth for permissions. Do not add grants here.

- `trader_owner` — owns the `trader` database and creates the trader objects. **For migrations only.** Not passed to the `trader` service.
- `trader_app` — what the application uses (`TRADER_PG_DSN`). It has no privileges on trader objects until the migrations grant them; the intended design is SELECT + EXECUTE only, with writes through owner-owned `SECURITY DEFINER` functions created by PR #5's migrations.
- `mlflow` — owns the separate `mlflow` database (not trader permissions).

**Triggers and append-only guards do not protect against the owner role.** The owner can disable triggers, drop or rewrite tables. Keep `trader_owner` for migrations only, never hand its password to the running application, and treat any use of it as an audited operation.

## Verification

`deploy/verify.sh` checks (secret values are never printed):

1. all services are `healthy`;
2. as `trader_app`: INSERT, UPDATE, DELETE, TRUNCATE and CREATE TABLE against a probe table created by `trader_owner` fail with `permission denied` (no grants exist at init time; the probe table is dropped afterwards);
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

## Teardown and rollback

```bash
docker compose down        # stops and removes containers/network; KEEPS data volumes
docker compose down -v     # WARNING: also DELETES all volumes: Postgres data, MLflow artifacts,
                           # Prometheus history, Grafana state. Irreversible.
```

Rollback of a bad change: `git checkout` the previous commit, then `docker compose up -d --build` (data volumes are untouched unless you used `-v`). Back up first (`docker compose exec postgres pg_dump ...`) before anything that touches volumes.

## Not yet covered

- A clean-VM rehearsal of this stack under libvirt comes later; the timings and checks above were run on the developer PC.
- The trader service and Prometheus exporter (placeholder only), dashboards, TLS and reverse proxy, backups/restore drills.
