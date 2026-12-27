#!/usr/bin/env bash
#
# Restore a MATE instance from a backup set made by scripts/backup.sh (docs/DEPLOY.md,
# "Restore"). Works on a new machine and on a running one.
#
#   scripts/restore.sh                       # the newest set
#   scripts/restore.sh --snapshot 1a2b3c4d   # a certain one (scripts/backup.sh list)
#     --replace    the target already holds data: set it aside and restore anyway
#     --no-start   leave the web, api and proxy stopped afterwards
#
# Accounts deleted since the set was taken are deleted again at the start. To bring one back on
# purpose: --no-start, remove its line from data/deleted-accounts.txt, start.
#
# Order: download and verify everything, load both databases next to the live ones and
# compare every table with its dump, then swap. Until the swap the instance is unchanged.
# What was there stays as data.before-restore-<time> and the databases <name>_old.
set -euo pipefail

# shellcheck source=lib/ops.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ops.sh"
load_env_file "$OPS_ENV_FILE"
export RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE:-/etc/mate/restic-password}"
HOST="${BACKUP_NAME:-mate}"

snapshot=latest replace=0 start=1
while (($#)); do
  case "$1" in
    --snapshot) snapshot="${2:?--snapshot needs an id}"; shift ;;
    --replace) replace=1 ;;
    --no-start) start=0 ;;
    *) sed -n '3,18p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
  esac
  shift
done

command -v restic > /dev/null || die "restic is not installed (apt install restic)"
[[ -n "${RESTIC_REPOSITORY:-}" ]] || die "set RESTIC_REPOSITORY in $OPS_ENV_FILE"
cd "$MATE_DIR"

stamp="$(date +%Y%m%d-%H%M%S)"
work="$MATE_DIR/.backup/restore-$stamp"
umask 077
take_lock
trap 'rm -rf "$work"; release_lock' EXIT

log "1/5 downloading and verifying snapshot $snapshot"
mkdir "$work"
restic restore "$snapshot" --host "$HOST" --tag mate-set --target "$work" --verify < /dev/null > /dev/null
[[ -s "$work/.backup/set/mate.dump" && -s "$work/.backup/set/keycloak.dump" && -d "$work/data" ]] \
  || die "snapshot $snapshot is not a complete set"
log "    $(cat "$work/.backup/set/set.json")"
commit="$(sed -n 's/.*"commit": "\([^"]*\)".*/\1/p' "$work/.backup/set/set.json")"
if [[ "$(repo_git rev-parse HEAD 2>/dev/null)" != "$commit" ]]; then
  log "    note: the set was taken with commit $commit. Newer code migrates it at the start; older code cannot read it"
fi

# The newest set knows of more deleted accounts than an older one does.
if [[ "$snapshot" != latest ]]; then
  restic dump --host "$HOST" --tag mate-set latest data/deleted-accounts.txt \
    > "$work/newest-deleted-accounts.txt" 2> /dev/null < /dev/null || true
fi

if [[ ! -f .env ]]; then
  [[ -f "$work/.env" ]] || die "there is no .env here and none in the backup"
  install -m 600 "$work/.env" .env
  log "    .env restored from the backup"
elif [[ -f "$work/.env" ]] && ! cmp -s .env "$work/.env"; then
  install -m 600 "$work/.env" ".env.from-backup-$stamp"
  log "    kept this machine's .env; the backup's is .env.from-backup-$stamp"
fi

# Rebuilt or unimportant, so an instance that was only started once still counts as empty.
occupied() {
  [[ -n "$(find data/users data/datasets data/uploaded_modules -type f -print -quit 2>/dev/null)" ]] && return 0
  [[ "$(table_count app-db mate)" != 0 && "$(db_query app-db mate 'select count(*) from users')" != 0 ]]
}

log "2/5 starting the databases, stopping what uses them"
compose up -d app-db keycloak-db < /dev/null > /dev/null 2>&1 || die "the databases do not start: docker compose up app-db keycloak-db"
wait_until 120 db_ready app-db mate || die "app-db is not ready"
wait_until 120 db_ready keycloak-db keycloak || die "keycloak-db is not ready"
if occupied && ((!replace)); then
  die "this instance already holds data; nothing was changed. To restore over it: --replace"
fi
compose stop proxy web api keycloak < /dev/null > /dev/null 2>&1 || true
# Optional services that hold data/ open as well.
compose stop module-sandbox neo4j < /dev/null > /dev/null 2>&1 || true

log "3/5 restoring the databases"
load_db app-db mate "$work/.backup/set/mate.dump" || die "the app database could not be loaded. Nothing was replaced; start the platform again with: docker compose up -d"
load_db keycloak-db keycloak "$work/.backup/set/keycloak.dump" || die "the Keycloak database could not be loaded. Nothing was replaced; start the platform again with: docker compose up -d"
swap_db app-db mate || die "the app database could not be swapped in"
swap_db keycloak-db keycloak || die "the Keycloak database could not be swapped in; the app database already is (before: mate_old)"

log "4/5 putting the files in place"
expected_files="$(find "$work/data" -type f | wc -l | tr -d ' ')"
if [[ -d data ]]; then mv data "data.before-restore-$stamp"; fi
mv "$work/data" data
chmod 755 data
if [[ -d "$work/modules" ]]; then cp -a "$work/modules/." modules/; fi
[[ "$(find data -type f | wc -l | tr -d ' ')" == "$expected_files" ]] || die "files are missing in data/"
# Accounts deleted after this set was taken: the api deletes them again when it starts.
list=deleted-accounts.txt
cat "data/$list" "data.before-restore-$stamp/$list" "$work/newest-$list" 2> /dev/null \
  | LC_ALL=C sort -u > "$work/$list" || true
if [[ -s "$work/$list" ]]; then
  cat "$work/$list" > "data/$list"
  if [[ $EUID -eq 0 ]]; then chown "$(stat -c %u:%g data)" "data/$list"; fi
fi

# Rows and files must belong together: every log that is ready has its folder.
missing=0 logs=0
while IFS='|' read -r user id; do
  [[ -n "$id" ]] || continue
  logs=$((logs + 1))
  [[ -d "data/users/$user/event_logs/$id" ]] || { missing=$((missing + 1)); log "    no files for log $id"; }
done < <(db_query app-db mate "select user_id, id from process_logs where status = 'ready' and deleted_at is null")
log "    $expected_files files; $logs event logs in the database, $missing without files"
if ((missing)) && [[ "$(dotenv STORAGE_MODE)" != s3 ]]; then
  log "WARNING: the logs above will not open"
fi

if ((start)); then
  log "5/5 starting the platform"
  compose up -d < /dev/null
else
  log "5/5 not starting the platform (--no-start): docker compose up -d"
fi
log "restored. Sign in and open a process."
if [[ -d "data.before-restore-$stamp" ]]; then log "then delete data.before-restore-$stamp"; fi
