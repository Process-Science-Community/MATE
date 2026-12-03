#!/usr/bin/env bash
# Postgres 16 for the pg lane, the same way in CI and locally (docs/ci/README.md).
#
#   bash scripts/ci/pg_up.sh            # prints the maintenance DSN on stdout
#   bash scripts/ci/pg_up.sh --reset    # recreate the container first (also drops old
#                                       # mate_tpl_* templates and clones of killed runs)
#   bash scripts/ci/pg_up.sh --check    # exit 0 if a server can be provided, 2 if not; starts nothing
#
# MATE_TEST_PG_URL set: wait for that server and print it.
# Otherwise: start (or reuse) container mate-ci-pg on 127.0.0.1:55432, tmpfs data dir,
# durability off (test data only), timezone UTC like Patroni.
# Neither docker nor MATE_TEST_PG_URL: exit 2. The lane never skips.
#
# Only the DSN goes to stdout; everything else goes to stderr.
set -euo pipefail

NAME=mate-ci-pg
PORT=55432
# Same major as the Patroni image (16), pinned by the multi-arch index digest so CI and
# local runs use the same server build. Bump deliberately (docker pull postgres:16-alpine,
# take the "Digest:" line); the weekly full run catches drift against the Patroni image.
IMAGE="${MATE_CI_PG_IMAGE:-postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d}"
URL="postgresql://postgres:mate@127.0.0.1:${PORT}/postgres"

mode=up
case "${1:-}" in
  "") ;;
  --reset) mode=reset ;;
  --check) mode=check ;;
  *) echo "usage: $0 [--reset|--check]" >&2; exit 64 ;;
esac

log() { echo "pg_up: $*" >&2; }

have_docker() { command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; }

# wait_until <deadline_s> <what> <cmd...>: poll every 0.5 s until cmd succeeds.
wait_until() {
  local deadline=$(( $(date +%s) + $1 )) what=$2
  shift 2
  until "$@" >/dev/null 2>&1; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      log "timed out waiting for $what"
      return 1
    fi
    sleep 0.5
  done
}

url_ready() {
  if command -v pg_isready >/dev/null 2>&1; then
    pg_isready -q -d "$MATE_TEST_PG_URL"
  else
    # psycopg is a runtime dependency of the api, so the dev env always has it.
    uv run --extra dev python -c 'import os, psycopg; psycopg.connect(os.environ["MATE_TEST_PG_URL"], connect_timeout=2).close()'
  fi
}

# TCP inside the container: the image's init phase runs a temporary server on the
# unix socket only, so this is not ready until the real server listens.
container_ready() { docker exec "$NAME" pg_isready -q -h 127.0.0.1 -p 5432 -U postgres; }

if [ -n "${MATE_TEST_PG_URL:-}" ]; then
  [ "$mode" = check ] && exit 0
  wait_until 30 "MATE_TEST_PG_URL" url_ready
  echo "$MATE_TEST_PG_URL"
  exit 0
fi

if ! have_docker; then
  log "pg lane needs docker or MATE_TEST_PG_URL"
  exit 2
fi
[ "$mode" = check ] && exit 0

if [ "$mode" = reset ]; then
  docker rm -f "$NAME" >/dev/null 2>&1 || true
fi

state=$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null || echo missing)
case "$state" in
  true) log "reusing running container $NAME" ;;
  false) log "starting stopped container $NAME"; docker start "$NAME" >/dev/null ;;
  *)
    log "starting $IMAGE as $NAME on 127.0.0.1:$PORT"
    docker run -d --name "$NAME" -p "127.0.0.1:${PORT}:5432" \
      -e POSTGRES_PASSWORD=mate \
      --tmpfs /var/lib/postgresql/data:rw \
      "$IMAGE" \
      -c max_connections=400 -c fsync=off -c synchronous_commit=off \
      -c full_page_writes=off -c timezone=UTC >/dev/null
    ;;
esac

# initdb on a cold runner (image pull excluded) takes a few seconds; 60 s is the bound.
if ! wait_until 60 "container $NAME" container_ready; then
  docker logs --tail 50 "$NAME" >&2 || true
  exit 1
fi
echo "$URL"
