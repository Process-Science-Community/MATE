#!/usr/bin/env bash
#
# Install the nightly backup, the monitoring and the certificate reload on the VM
# (docs/DEPLOY.md, "Backup" and "Monitoring"). Run as root; safe to run again, which is also
# how a changed unit or a newly set backup target takes effect:
#
#   sudo ./infra/install-ops.sh
#
# Writes /etc/mate/ops.env (settings, filled in by you), /etc/mate/restic-password (a random
# encryption password, created once) and the systemd units. The backup timer starts only when
# ops.env names a target.
set -euo pipefail

MATE_DIR="${MATE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
# Prefix for a test run without root; empty on a real machine.
ROOT="${OPS_INSTALL_ROOT:-}"
CONF="$ROOT/etc/mate"
UNITS="$ROOT/etc/systemd/system"
HOOKS="$ROOT/etc/letsencrypt/renewal-hooks/deploy"

if [[ -z "$ROOT" && $EUID -ne 0 ]]; then echo "✗ run me as root (sudo)" >&2; exit 1; fi

missing=()
for tool in restic curl openssl; do command -v "$tool" > /dev/null || missing+=("$tool"); done
if ((${#missing[@]})); then echo "✗ missing: ${missing[*]}. Install with: apt-get install -y ${missing[*]}" >&2; exit 1; fi

umask 077
mkdir -p "$CONF" "$ROOT/var/lib/mate-ops"
if [[ ! -e "$CONF/ops.env" ]]; then
  cp "$MATE_DIR/infra/ops.env.example" "$CONF/ops.env"
  echo "• $CONF/ops.env created: fill in the backup target and the alert address"
fi
chmod 600 "$CONF/ops.env"
if [[ ! -s "$CONF/restic-password" ]]; then
  openssl rand -base64 33 > "$CONF/restic-password"
  echo "• $CONF/restic-password created."
  echo "  !! Copy it to the team's password store NOW. Without it no backup can be read, and"
  echo "     this machine is what the backup is for."
fi
chmod 600 "$CONF/restic-password"

umask 022
mkdir -p "$UNITS"
for unit in mate-backup.service mate-backup.timer mate-monitor.service mate-monitor.timer; do
  sed "s|__MATE_DIR__|$MATE_DIR|g" "$MATE_DIR/infra/systemd/$unit" > "$UNITS/$unit"
done
echo "• systemd units written (MATE_DIR=$MATE_DIR)"

# Caddy reads the certificate at start only; without this it serves the old one after a renewal.
if [[ -d "$ROOT/etc/letsencrypt" ]]; then
  mkdir -p "$HOOKS"
  cat > "$HOOKS/mate-caddy-reload" << 'HOOK'
#!/bin/sh
# Written by MATE's infra/install-ops.sh. --force: the Caddyfile itself did not change.
docker exec mate-proxy caddy reload --force --config /etc/caddy/Caddyfile --adapter caddyfile
HOOK
  chmod 755 "$HOOKS/mate-caddy-reload"
  echo "• certificate renewal reloads Caddy"
else
  echo "! no /etc/letsencrypt: whatever renews the certificate must reload Caddy (docs/DEPLOY.md)"
fi

target="$(sed -n 's/^RESTIC_REPOSITORY=//p' "$CONF/ops.env" | tail -n 1)"
if [[ -n "$ROOT" ]]; then exit 0; fi

systemctl daemon-reload
systemctl enable --now mate-monitor.timer
if [[ -n "$target" ]]; then
  systemctl enable --now mate-backup.timer
  echo "✔ backup timer on. Take the first one now:  systemctl start mate-backup && journalctl -u mate-backup -n 20"
else
  echo "! NO BACKUP RUNS: set RESTIC_REPOSITORY in $CONF/ops.env, then run me again"
fi
echo "✔ monitoring on. Try the alert:  $MATE_DIR/scripts/monitor.sh test"
