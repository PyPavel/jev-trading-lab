#!/bin/sh
# Grafana 11.6 runs as uid 472 and cannot read a host 0600 secret. Start as
# root, copy the admin and mlflow-ro passwords to grafana-owned 0400 files,
# then drop to 472 before the official run.sh reads
# GF_SECURITY_ADMIN_PASSWORD__FILE and datasource provisioning reads
# $__file{/run/grafana-secrets/grafana_ro_password}.
# The Grafana Alpine image ships BusyBox setpriv, which cannot change uid, so
# privilege drop uses BusyBox su.
set -eu

dest_dir=/run/grafana-secrets

copy_secret() {
  src="$1"
  dest="$2"
  if [ ! -r "$src" ]; then
    echo "grafana: secret ${src} is missing or unreadable" >&2
    exit 1
  fi
  pw="$(tr -d '\r\n' <"$src")"
  if [ -z "$pw" ]; then
    echo "grafana: secret ${src} is empty" >&2
    exit 1
  fi
  umask 077
  rm -f "$dest"
  printf '%s' "$pw" >"$dest"
  chown 472:0 "$dest"
  chmod 400 "$dest"
  unset pw
}

mkdir -p "$dest_dir"
chmod 700 "$dest_dir"
copy_secret /run/secrets/grafana_admin_password "${dest_dir}/grafana_admin_password"
copy_secret /run/secrets/grafana_ro_password "${dest_dir}/grafana_ro_password"
chown 472:0 "$dest_dir"

export GF_SECURITY_ADMIN_PASSWORD__FILE="${dest_dir}/grafana_admin_password"
exec su grafana -s /bin/sh -c 'exec /run.sh "$@"' -- "$@"
