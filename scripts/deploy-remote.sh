# shellcheck shell=bash
# The part of a deployment that runs on the VM. scripts/deploy.sh pipes it there, behind its
# settings, scripts/lib/ops.sh and scripts/prepare-upgrade.sh; it is not meant to be run by hand.
#
# Everything that can fail does so before the platform stops: the settings are checked with the
# NEW compose files and the images are built from a separate checkout. Then: wait for jobs,
# stop, dump both databases, switch, start, wait until it is ready. The record of the
# deployment is .backup/deploy/state, its log is next to it.
set -euo pipefail

: "${ACTION:?}" "${SHA=}" "${INTERRUPT_JOBS:=0}" "${RESTORE_DUMP:=0}" "${WAIT_JOBS_SECONDS:=600}"
READY_SECONDS="${READY_SECONDS:-900}"      # a first start installs every module's packages
MIN_FREE_GB="${DEPLOY_MIN_FREE_GB:-8}"     # two images and the build's layers
RECORD="$MATE_DIR/.backup/deploy"
STATE="$RECORD/state"
IMAGES=(mate-api mate-web mate-keycloak)
declare worktree="" stopped=0 project=""

# ── Record: the version that runs, the one before, and how to get back ──
CURRENT="" PREVIOUS="" SCHEMA_BEFORE="" DUMP="" READY=1 AT=""
read_state() {
  local key value
  if [[ ! -f "$STATE" ]]; then CURRENT="$(repo_git rev-parse HEAD)"; return; fi
  while IFS='=' read -r key value; do
    case "$key" in CURRENT | PREVIOUS | SCHEMA_BEFORE | DUMP | READY | AT) printf -v "$key" '%s' "$value" ;; esac
  done < "$STATE"
}
write_state() {
  printf '%s=%s\n' CURRENT "$CURRENT" PREVIOUS "$PREVIOUS" SCHEMA_BEFORE "$SCHEMA_BEFORE" \
    DUMP "$DUMP" READY "$READY" AT "$AT" > "$STATE.new"
  mv "$STATE.new" "$STATE"
}

short() { echo "${1:0:12}"; }
default_tag() { if [[ "$1" == mate-keycloak ]]; then echo 26-debian; else echo latest; fi; }
has_image() { docker image inspect "$1" < /dev/null > /dev/null 2>&1; }
schema() { db_query app-db mate 'select version_num from alembic_version'; }
running_jobs() { db_query app-db mate "select count(*) from jobs where status = 'running'"; }

# Compose with the new version's files, before they are the live ones.
new_compose() {
  MATE_IMAGE_TAG="$SHA" docker compose --project-directory "$worktree" --env-file "$MATE_DIR/.env" \
    -p "$project" -f "$worktree/docker-compose.yml" -f "$worktree/docker-compose.prod.yml" "$@"
}

finish() {
  local code=$?
  trap - EXIT
  if [[ -n "$worktree" ]]; then repo_git worktree remove --force "$worktree" 2>/dev/null || true; fi
  if ((code && stopped)); then
    log "the version that ran is still in place, starting it again"
    compose start api web < /dev/null || log "ERROR: it does not start: docker compose logs api"
  fi
  release_lock
  exit "$code"
}

# The images of a version become the ones every manual `docker compose` command uses.
use_images() {
  local name
  for name in "${IMAGES[@]}"; do docker tag "$name:$1" "$name:$(default_tag "$name")" < /dev/null; done
  # What the web image was called before it had a name of its own.
  docker tag "mate-web:$1" "$project-web:latest" < /dev/null
}

wait_for_jobs() {
  local deadline=$((SECONDS + WAIT_JOBS_SECONDS)) n told=0
  while true; do
    n="$(running_jobs)"
    if ((n == 0)); then return 0; fi
    if ((INTERRUPT_JOBS)); then log "    interrupting $n running jobs; their owners see them as failed"; return 0; fi
    if ((!told)); then log "    waiting for $n running jobs, at most $((WAIT_JOBS_SECONDS / 60)) min"; told=1; fi
    ((SECONDS < deadline)) || die "$n jobs are still running. Nothing was changed. Try again later or use --interrupt-jobs"
    sleep "${OPS_POLL_SECONDS:-10}"
  done
}

