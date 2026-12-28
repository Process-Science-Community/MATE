# shellcheck shell=bash
# Shared by backup.sh, restore.sh, monitor.sh and deploy-remote.sh. Source it, do not run it.
#
# Settings come from the environment, else from OPS_ENV_FILE (default /etc/mate/ops.env,
# written by infra/install-ops.sh, readable by root only). Nothing here prints a secret.

# deploy.sh pipes this file and deploy-remote.sh into a remote shell, where BASH_SOURCE is
# empty; the caller sets MATE_DIR there.
MATE_DIR="${MATE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
OPS_ENV_FILE="${OPS_ENV_FILE:-/etc/mate/ops.env}"

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
# shellcheck disable=SC2034  # REASON is for the alert in the EXIT trap of backup.sh
die() { REASON="$*"; log "ERROR: $*" >&2; exit 1; }

# KEY=value lines, read as text and never executed. A variable that is already set wins.
load_env_file() {
  local file="$1" key value
  [[ -r "$file" ]] || return 0
  while IFS='=' read -r key value || [[ -n "$key" ]]; do
    [[ "$key" =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
    value="${value%$'\r'}"
    if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then value="${BASH_REMATCH[1]}"; fi
    [[ -n "${!key+x}" ]] || export "$key=$value"
  done < "$file"
}

# One value from the stack's .env, without loading the others.
dotenv() {
  [[ -f "$MATE_DIR/.env" ]] || return 0
  sed -n "s/^$1=//p" "$MATE_DIR/.env" | tail -n 1 | tr -d '\r' | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

compose() {
  local file args=()
  for file in ${MATE_COMPOSE_FILES:-docker-compose.yml docker-compose.prod.yml}; do
    [[ "$file" == /* ]] || file="$MATE_DIR/$file"
    args+=(-f "$file")
  done
  [[ -z "${MATE_PROJECT:-}" ]] || args+=(-p "$MATE_PROJECT")
  # stdin stays closed unless a caller feeds it: this may run from a piped script.
  docker compose --project-directory "$MATE_DIR" "${args[@]}" "$@"
}

# git refuses a repository of another user, and these scripts run as root on a checkout that
# belongs to the deploy account.
repo_git() { git -c safe.directory="$MATE_DIR" -C "$MATE_DIR" "$@"; }

# .backup/ holds dumps, the lock and the deployment record: private, and the property of the
# checkout's owner even when root made it, so that a deployment can write there too.
work_dir() {
  local dir="$MATE_DIR/.backup"
  mkdir -p "$dir" && chmod 700 "$dir"
  if [[ $EUID -eq 0 ]]; then chown "$(stat -c %u:%g "$MATE_DIR" 2>/dev/null || stat -f %u:%g "$MATE_DIR")" "$dir"; fi
}
# One of backup, restore and deployment at a time; the monitoring is quiet meanwhile.
take_lock() {
  work_dir
  # Left by a machine that died: older than any run may take.
  find "$MATE_DIR/.backup/lock" -maxdepth 0 -mmin +720 -exec rmdir {} \; 2>/dev/null || true
  mkdir "$MATE_DIR/.backup/lock" 2>/dev/null \
    || die "a backup, restore or deployment is running. If you are sure that none is: rmdir $MATE_DIR/.backup/lock"
}
release_lock() { rmdir "$MATE_DIR/.backup/lock" 2>/dev/null || true; }

service_running() { [[ -n "$(compose ps -q --status running "$1" < /dev/null 2>/dev/null)" ]]; }

wait_until() { # wait_until <seconds> <command...>
  local deadline=$((SECONDS + $1)); shift
  until "$@" > /dev/null 2>&1; do
    ((SECONDS < deadline)) || return 1
    sleep "${OPS_POLL_SECONDS:-3}"
  done
}

# ── Databases: "app-db mate" and "keycloak-db keycloak"; user and database share a name ──

# Over TCP: on its first start the image runs a temporary server that only answers on the socket
# and stops again. Taking that one for ready broke a restore on an empty machine.
db_ready() { compose exec -T "$1" pg_isready -q -h 127.0.0.1 -U "$2" -d "$2" < /dev/null; }
db_query() { compose exec -T "$1" psql -U "$2" -d "$2" -v ON_ERROR_STOP=1 -qAtc "$3" < /dev/null; }

dump_db() { # dump_db <service> <name> <file>
  local part="$3.part"
  # Custom format (pg_restore can load it in one transaction), not compressed: restic
  # compresses, and only an uncompressed dump deduplicates from night to night.
  compose exec -T "$1" pg_dump -U "$2" -d "$2" -Fc -Z0 --no-owner --no-privileges < /dev/null > "$part" \
    || { rm -f "$part"; return 1; }
  # pg_dump writes the table of contents last, so a readable one means a complete file.
  compose exec -T "$1" pg_restore --list < "$part" > /dev/null || { rm -f "$part"; return 1; }
  mv "$part" "$3"
}

table_count() {
  db_query "$1" "$2" "select count(*) from information_schema.tables where table_schema='public'"
}

# Replacing a database: load_db fills <name>_new and compares every table with the dump,
# swap_db then exchanges the names. Until the swap the live database is untouched; its former
# content stays as <name>_old until the next swap. Stop whatever uses it before swap_db.
admin_sql() { # admin_sql <service> <user> <sql>
  compose exec -T "$1" psql -U "$2" -d postgres -v ON_ERROR_STOP=1 -qAtc "$3" < /dev/null 2> >(grep -v '^NOTICE' >&2)
}
load_db() { # load_db <service> <name> <file>
  local service="$1" name="$2" file="$3" new="$2_new" expected actual
  admin_sql "$service" "$name" "drop database if exists $new with (force)" || return 1
  admin_sql "$service" "$name" "create database $new" || return 1
  compose exec -T "$service" pg_restore -U "$name" -d "$new" --no-owner --no-privileges \
    --exit-on-error --single-transaction < "$file" || return 1
  expected="$(rows_in_dump "$service" "$file")" || return 1
  actual="$(rows_in_db "$service" "$name" "$new")" || return 1
  if [[ -z "$expected" || "$expected" != "$actual" ]]; then
    log "ERROR: $name: the restored rows differ from the dump:"
    diff <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") >&2 || true
    return 1
  fi
  log "    $name: $(printf '%s\n' "$expected" | wc -l | tr -d ' ') tables, $(printf '%s\n' "$expected" | awk '{n += $NF} END {print n}') rows, all as in the dump"
}
swap_db() { # swap_db <service> <name>
  admin_sql "$1" "$2" "drop database if exists $2_old with (force)" || return 1
  admin_sql "$1" "$2" "select pg_terminate_backend(pid) from pg_stat_activity where datname = '$2'" > /dev/null || return 1
  admin_sql "$1" "$2" "alter database $2 rename to $2_old" || return 1
  admin_sql "$1" "$2" "alter database $2_new rename to $2" \
    || { admin_sql "$1" "$2" "alter database $2_old rename to $2"; return 1; }
}

# "table rows" for every table, once from the dump and once from the database.
rows_in_dump() { # rows_in_dump <service> <file>
  compose exec -T "$1" pg_restore --data-only -f - < "$2" | awk '
    !copying && /^COPY .* FROM stdin;$/ {
      name = $0; sub(/^COPY /, "", name); sub(/ FROM stdin;$/, "", name); sub(/ \([^()]*\)$/, "", name)
      sub(/^public\./, "", name); gsub(/"/, "", name); rows = 0; copying = 1; next }
    copying && /^\\\.$/ { print name, rows; copying = 0; next }
    copying { rows++ }' | LC_ALL=C sort
}
rows_in_db() { # rows_in_db <service> <user> <database>
  compose exec -T "$1" psql -U "$2" -d "$3" -v ON_ERROR_STOP=1 -qAtc "select relname || ' ' || (xpath('/row/n/text()',
    query_to_xml(format('select count(*) as n from public.%I', relname), false, true, '')))[1]::text
    from pg_class where relkind = 'r' and relnamespace = 'public'::regnamespace" < /dev/null | LC_ALL=C sort
}

# ── Telling somebody ──

# A dead man's switch such as healthchecks.io or Uptime Kuma: the bare URL means "it ran",
# <url>/start and <url>/fail the obvious. Silence is what raises the alarm there.
ping_url() { # ping_url <url> [suffix]
  [[ -n "$1" ]] || return 0
  curl -fsS -m 10 --retry 3 -o /dev/null "$1${2:-}" < /dev/null || log "WARNING: the ping to the check service failed"
}

# Sends one line to ALERT_WEBHOOK_URL: {"text": ...} (Slack, Mattermost, Teams, Rocket.Chat),
# or the bare line with ALERT_FORMAT=plain (ntfy). Counts and names of ours only, no user content.
alert() {
  local text="MATE ${ALERT_NAME:-$(hostname -s)}: $*" body type=application/json
  log "ALERT: $text"
  [[ -n "${ALERT_WEBHOOK_URL:-}" ]] || return 0
  body="$(printf '%s' "$text" | tr '\n\t' '  ' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')"
  body="{\"text\": \"$body\"}"
  if [[ "${ALERT_FORMAT:-json}" == plain ]]; then body="$text" type=text/plain; fi
  curl -fsS -m 10 --retry 3 -o /dev/null -H "Content-Type: $type" --data-binary "$body" \
    "$ALERT_WEBHOOK_URL" < /dev/null || { log "WARNING: the alert could not be delivered"; return 1; }
}
