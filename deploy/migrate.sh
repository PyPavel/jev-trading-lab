#!/usr/bin/env bash
# Applies migrations/*.sql, in filename order, to the compose "trader" database
# as trader_owner. Each file runs in ONE transaction (psql -1, ON_ERROR_STOP),
# together with the INSERT that records it in schema_migrations, so a file is
# either fully applied and recorded, or not applied at all. Applied files are
# skipped; a recorded file whose content changed is an error (no silent drift).
#
# The owner password is read INSIDE the postgres container from the Compose
# secret copied to /run/pg-secrets/trader_owner_password. It is never an
# argument of docker or psql, and never printed; this script needs no .env.
#
# Usage: deploy/migrate.sh   (repo root; the stack must be up and healthy)
set -euo pipefail
cd "$(dirname "$0")/.."

owner_psql() {
  # sh -c '...' sh "$@": the extra arguments become psql's arguments.
  docker compose exec -T postgres sh -c \
    'pwfile=/run/pg-secrets/trader_owner_password
     if [ ! -r "$pwfile" ]; then
       echo "migrate: owner password secret is missing or unreadable" >&2
       exit 1
     fi
     PGPASSWORD="$(cat "$pwfile")"
     export PGPASSWORD
     exec psql -X -q -h 127.0.0.1 -U trader_owner -d trader -v ON_ERROR_STOP=1 "$@"' \
    sh "$@"
}

# Owned by trader_owner (the creator). Nothing is granted to trader_app or PUBLIC.
owner_psql -f - <<'SQL'
SET client_min_messages = warning;
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename text PRIMARY KEY,
    sha256 text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON TABLE schema_migrations FROM PUBLIC;
SQL

applied=0
skipped=0
while IFS= read -r path; do
  name="$(basename "$path")"
  if ! [[ "$name" =~ ^[0-9]{3}_[a-z0-9_]+\.sql$ ]]; then
    echo "migrate: refusing unexpected file name: $name" >&2
    exit 1
  fi
  sum="$(sha256sum "$path" | cut -d' ' -f1)"
  recorded="$(owner_psql -tA -v "fname=$name" -f - <<'SQL'
SELECT sha256 FROM schema_migrations WHERE filename = :'fname';
SQL
)"
  if [ -n "$recorded" ]; then
    if [ "$recorded" != "$sum" ]; then
      echo "migrate: $name was applied with different content (recorded sha256 $recorded, file $sum)" >&2
      exit 1
    fi
    echo "migrate: skip  $name (already applied)"
    skipped=$((skipped + 1))
    continue
  fi
  {
    cat "$path"
    printf '\nINSERT INTO schema_migrations (filename, sha256) VALUES (:'"'"'fname'"'"', :'"'"'fsha'"'"');\n'
  } | owner_psql -1 -v "fname=$name" -v "fsha=$sum" -f -
  echo "migrate: apply $name"
  applied=$((applied + 1))
done < <(printf '%s\n' migrations/*.sql | LC_ALL=C sort)

echo "migrate: done ($applied applied, $skipped skipped)"