dump_both() { # dump_both <directory>
  mkdir -p "$1" && chmod 700 "$1"
  (umask 077; dump_db app-db mate "$1/mate.dump" && dump_db keycloak-db keycloak "$1/keycloak.dump")
}

wait_ready() {
  local deadline=$((SECONDS + READY_SECONDS)) service state id
  for service in api web proxy; do
    while true; do
      state="$(compose ps -a --format '{{.State}} {{.Health}}' "$service" < /dev/null 2>/dev/null || true)"
      case "$state" in "running healthy" | "running ") break ;; esac
      id="$(compose ps -aq "$service" < /dev/null 2>/dev/null || true)"
      if [[ -n "$id" ]] && (($(docker inspect -f '{{.RestartCount}}' "$id" < /dev/null 2>/dev/null || echo 0) >= 3)); then
        log "ERROR: $service keeps restarting"; return 1
      fi
      if ((SECONDS >= deadline)); then log "ERROR: $service is '$state' after $((READY_SECONDS / 60)) min"; return 1; fi
      sleep "${OPS_POLL_SECONDS:-5}"
    done
    log "    $service is up"
  done
}

# A database keeps the password it was created with, whatever .env says later. Over stdin, so
# the password is in no process list.
set_db_password() { # set_db_password <service> <name> <key in .env>
  local password; password="$(dotenv "$3")"
  [[ -n "$password" ]] || return 0
  printf "alter user %s password '%s';\n" "$2" "${password//\'/\'\'}" \
    | compose exec -T "$1" psql -U "$2" -d "$2" -v ON_ERROR_STOP=1 -q > /dev/null
}

switch_to() { # switch_to <sha>: files, passwords, images, start
  local from; from="$(repo_git rev-parse HEAD)"
  set_db_password app-db mate APP_DB_PASSWORD || return 1
  set_db_password keycloak-db keycloak KEYCLOAK_DB_PASSWORD || return 1
  repo_git reset --quiet --hard "$1" || return 1
  use_images "$1" || return 1
  compose up -d --no-build < /dev/null || return 1
  # Read at their start only, and compose does not notice a changed file behind a mount.
  if ! repo_git diff --quiet "$from" "$1" -- infra/caddy; then compose restart proxy < /dev/null || return 1; fi
  if ! repo_git diff --quiet "$from" "$1" -- infra/keycloak/themes; then compose restart keycloak < /dev/null || return 1; fi
}

# Keeps the images of the running and the previous version and the newest two dumps, plus the
# one a rollback would need.
clean_up() {
  local name tag dir
  for name in "${IMAGES[@]}"; do
    while read -r tag; do
      if [[ "$tag" =~ ^[0-9a-f]{40}$ && "$tag" != "$CURRENT" && "$tag" != "$PREVIOUS" ]]; then
        docker rmi "$name:$tag" < /dev/null > /dev/null 2>&1 || true
      fi
    done < <(docker image ls --format '{{.Tag}}' "$name" < /dev/null)
  done
  while read -r dir; do
    if [[ "$dir" == dump-* && "$RECORD/$dir" != "$DUMP" ]]; then rm -rf "${RECORD:?}/${dir:?}"; fi
  done < <(cd "$RECORD" && find . -maxdepth 1 -type d -name 'dump-*' | sed 's|^\./||' | sort -r | tail -n +3)
  docker image prune -f < /dev/null > /dev/null || true
  docker builder prune -f --filter until=168h < /dev/null > /dev/null 2>&1 || true
}

describe() {
  local n queued migrations changed note=""
  n="$(running_jobs)"
  queued="$(db_query app-db mate "select count(*) from jobs where status = 'queued'")"
  if ((!READY)); then note=", which never became ready"; fi
  log "running version: $(short "$CURRENT")$note; database schema: $(schema)"
  log "deploying: $(short "$SHA"), $(repo_git rev-list --count "$CURRENT..$SHA") commits ahead"
  migrations="$(repo_git diff --name-only --diff-filter=A "$CURRENT" "$SHA" -- apps/api/alembic/versions | sed 's|.*/|    |')"
  if [[ -n "$migrations" ]]; then log "database migrations:"; echo "$migrations"; else log "no database migrations"; fi
  log "jobs: $n running, $queued queued (queued imports go on after the restart)"
  changed="$(repo_git status --porcelain --untracked-files=no)"
  if [[ -n "$changed" ]]; then log "changed on this machine and reset by a deployment (a copy goes to $RECORD):"; echo "$changed"; fi
}

