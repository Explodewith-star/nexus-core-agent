#!/usr/bin/env bash
# Run as root on Ubuntu 24.04 with Docker rootless extras, uidmap, Java 21, and python3.12-venv.
set -euo pipefail
cd "$(dirname "$0")"
user=nexus-ci-runner
home=/var/lib/nexus-ci-runner
if ! id "$user" >/dev/null 2>&1; then
  useradd -m -d "$home" -s /bin/bash "$user"
fi
[[ $(getent passwd "$user" | cut -d: -f6) == "$home" ]]
[[ $(id -Gn "$user") == "$user" ]]
chmod 0700 "$home"
uid=$(id -u "$user")
slice="user-$uid.slice"
install -d "/etc/systemd/system/$slice.d"
# Deny the business Docker subnets, cloud metadata and the host's own external addresses.
{
  echo '[Slice]'
  echo 'MemoryHigh=850M'
  echo 'MemoryMax=1152M'
  echo 'MemorySwapMax=192M'
  echo 'CPUQuota=120%'
  echo 'TasksMax=650'
  echo 'IPAddressDeny=10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 fc00::/7 fe80::/10'
  for addr in "$@"; do echo "IPAddressDeny=$addr"; done
} > "/etc/systemd/system/$slice.d/nexus-ci.conf"
systemctl daemon-reload
loginctl enable-linger "$user"
systemctl start "user@$uid.service"
as_runner() {
  runuser -u "$user" -- env HOME="$home" XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" "$@"
}
as_runner mkdir -p "$home/work" "$home/.config/docker" "$home/.config/systemd/user"
if [[ ! -f "$home/.config/docker/daemon.json" ]]; then
  echo '{"ip":"127.0.0.1","bip":"198.18.1.1/24","default-address-pools":[{"base":"198.19.0.0/16","size":24}],"log-driver":"local"}' | as_runner tee "$home/.config/docker/daemon.json" >/dev/null
fi
as_runner mkdir -p "$home/.config/systemd/user/docker.service.d"
printf '%s\n' '[Service]' 'Environment=DOCKERD_ROOTLESS_ROOTLESSKIT_FLAGS=--cidr=198.18.0.0/24' \
  | as_runner tee "$home/.config/systemd/user/docker.service.d/network.conf" >/dev/null
if [[ ! -f "$home/.config/systemd/user/docker.service" ]]; then
  as_runner dockerd-rootless-setuptool.sh install --force
fi
as_runner systemctl --user enable --now docker
install -d -m 0755 /opt/nexus-ci/tools
python3.12 -m venv /opt/nexus-ci/tools
/opt/nexus-ci/tools/bin/pip -q install uv==0.13.6
curl --fail --retry 5 -sS http://127.0.0.1:18080/jnlpJars/agent.jar -o /opt/nexus-ci/tools/agent.jar
install -o "$user" -g "$user" -m 0644 nexus-ci-agent.service "$home/.config/systemd/user/"
if [[ ! -s "$home/.agent-secret" ]]; then
  umask 077
  docker exec nexus-ci-controller-1 cat /var/jenkins_home/secrets/nexus-linux-agent > "$home/.agent-secret.tmp"
  test -s "$home/.agent-secret.tmp"
  chown "$user:$user" "$home/.agent-secret.tmp"
  mv "$home/.agent-secret.tmp" "$home/.agent-secret"
fi
as_runner systemctl --user daemon-reload
as_runner systemctl --user enable --now nexus-ci-agent
