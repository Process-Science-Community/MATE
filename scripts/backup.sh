#!/usr/bin/env bash
#
# Encrypted backup of a hosted MATE instance to a place off this machine (docs/DEPLOY.md,
# "Backup"). One restic snapshot holds a matching set: both PostgreSQL databases, data/
# (event logs, results, datasets, uploaded modules), files added to modules/ at runtime,
# and .env.
#
#   scripts/backup.sh run      # take a backup, apply the retention, report the outcome
#   scripts/backup.sh check    # exit 1 if the last good backup is too old (used by monitor.sh)
#   scripts/backup.sh list     # snapshots in the repository
#
# Settings: /etc/mate/ops.env (see infra/ops.env.example). Restore: scripts/restore.sh.
#
# Why the set matches: data/ is uploaded once while the platform runs, which is the slow
# part. Then the api is frozen (paused, not stopped: jobs go on afterwards), both databases
# are dumped and data/ is uploaded again, now only what changed. Users notice a pause of
# some seconds, at most BACKUP_MAX_FREEZE_SECONDS.
set -euo pipefail

# shellcheck source=lib/ops.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ops.sh"
load_env_file "$OPS_ENV_FILE"

STATE_DIR="${BACKUP_STATE_DIR:-/var/lib/mate-ops}"
MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-26}"
MAX_FREEZE="${BACKUP_MAX_FREEZE_SECONDS:-120}"
SET_DIR=.backup/set   # below MATE_DIR, so a snapshot holds paths relative to it
TAG=mate-set
HOST="${BACKUP_NAME:-mate}"  # not the machine's name: a new machine continues the series
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-/etc/mate/restic-password}"

# Rebuilt by the platform, short-lived, or (web-sessions) tokens nobody should keep.
EXCLUDES=(data/uv-python data/duckdb-tmp data/web-sessions data/staging data/module-uploads
  data/neo4j-import data/lite .venv .dist .deps .installed-hash __pycache__)

frozen=0
started=0

unfreeze() {
  ((frozen)) || return 0
  frozen=0
  compose unpause api < /dev/null > /dev/null 2>&1 || log "ERROR: could not resume the api; run: docker unpause mate-api"
}

finish() {
  local code=$?
  trap - EXIT
  unfreeze
  rm -rf "${MATE_DIR:?}/$SET_DIR"
  rm -f "$STATE_DIR/backup-pid"
  release_lock
  if ((started && code)); then
    alert "backup FAILED: ${REASON:-exit $code}. Last good backup: $(last_success_text). See: journalctl -u mate-backup" || true
    ping_url "${BACKUP_PING_URL:-}" /fail
  fi
  exit "$code"
}

last_success() { cat "$STATE_DIR/last-backup" 2>/dev/null || echo 0; }
last_success_text() {
  local at; at="$(last_success)"
  if ((at)); then echo "$((($(date +%s) - at) / 3600)) h ago"; else echo never; fi
}