prepare() {
  log "1/6 fetching $(short "$SHA")"
  repo_git fetch --quiet origin main
  repo_git merge-base --is-ancestor "$SHA" origin/main || die "$SHA is not on origin/main"
  describe

  log "2/6 checking the settings with the new version"
  local free; free="$(df -Pk "$MATE_DIR" | awk 'NR == 2 { print int($4 / 1048576) }')"
  ((free >= MIN_FREE_GB)) || die "only $free GB free, $MIN_FREE_GB needed: docker system df"
  worktree="$RECORD/checkout"
  # Left by a deployment that was killed. git removes only what it made itself.
  repo_git worktree remove --force "$worktree" 2>/dev/null || true
  repo_git worktree prune
  repo_git worktree add --quiet --detach "$worktree" "$SHA"
  new_compose config -q < /dev/null || die "the new version does not accept the settings in .env (above). Nothing was changed"
  # --name: the service has a fixed one, and its last run still holds that.
  new_compose run --rm --no-deps -T --name "mate-check-$$" preflight --check < /dev/null \
    || die "the new version would refuse to start (above). Nothing was changed"
}

deploy() {
  prepare
  if [[ "$ACTION" == dry-run ]]; then
    log "dry run: it would now build the images, wait for the jobs, stop, dump both databases, switch and start"
    return 0
  fi

  log "3/6 building the images"
  new_compose build < /dev/null || die "the build failed. Nothing was changed"
  # Only the api itself knows all its settings. It would refuse them at its start, when the
  # platform is already down.
  new_compose run --rm --no-deps -T --name "mate-settings-$$" api \
    python -c "from mate.api.config import get_settings; get_settings()" < /dev/null \
    || die "the new version does not accept a setting in .env (above). Nothing was changed"
  # The images that run now, under their version, to be able to go back.
  local name service image
  for name in "${IMAGES[@]}"; do
    service="${name#mate-}"
    if ! has_image "$name:$CURRENT"; then
      image="$(docker inspect -f '{{.Image}}' "$(compose ps -aq "$service" < /dev/null)" < /dev/null)"
      docker tag "$image" "$name:$CURRENT" < /dev/null
    fi
  done

  log "4/6 stopping, dumping the databases"
  wait_for_jobs
  local stamp dump; stamp="$(date -u +%Y%m%d-%H%M%S)"; dump="$RECORD/dump-$stamp"
  stopped=1
  compose stop web api < /dev/null
  dump_both "$dump" || die "the dump failed"
  # After an attempt that never became ready the way back still leads to the last good one.
  if ((READY)) && [[ "$SHA" != "$CURRENT" ]]; then
    PREVIOUS="$CURRENT" SCHEMA_BEFORE="$(schema)" DUMP="$dump" AT="$stamp"
  fi
  CURRENT="$SHA" READY=0
  if ! repo_git diff --quiet HEAD; then repo_git diff HEAD > "$RECORD/$stamp-local-changes.patch"; fi
  write_state
  stopped=0

  log "5/6 switching to $(short "$SHA") and starting"
  switch_to "$SHA" || die "it does not start. Go back with: ./scripts/deploy.sh --rollback"
  if ! wait_ready; then
    compose logs --tail 40 api web < /dev/null || true
    die "$(short "$SHA") did not become ready. Go back with: ./scripts/deploy.sh --rollback"
  fi
  READY=1; write_state

  log "6/6 cleaning up"
  clean_up
  # Not needed to serve users, but it applies security settings, so say it.
  if [[ "$(compose ps -a --format '{{.ExitCode}}' keycloak-config < /dev/null 2>/dev/null)" != 0 ]]; then
    log "WARNING: keycloak-config did not succeed: docker compose logs keycloak-config"
  fi
  log "deployed $(short "$SHA")"
}

