#!/usr/bin/env bash
# Gitleaks secret gate. The CI "quality" job and the negative control both call
# this script, so they always run the same image, flags, config and ignore file.
#
# Usage:
#   scripts/gitleaks_gate.sh [REPO]              scan full git history of REPO (default: this repo)
#   scripts/gitleaks_gate.sh --negative-control scan a clean copy (must pass) and a copy with a
#                                               runtime-generated fake token committed (must fail
#                                               on that new commit)
# Exit: the gitleaks exit code (0 clean, 1 leaks) or 2 on a harness/setup error.
# Environment:
#   GITLEAKS_REPORT  optional path; the JSON report is copied there.
set -euo pipefail

IMAGE="ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

die() { echo "gitleaks gate: $*" >&2; exit 2; }

# Scans the full history of $1 in git mode. Writes the JSON report to $2.
scan_repo() {
  local repo="$1" report="$2" out code=0 commits
  # A linked worktree stores ".git" as a file pointing outside the mount; inside
  # the container git would fail and gitleaks would report "0 commits" and pass.
  [ -d "$repo/.git" ] || die "$repo/.git is not a directory (linked worktree?); use a clone"
  local args=(git --no-banner --redact --report-format json --report-path /out/report.json)
  # Use the repo's own config when it has one, otherwise gitleaks' default rules.
  if [ -f "$repo/.gitleaks.toml" ]; then
    args+=(--config /repo/.gitleaks.toml)
  elif [ -f "$repo/.gitleaks.yaml" ]; then
    args+=(--config /repo/.gitleaks.yaml)
  fi
  # .gitleaksignore is picked up automatically from the scanned repo root.
  args+=(/repo)
  rm -f "$report"
  out="$(mktemp -d)"
  chmod 777 "$out"
  docker run --rm -v "$repo:/repo:ro" -v "$out:/out" "$IMAGE" "${args[@]}" >"$out/log" 2>&1 || code=$?
  cat "$out/log" >&2
  commits="$(sed 's/\x1b\[[0-9;]*m//g' "$out/log" | sed -n 's/.*[^0-9]\([0-9][0-9]*\) commits scanned.*/\1/p' | tail -n1)"
  [ -f "$out/report.json" ] && cp "$out/report.json" "$report"
  rm -rf "$out"
  if [ -z "$commits" ] || [ "$commits" -eq 0 ]; then
    die "gitleaks scanned no commits in $repo; treating as failure"
  fi
  echo "gitleaks gate: $commits commits scanned, exit code $code"
  return "$code"
}

run_gate() {
  local report code=0
  report="$(mktemp)"
  scan_repo "$1" "$report" || code=$?
  if [ -n "${GITLEAKS_REPORT:-}" ]; then cp "$report" "${GITLEAKS_REPORT:-}"; fi
  rm -f "$report"
  return "$code"
}

negative_control() {
  local work clean planted suffix sha code report
  work="$(mktemp -d)"
  trap "rm -rf '$work'" EXIT
  clean="$work/clean"
  planted="$work/planted"
  # Full copies, including .git, .gitleaksignore and any gitleaks config.
  git clone --quiet --no-local "$ROOT" "$clean"
  cp -a "$clean" "$planted"

  code=0
  bash "$0" "$clean" || code=$?
  echo "clean copy: gate exit code $code (expected 0)"
  [ "$code" -eq 0 ] || die "clean copy did not pass the gate"

  suffix="$(head -c 512 /dev/urandom | base64 | tr -dc A-Za-z0-9 | head -c 36)"
  [ "${#suffix}" -eq 36 ] || die "could not generate the fixture"
  printf 'token=ghp_%s\n' "$suffix" > "$planted/negative-control-fixture.txt"
  git -C "$planted" add negative-control-fixture.txt
  git -C "$planted" -c user.name=negative-control -c user.email=negative-control@invalid \
    commit --quiet -m "negative control fixture (temporary copy only)"
  sha="$(git -C "$planted" rev-parse HEAD)"

  report="$work/planted.json"
  code=0
  GITLEAKS_REPORT="$report" bash "$0" "$planted" || code=$?
  echo "planted copy: gate exit code $code (expected non-zero)"
  [ "$code" -ne 0 ] || die "the gate did NOT fail on the planted fake secret"
  grep -q "\"Commit\": \"$sha\"" "$report" || die "no finding on the planted commit $sha"
  grep -q '"RuleID": "github-pat"' "$report" || die "planted finding is not github-pat"
  echo "OK: the gate failed on the planted commit $sha (negative control passed)"
}

if [ "${1:-}" = "--negative-control" ]; then
  negative_control
else
  run_gate "${1:-$ROOT}"
fi
