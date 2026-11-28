#!/usr/bin/env bash
# Trusted host-side entry point. Install root-owned before using it.
set -euo pipefail
umask 022
base=/opt/nexus
config=/etc/nexus
unit=nexus
port=8000
if [[ ${1:-} == --staging ]]; then
  shift
  base=/opt/nexus-staging
  config=/etc/nexus-staging
  unit=nexus-staging
  port=18000
fi
install -d -m 0755 "$base/releases"
exec 9>"$base/.release.lock"
flock -n 9 || { echo "Another deployment holds the release lock" >&2; exit 1; }
fail() { echo "$*" >&2; exit 1; }
commit_id() { [[ $1 =~ ^[0-9a-f]{40}$ ]] || fail "Invalid commit"; }
action=${1:-}
case "$action" in
prepare)
  [[ $# == 4 ]] || fail "prepare ARCHIVE SIGNATURE EXPECTED_SHA256"
  archive=$(realpath "$2")
  sig=$(realpath "$3")
  [[ $4 =~ ^[0-9a-f]{64}$ ]] || fail "Invalid digest"
  tmp=$(mktemp -d "$base/releases/.candidate.XXXXXXXX")
  trap 'rm -rf -- "$tmp"' EXIT
  # Verify and extract the very same root-owned copy, even if the inbox changes.
  cp -- "$archive" "$tmp/archive"
  [[ $(sha256sum "$tmp/archive" | cut -d' ' -f1) == "$4" ]] || fail "Digest mismatch"
  ssh-keygen -Y verify -f "$config/release-signers" -I nexus-release \
    -n nexus-release -s "$sig" < "$tmp/archive"
  mkdir "$tmp/runtime"
  tar --no-same-owner --no-same-permissions -xzf "$tmp/archive" -C "$tmp/runtime"
  (cd "$tmp/runtime"; sha256sum --quiet -c SHA256SUMS)
  # The Jenkins agent can archive directories with mode 0700. The runtime user
  # needs read and traversal access to the verified package and its venv.
  chmod -R u=rwX,go=rX "$tmp/runtime"
  sha=$(cat "$tmp/runtime/commit"); commit_id "$sha"
  release="$base/releases/$sha"
  if [[ -f "$release/installed-digest" ]]; then
    [[ $(cat "$release/installed-digest") == "$4" ]] || fail "Commit already has another digest"
    exit 0
  fi
  # Keep the venv at its original absolute path (console scripts contain that path).
  mv "$tmp/runtime" "$base/releases/.install-$sha-$(basename "$tmp")"
  runtime="$base/releases/.install-$sha-$(basename "$tmp")"
  trap 'rm -rf -- "$tmp" "$runtime"' EXIT
  python3.12 -m venv "$runtime/venv"
  "$runtime/venv/bin/pip" install --quiet --no-index --find-links "$runtime/wheels" \
    --require-hashes -r "$runtime/requirements.txt"
  "$runtime/venv/bin/pip" install --quiet --no-index --no-deps "$runtime"/nexus-*.whl
  "$runtime/venv/bin/pip" check
  (cd "$runtime"; "$runtime/venv/bin/python" -c 'from nexus.bootstrap.api import create_app')
  ln -s "$config/releases/$sha.env" "$runtime/platform.env"
  ln -s "/var/log/$unit" "$runtime/logs"
  printf '%s\n' "$4" > "$runtime/installed-digest"
  ln -sT "$runtime" "$release"
  trap 'rm -rf -- "$tmp"' EXIT
  ;;
activate|rollback)
  [[ $# == 3 ]] || fail "$action TARGET_COMMIT EXPECTED_CURRENT_COMMIT_OR_none"
  commit_id "$2"
  target="$base/releases/$2"
  [[ -s "$target/installed-digest" && -s "$target/platform.env" ]] || fail "Missing release or config"
  current=none
  if [[ -L "$base/current" ]]; then current=$(cat "$base/current/commit"); fi
  probe() {
    systemd-run --quiet --wait --pipe --collect -p User="$unit" -p WorkingDirectory="$target" \
      -p EnvironmentFile="$target/platform.env" "$target/venv/bin/python" \
      "$target/probe_release.py" "$port"
  }
  if [[ $current == "$2" ]] && systemctl is-active --quiet "$unit.service"; then probe; exit 0; fi
  [[ $current == "$3" ]] || fail "Current release changed: $current"
  # The operator has paused channel intake and reconciled in-flight sends.
  logger -t nexus-release -- "$action start current=$current target=$2"
  if [[ -f /etc/systemd/system/$unit.service ]]; then systemctl stop "$unit.service"; fi
  if [[ $action == activate ]]; then
    systemd-run --quiet --wait --pipe --collect -p User="$unit" -p WorkingDirectory="$target" \
      -p EnvironmentFile="$target/platform.env" "$target/venv/bin/alembic" upgrade head
    systemd-run --quiet --wait --pipe --collect -p User="$unit" -p WorkingDirectory="$target" \
      -p EnvironmentFile="$target/platform.env" "$target/venv/bin/alembic" current --check-heads
  fi
  ln -sT "$target" "$base/.current-$$"
  mv -Tf "$base/.current-$$" "$base/current"
  sed -e "s|/opt/nexus/current|$base/current|g" -e "s/=nexus$/=$unit/" \
    -e "s/--port 8000/--port $port/" "$target/nexus.service" > "/etc/systemd/system/$unit.service"
  systemctl daemon-reload
  systemctl reset-failed "$unit.service" || true
  systemctl start "$unit.service"
  for _ in {1..20}; do
    if curl -fsS --max-time 2 "http://127.0.0.1:$port/health" >/dev/null && probe; then
      systemctl enable "$unit.service"
      logger -t nexus-release -- "$action healthy current=$2 previous=$current"
      exit 0
    fi
    sleep 1
  done
  systemctl stop "$unit.service"
  fail "Health check failed; reconcile schema and roll back to $current"
  ;;
*) fail "Expected prepare, activate or rollback" ;;
esac