rollback() {
  [[ -n "$PREVIOUS" ]] || die "there is no version to go back to"
  local name now how=none
  for name in "${IMAGES[@]}"; do has_image "$name:$PREVIOUS" || die "the image $name:$PREVIOUS is gone"; done
  log "1/4 going back from $(short "$CURRENT") to $(short "$PREVIOUS")"
  wait_until 60 db_ready app-db mate || die "app-db is not ready"
  wait_until 60 db_ready keycloak-db keycloak || die "keycloak-db is not ready"

  now="$(schema)"
  if ((RESTORE_DUMP)); then
    how=dump
  elif ((READY)) && ! repo_git diff --quiet "$PREVIOUS" "$CURRENT" -- infra/keycloak/Dockerfile; then
    die "this deployment changed the Keycloak image, whose database cannot be stepped back. Use --rollback --restore-dump: accounts and work since $AT UTC are lost"
  elif [[ "$now" != "$SCHEMA_BEFORE" ]]; then
    # Never ready: nobody used it, so the dump holds everything. Otherwise step back and keep it.
    if ((READY)); then how=downgrade; else how=dump; fi
  fi
  if [[ "$how" == dump ]]; then [[ -s "$DUMP/mate.dump" && -s "$DUMP/keycloak.dump" ]] || die "the dump $DUMP is gone"; fi

  log "2/4 stopping (schema now $now, before the deployment $SCHEMA_BEFORE; way back: $how)"
  if ((READY)); then wait_for_jobs; stopped=1; fi
  compose stop web api < /dev/null
  if ((READY)) && [[ "$how" != none ]]; then
    dump_both "$RECORD/dump-$(date -u +%Y%m%d-%H%M%S)" || die "the safety dump failed"
  fi

  log "3/4 database"
  case "$how" in
    none) log "    no migration ran" ;;
    downgrade)
      # Only the newer version knows how to undo its own migrations.
      compose run --rm --no-deps -T --name "mate-downgrade-$$" api alembic -c apps/api/alembic.ini downgrade "$SCHEMA_BEFORE" < /dev/null \
        || die "the migration cannot be undone. Go back with --rollback --restore-dump: everything since $AT UTC is lost"
      [[ "$(schema)" == "$SCHEMA_BEFORE" ]] || die "the schema is $(schema), not $SCHEMA_BEFORE" ;;
    dump)
      load_db app-db mate "$DUMP/mate.dump" || die "the dump could not be loaded; nothing was replaced"
      load_db keycloak-db keycloak "$DUMP/keycloak.dump" || die "the dump could not be loaded; nothing was replaced"
      compose stop keycloak < /dev/null
      stopped=0
      if ! swap_db app-db mate || ! swap_db keycloak-db keycloak; then die "the databases could not be swapped: see mate_old and keycloak_old"; fi ;;
  esac
  stopped=0

  log "4/4 starting $(short "$PREVIOUS")"
  switch_to "$PREVIOUS" || die "it does not start: docker compose logs api"
  if ! wait_ready; then
    compose logs --tail 40 api web < /dev/null || true
    die "$(short "$PREVIOUS") did not become ready"
  fi
  log "back on $(short "$PREVIOUS")"
  CURRENT="$PREVIOUS" PREVIOUS="" SCHEMA_BEFORE="" DUMP="" READY=1
  write_state
  log "event logs and results in data/ were not touched: what the newer version wrote there stays"
}

main() {
  cd "$MATE_DIR"
  [[ -f .env && -f docker-compose.prod.yml ]] || die "$MATE_DIR is not a MATE installation (docs/DEPLOY.md, sections 1 and 2)"
  project="${MATE_PROJECT:-$(compose config --format json < /dev/null | sed -n 's/^  "name": "\(.*\)",$/\1/p')}"
  [[ -n "$project" ]] || die "docker compose does not accept the current files"
  take_lock
  trap finish EXIT
  trap 'exit 130' INT TERM
  read_state
  case "$ACTION" in
    deploy | dry-run) deploy ;;
    rollback) rollback ;;
    prepare) prepare_upgrade ;;
    *) die "unknown action $ACTION" ;;
  esac
}

# In the background with a log file, so a lost connection does not stop it halfway.
[[ -d "$MATE_DIR" ]] || die "$MATE_DIR does not exist"
work_dir
mkdir -p "$RECORD"
output="$RECORD/$(date -u +%Y%m%d-%H%M%S)-$ACTION.log"
: > "$output"
(trap '' HUP; main) >> "$output" 2>&1 < /dev/null &
job=$!
tail -n +1 -f "$output" 2>/dev/null &
viewer=$!
code=0
wait "$job" || code=$?
sleep 1
kill "$viewer" 2>/dev/null || true
if ((code)); then echo "log: $output" >&2; fi
exit "$code"
