#!/usr/bin/env bash
# Trusted release-operator command on the Jenkins host. Signs staging artifacts only.
set -euo pipefail
umask 077
[[ $# == 4 ]] || { echo "promote.sh JOB BUILD COMMIT EXPECTED_CURRENT" >&2; exit 2; }
job=$1 build=$2 commit=$3 expected=$4
[[ $job == nexus-platform-main || $job == nexus-platform-nexus-delivery ]]
[[ $build =~ ^[1-9][0-9]*$ && $commit =~ ^[0-9a-f]{40}$ ]]
[[ $expected == none || $expected =~ ^[0-9a-f]{40}$ ]]
cd /opt/nexus-ci/staging
exec 8>.promote.lock
flock -n 8
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
run="/var/jenkins_home/jobs/$job/builds/$build"
docker cp "nexus-ci-controller-1:$run/build.xml" "$tmp/build.xml"
python3 - "$tmp/build.xml" <<'PY'
import sys
from xml.etree import ElementTree

if ElementTree.parse(sys.argv[1]).getroot().findtext("result") != "SUCCESS":
    raise SystemExit("Jenkins build has not succeeded")
PY
file="nexus-$commit.tar.gz"
docker cp "nexus-ci-controller-1:$run/archive/dist/$file" "$tmp/$file"
[[ $(tar xOzf "$tmp/$file" ./commit) == "$commit" ]]
digest=$(sha256sum "$tmp/$file" | cut -d' ' -f1)
ssh-keygen -Y sign -f /etc/nexus-staging/signing -n nexus-release "$tmp/$file"
./release.sh --staging prepare "$tmp/$file" "$tmp/$file.sig" "$digest"
envfile="/etc/nexus-staging/releases/$commit.env"
if [[ ! -f $envfile ]]; then install -m 0600 /etc/nexus-staging/config.base "$envfile"; fi
./release.sh --staging activate "$commit" "$expected"
systemd-run --quiet --wait --pipe --collect -p User=nexus-staging \
  -p EnvironmentFile="$envfile" /opt/nexus-staging/current/venv/bin/python \
  /opt/nexus-ci/staging/smoke.py
printf '%s %s #%s %s %s %s\n' "$(date -u +%FT%TZ)" "$job" "$build" "$commit" "$digest" \
  'readiness-and-delivery-passed' >> promoted.log