require_target() {
  command -v restic > /dev/null || die "restic is not installed (apt install restic)"
  [[ -n "${RESTIC_REPOSITORY:-}" ]] || die "no backup target: set RESTIC_REPOSITORY in $OPS_ENV_FILE"
  [[ -s "$RESTIC_PASSWORD_FILE" ]] || die "no encryption password in $RESTIC_PASSWORD_FILE"
  case "$RESTIC_REPOSITORY" in
    /* | . | ./* | ../* | local:*)
      [[ "${BACKUP_ALLOW_LOCAL:-0}" == 1 ]] || die "RESTIC_REPOSITORY is a path on this machine, and a backup there is lost with it. If it is a mounted remote disk, set BACKUP_ALLOW_LOCAL=1" ;;
  esac
}

# With a time limit where the system has timeout(1); macOS has none.
limited() { local s="$1"; shift; if command -v timeout > /dev/null; then timeout -k 5 "$s" "$@"; else "$@"; fi; }

snapshot() { # snapshot <seconds> <tag> <path...>; prints restic's output on failure only
  local seconds="$1" tag="$2" item args=() out code=0; shift 2
  for item in "${EXCLUDES[@]}"; do args+=(--exclude "$item"); done
  out="$(cd "$MATE_DIR" && limited "$seconds" restic backup --host "$HOST" --tag "$tag" "${args[@]}" "$@" 2>&1 < /dev/null)" || code=$?
  if ((code)); then printf '%s\n' "$out" >&2; return "$code"; fi
  printf '%s\n' "$out" | tail -n 1
}

run() {
  mkdir -p "$STATE_DIR"
  take_lock
  echo $$ > "$STATE_DIR/backup-pid"   # if this process is killed, monitor.sh cleans up and tells
  trap finish EXIT
  trap 'exit 130' INT TERM
  started=1
  ping_url "${BACKUP_PING_URL:-}" /start
  require_target
  umask 077

  # `cat config` fails for a missing repository and for a wrong password alike; init fails
  # on an existing one, so this can never replace a repository.
  if ! restic cat config > /dev/null 2>&1 < /dev/null; then
    log "no readable repository yet, creating it"
    restic init < /dev/null > /dev/null || die "cannot open or create the repository (address, credentials or password)"
  fi
  restic unlock < /dev/null > /dev/null 2>&1 || true   # only removes locks of dead processes

  if [[ "$(dotenv STORAGE_MODE)" == s3 ]]; then
    log "WARNING: STORAGE_MODE=s3. The bucket holds the event logs, data/ only a part of them; the bucket needs its own versioning or copy"
  fi

  local paths=(data) extra freeze_start
  for extra in ${BACKUP_EXTRA_PATHS:-.env modules/cv4cdd/model modules/ocelescope_bridge/plugins}; do
    if [[ -e "$MATE_DIR/$extra" ]]; then paths+=("$extra"); fi
  done

  log "1/4 uploading data/ while the platform runs"
  snapshot 86400 mate-warm "${paths[@]}"

  rm -rf "${MATE_DIR:?}/$SET_DIR"; mkdir -p "$MATE_DIR/$SET_DIR"
  log "2/4 freezing the api: databases, then what changed in data/"
  freeze_start=$SECONDS
  if service_running api; then
    frozen=1
    compose pause api < /dev/null > /dev/null 2>&1 || die "could not pause the api"
  fi
  dump_db app-db mate "$MATE_DIR/$SET_DIR/mate.dump" || die "dumping the app database failed"
  # Second on purpose: an account is created in Keycloak first, so every owner in the app
  # database is in this dump.
  dump_db keycloak-db keycloak "$MATE_DIR/$SET_DIR/keycloak.dump" || die "dumping the Keycloak database failed"
  printf '{"taken_at": "%s", "commit": "%s", "schema": "%s"}\n' "$(date -u +%FT%TZ)" \
    "$(repo_git rev-parse HEAD 2>/dev/null || echo unknown)" \
    "$(db_query app-db mate 'select version_num from alembic_version')" > "$MATE_DIR/$SET_DIR/set.json"
  snapshot "$MAX_FREEZE" "$TAG" "$SET_DIR" "${paths[@]}" \
    || die "the upload during the freeze failed or took longer than ${MAX_FREEZE}s"
  unfreeze
  log "    api was frozen for $((SECONDS - freeze_start)) s"

  log "3/4 applying the retention"
  # An empty --group-by: the list of paths may change, the series stays one.
  restic forget --host "$HOST" --tag "$TAG" --group-by '' --keep-daily "${BACKUP_KEEP_DAILY:-14}" \
    --keep-weekly "${BACKUP_KEEP_WEEKLY:-8}" --keep-monthly "${BACKUP_KEEP_MONTHLY:-0}" < /dev/null > /dev/null
  restic forget --host "$HOST" --tag mate-warm --group-by '' --keep-last 1 --prune < /dev/null > /dev/null

  log "4/4 checking the repository"
  # Sundays also read back a tenth of the data, so rot is found before a restore needs it.
  local depth=(); [[ "$(date +%u)" != 7 ]] || depth=(--read-data-subset=10%)
  restic check ${depth[@]+"${depth[@]}"} < /dev/null > /dev/null || die "the repository is damaged: restic check"

  date +%s > "$STATE_DIR/last-backup"
  log "backup complete"
  ping_url "${BACKUP_PING_URL:-}"
}

check() {
  local at; at="$(last_success)"
  if (($(date +%s) - at > MAX_AGE_HOURS * 3600)); then
    echo "last good backup: $(last_success_text), limit $MAX_AGE_HOURS h"
    return 1
  fi
}

case "${1:-}" in
  run) run ;;
  check) check ;;
  age) last_success_text ;;
  list) require_target; restic snapshots --host "$HOST" --tag "$TAG" ;;
  *) sed -n '3,14p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
