#!/usr/bin/env bash
#
# Looks at the instance and tells somebody when something is wrong: once when it starts,
# again every ALERT_REPEAT_HOURS while it lasts, once when it is over. Run every five minutes
# by the mate-monitor timer (infra/install-ops.sh). Settings: /etc/mate/ops.env.
#
#   scripts/monitor.sh          # check and alert
#   scripts/monitor.sh status   # check and print, no alerts, exit 1 if something is wrong
#   scripts/monitor.sh test     # send a test alert
#
# It cannot report that the whole machine is gone. MONITOR_PING_URL can: a check service
# that is called after every run and raises the alarm when the calls stop.
set -euo pipefail

# shellcheck source=lib/ops.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ops.sh"
load_env_file "$OPS_ENV_FILE"

STATE_DIR="${BACKUP_STATE_DIR:-/var/lib/mate-ops}"
mode="${1:-alert}"
problems=0

report() { # report <key> <problem or empty>
  local file="$STATE_DIR/alerts/$1" now; now="$(date +%s)"
  if [[ "$mode" == status ]]; then
    if [[ -n "$2" ]]; then problems=1; echo "PROBLEM  $1: $2"; else echo "ok       $1"; fi
    return 0
  fi
  if [[ -z "$2" ]]; then
    if [[ -f "$file" ]] && alert "resolved: $1"; then rm -f "$file"; fi
    return 0
  fi
  problems=1
  # Only a delivered alert counts as sent, so a broken webhook is tried again next time.
  if [[ ! -f "$file" ]] || ((now - $(cat "$file") >= ${ALERT_REPEAT_HOURS:-24} * 3600)); then
    if alert "$2"; then echo "$now" > "$file"; fi
  fi
}

# Two failures in a row, so that a deployment or one lost packet does not wake anybody.
check_api() {
  local url="${MONITOR_URL:-https://mate.uni-muenster.de/health/ready}" count="$STATE_DIR/api-failures" n
  if curl -fsS -m 15 -o /dev/null "$url" < /dev/null 2>/dev/null; then
    rm -f "$count"; report api ""; return
  fi
  n=$(($(cat "$count" 2>/dev/null || echo 0) + 1))
  echo "$n" > "$count"
  if ((n >= 2)) || [[ "$mode" == status ]]; then
    report api "the platform is not ready ($url). Reason: docker compose logs api | grep readiness"
  fi
}

check_disk() {
  local limit="${ALERT_DISK_PERCENT:-80}" path use out=""
  # The Docker directory holds the databases and images; often the same disk, then named once.
  for path in "$MATE_DIR" "$(docker info -f '{{.DockerRootDir}}' 2>/dev/null < /dev/null || true)"; do
    [[ -d "$path" ]] || continue
    use="$(df -P "$path" | awk 'NR == 2 { sub(/%/, "", $5); print $5 " " $6 }')"
    if ((${use%% *} >= limit)) && [[ "$out" != *"${use#* } "* ]]; then out+="${use#* } is ${use%% *}% full, "; fi
  done
  report disk "${out:+${out}limit $limit%}"
}

check_jobs() {
  local limit="${ALERT_FAILED_JOBS:-5}" rows total
  # Job types only: titles and errors hold names from users' logs.
  if ! rows="$(db_query app-db mate "select count(*) || ' ' || type from jobs where status = 'failed'
      and finished_at > (now() at time zone 'utc') - interval '1 hour' group by type order by count(*) desc" 2>/dev/null)"; then
    report database "the app database does not answer"; return
  fi
  report database ""
  total="$(printf '%s\n' "$rows" | awk '{ n += $1 } END { print n + 0 }')"
  if ((total >= limit)); then
    report jobs "$total jobs failed in the last hour: $(printf '%s\n' "$rows" | head -n 5 | paste -sd, -)"
  else
    report jobs ""
  fi
}

check_containers() {
  local bad
  bad="$(compose ps -a --format '{{.Service}} {{.State}} {{.Health}}' < /dev/null 2>/dev/null \
    | awk '$1 == "preflight" || $1 == "keycloak-config" { next } $2 != "running" || $3 == "unhealthy" { print $1 " (" $2 ($3 ? ", " $3 : "") ")" }' | paste -sd, - || true)"
  report containers "${bad:+not healthy: $bad}"
}

check_certificate() {
  local target="${MONITOR_TLS:-127.0.0.1:443}" days="${ALERT_CERT_DAYS:-14}" end
  # What the proxy serves, not the file: a renewed file helps nobody before a reload.
  end="$(openssl s_client -connect "$target" -servername "${target%:*}" < /dev/null 2>/dev/null \
    | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2 || true)"
  if [[ -z "$end" ]]; then report certificate "no certificate served at $target"; return; fi
  if printf '' | openssl s_client -connect "$target" 2>/dev/null | openssl x509 -noout -checkend $((days * 86400)) > /dev/null 2>&1; then
    report certificate ""
  else
    report certificate "the certificate served at $target ends on $end"
  fi
}

check_backup() { local out; if out="$("$MATE_DIR/scripts/backup.sh" check)"; then report backup ""; else report backup "$out"; fi; }

# A backup that was killed did not resume the api or tell anybody, and its lock would keep this
# script quiet.
clean_up_dead_backup() {
  local pid; pid="$(cat "$STATE_DIR/backup-pid" 2>/dev/null)" || return 0
  if [[ "$(ps -o command= -p "${pid:-0}" 2>/dev/null)" == *backup.sh* ]]; then return 0; fi
  compose unpause api < /dev/null > /dev/null 2>&1 || true   # fails if it is not paused
  rm -f "$STATE_DIR/backup-pid"
  release_lock
  alert "a backup was killed, so there is none from that run. Last good backup: $("$MATE_DIR/scripts/backup.sh" age). See: journalctl -u mate-backup" || true
}

case "$mode" in
  test) alert "test alert, nothing is wrong"; [[ -n "${ALERT_WEBHOOK_URL:-}" ]] || die "ALERT_WEBHOOK_URL is not set in $OPS_ENV_FILE, so nobody was told"; exit ;;
  alert | status) ;;
  *) sed -n '3,15p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
mkdir -p "$STATE_DIR/alerts"
[[ "$mode" == status ]] || clean_up_dead_backup
# A deployment stops the platform on purpose. Two hours at most: a lock can be left behind.
if [[ "$mode" == alert && -n "$(find "$MATE_DIR/.backup/lock" -maxdepth 0 -mmin -120 2>/dev/null)" ]]; then
  log "a backup, restore or deployment is running, not checking"
else
  for check in check_api check_containers check_jobs check_disk check_certificate check_backup; do "$check"; done
fi
[[ "$mode" == status ]] || ping_url "${MONITOR_PING_URL:-}"
if [[ "$mode" == status ]]; then exit "$problems"; fi
