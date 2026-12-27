#!/bin/sh
# Runs to completion before anything else in the stack starts (compose service `preflight`).
#
# 1. PREFLIGHT_SECRETS=1 (production): refuse to start with a secret that is missing, short,
#    or known from this public repository.
# 2. Give data/ and modules/ to the user the containers run as. They ran as root before, so
#    an older installation has root's files there. Only files with another owner are touched,
#    which makes every later run a quick look.
#
# `--check` only looks and changes nothing.
#
# sh, not bash: it runs in the postgres:alpine image the stack uses anyway.
set -eu

uid="${MATE_UID:-1000}"
gid="${MATE_GID:-1000}"
bad=0

complain() {
  echo "preflight: $*" >&2
  bad=1
}

check_secret() { # check_secret <NAME> <value>
  case "$2" in
    "") complain "$1 is not set"; return ;;
    admin | mate | keycloak | password | changeme | change-me | flowsfunds | mate-graph-dev | \
      flows-funds-web-dev-secret | dev-only-change-me* | REPLACE* | '<'*)
      complain "$1 is a default from the public repository"; return ;;
  esac
  if [ "${#2}" -lt 12 ]; then complain "$1 is shorter than 12 characters"; fi
}

if [ "${PREFLIGHT_SECRETS:-0}" = 1 ]; then
  check_secret AUTH_SECRET "${AUTH_SECRET:-}"
  check_secret KEYCLOAK_CLIENT_SECRET "${KEYCLOAK_CLIENT_SECRET:-}"
  check_secret KEYCLOAK_ADMIN_PASSWORD "${KEYCLOAK_ADMIN_PASSWORD:-}"
  check_secret KEYCLOAK_DB_PASSWORD "${KEYCLOAK_DB_PASSWORD:-}"
  check_secret APP_DB_PASSWORD "${APP_DB_PASSWORD:-}"
  case "${APP_DB_PASSWORD:-}" in
    *[@/:?#%\ ]*) complain "APP_DB_PASSWORD is part of a URL and may not contain @ / : ? # % or a space" ;;
  esac
  # Only needed where the optional services run.
  case ",${COMPOSE_PROFILES:-}," in *,graph,*) check_secret NEO4J_PASSWORD "${NEO4J_PASSWORD:-}" ;; esac
  case ",${COMPOSE_PROFILES:-}," in *,prom,*) check_secret MATE_PROM_TOKEN "${MATE_PROM_TOKEN:-}" ;; esac
  if [ -z "${SECRETS_ENCRYPTION_KEY:-}" ]; then
    echo "preflight: note: without SECRETS_ENCRYPTION_KEY nobody can save an AI key, and older ones stay in plain text"
  fi
  # Several, comma-separated, while one is being replaced. The api refuses a short one.
  rest="${SECRETS_ENCRYPTION_KEY:-},"
  while [ -n "$rest" ]; do
    key="$(printf %s "${rest%%,*}" | tr -d ' ')"; rest="${rest#*,}"
    if [ -n "$key" ] && [ "${#key}" -lt 32 ]; then
      complain "SECRETS_ENCRYPTION_KEY is shorter than 32 characters (openssl rand -base64 32)"
    fi
  done
  if [ "$bad" = 1 ]; then
    echo "preflight: not starting. Set the values above in .env (openssl rand -hex 24). A new" >&2
    echo "preflight: password for a database that already exists: docs/DEPLOY.md, \"Rotating a database password\"." >&2
    exit 1
  fi
fi
# Docker Desktop shows every file as the container user's own; there is nothing to change.
shared_folder() {
  awk -v path="$1" '$2 == path { print $3 }' /proc/mounts | grep -qE 'fakeowner|virtiofs|grpcfuse|osxfs|9p'
}

own() { # own <path> <find condition...>
  path="$1"; shift
  if [ ! -d "$path" ] || shared_folder "$path"; then return 0; fi
  count="$(find "$path" "$@" -print | wc -l)"
  if [ "$count" -gt 0 ]; then
    echo "preflight: giving $count files in $path to $uid:$gid"
    # -h: a symlink itself, never what it points to.
    find "$path" "$@" -exec chown -h "$uid:$gid" {} +
  fi
}

if [ -d /work/modules ] && ! shared_folder /work/modules; then
  owner="$(stat -c %u /work/modules)"
  if [ "$owner" != 0 ] && [ "$owner" != "$uid" ]; then
    echo "preflight: modules/ belongs to user $owner, but the containers run as $uid." >&2
    echo "preflight: set MATE_UID=$owner and MATE_GID=$(stat -c %g /work/modules) in .env" >&2
    exit 1
  fi
fi
# scripts/deploy.sh asks before it stops anything.
if [ "${1:-}" = "--check" ]; then echo "preflight: ok (nothing changed)"; exit 0; fi

# Docker would create these mount points itself, as root.
if [ -d /work/data ]; then
  mkdir -p /work/data/web-sessions /work/data/uploaded_modules /work/data/neo4j-import
fi
own /work/data ! -user "$uid"
own /work/modules -user 0

# The volume shared with the module sandbox: directories the API left there as root, which it
# could no longer delete, hold copies of event logs.
if [ -d /work/sandbox ] && [ "$uid" != 0 ]; then
  find /work/sandbox -mindepth 1 -maxdepth 1 -name 'm-*' -user 0 -exec rm -rf {} +
  chown "0:$gid" /work/sandbox
  chmod 771 /work/sandbox
fi
echo "preflight: ok"
