#!/bin/sh
# Grafana 11.6 runs as uid 472 and cannot read a host 0600 secret. Start as
# root, copy the admin password to a grafana-owned file, then drop to 472
# before the official run.sh reads GF_SECURITY_ADMIN_PASSWORD__FILE.
# The Grafana Alpine image ships BusyBox setpriv, which cannot change uid, so
# privilege drop uses BusyBox su.
set -eu

src=/run/secrets/grafana_admin_password
dest_dir=/run/grafana-secrets
dest="${dest_dir}/grafana_admin_password"

if [ ! -r "$src" ]; then
  echo "grafana: admin password secret is missing or unreadable" >&2
  exit 1
fi

pw="$(tr -d '\r\n' <"$src")"
if [ -z "$pw" ]; then
  echo "grafana: secret ${src} is empty" >&2
  exit 1
fi

mkdir -p "$dest_dir"
chmod 700 "$dest_dir"
umask 077
cat "$src" >"$dest"
chown 472:0 "$dest_dir" "$dest"
chmod 400 "$dest"

export GF_SECURITY_ADMIN_PASSWORD__FILE="$dest"
exec su grafana -s /bin/sh -c 'exec /run.sh "$@"' -- "$@"
