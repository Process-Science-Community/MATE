#!/usr/bin/env bash
#
# First-time setup of a production machine (docs/DEPLOY.md §2):
#   1. Generates .env with fresh secrets; an existing .env only gets what is missing.
#   2. Writes the production realm, infra/keycloak/realm-prod/flows-funds-realm.json
#      (gitignored): the repo's development realm without its demo account, placeholder
#      identity provider and localhost addresses, with the client secret from .env.
#   3. Installs the nightly backup and the monitoring (infra/install-ops.sh, asks for sudo).
#   4. Starts the stack, unless --no-start.
#
#   TLS_CERT_DIR=/etc/letsencrypt/live/<name> ./infra/bootstrap-vm.sh
#   ./infra/bootstrap-vm.sh --no-start        # everything except starting it
#   ./infra/bootstrap-vm.sh --files-only      # steps 1 and 2: .env and the realm
#
# Optional: MATE_ADMIN_EMAIL=<address> creates a first platform admin with a random one-time
# password, printed at the end. PUBLIC_URL overrides the address.
#
# Safe to run again. Keycloak imports the realm file into an EMPTY database only; on a
# running instance change the realm in the admin console.

set -euo pipefail
cd "$(dirname "$0")/.."   # repo root

SOURCE_REALM="infra/keycloak/realm-export/flows-funds-realm.json"
REALM="infra/keycloak/realm-prod/flows-funds-realm.json"
PUBLIC_URL="${PUBLIC_URL:-https://mate.uni-muenster.de}"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)

start=1 files_only=0
case "${1:-}" in
  "") ;;
  --no-start) start=0 ;;
  --files-only) files_only=1 ;;
  *) echo "unknown option: $1 (--no-start | --files-only)"; exit 2 ;;
esac

for tool in jq openssl; do
  command -v "$tool" >/dev/null || { echo "✗ $tool is missing: sudo apt install -y $tool"; exit 1; }
done

# ── 1. Secrets in .env ───────────────────────────────────────────────────────
umask 077
[[ -f .env ]] || { : > .env; echo "• .env created"; }
chmod 600 .env
value() { sed -n "s/^$1=//p" .env | tail -n 1; }
ensure() { # ensure <KEY> <value>: only when .env has no value for it
  [[ -z "$(value "$1")" ]] || return 0
  # A file without a final newline would swallow the first line appended.
  [[ ! -s .env || -z "$(tail -c 1 .env)" ]] || echo >> .env
  printf '%s=%s\n' "$1" "$2" >> .env
  echo "• $1 added to .env"
}
# A database keeps the password it was created with, so inventing one for an existing
# volume would lock the platform out.
volume_exists() { command -v docker >/dev/null && [[ -n "$(docker volume ls -q --filter "name=_$1\$" 2>/dev/null)" ]]; }
for pair in APP_DB_PASSWORD:app-db-data KEYCLOAK_DB_PASSWORD:kc-data; do
  key="${pair%%:*}"
  if [[ -z "$(value "$key")" ]] && volume_exists "${pair#*:}"; then
    echo "✗ $key is not in .env, but its database already exists with a default password."
    echo "  Change it first: docs/DEPLOY.md, \"Rotating a database password\"."
    exit 1
  fi
done
ensure AUTH_SECRET "$(openssl rand -base64 32)"
ensure KEYCLOAK_CLIENT_SECRET "$(openssl rand -hex 32)"
ensure KEYCLOAK_DB_PASSWORD "$(openssl rand -hex 24)"
ensure KEYCLOAK_ADMIN admin
ensure KEYCLOAK_ADMIN_PASSWORD "$(openssl rand -hex 24)"
ensure SECRETS_ENCRYPTION_KEY "$(openssl rand -base64 32)"   # keep a copy: stored AI keys need it
ensure APP_DB_PASSWORD "$(openssl rand -hex 24)"   # part of a URL, so hex
# The containers run as the owner of this checkout, so data/ and modules/ stay yours.
owner_uid="$(stat -c %u . 2>/dev/null || stat -f %u .)"
owner_gid="$(stat -c %g . 2>/dev/null || stat -f %g .)"
if [[ "$owner_uid" != 0 ]]; then ensure MATE_UID "$owner_uid"; ensure MATE_GID "$owner_gid"; fi
if [[ -n "${TLS_CERT_DIR:-}" ]]; then ensure TLS_CERT_DIR "$TLS_CERT_DIR"; fi

# ── 2. Production realm ──────────────────────────────────────────────────────
admin_password=""
[[ -z "${MATE_ADMIN_EMAIL:-}" ]] || admin_password="$(openssl rand -hex 12)"
mkdir -p "$(dirname "$REALM")"
CLIENT_SECRET="$(value KEYCLOAK_CLIENT_SECRET)" ADMIN_PASSWORD="$admin_password" \
  jq --arg u "$PUBLIC_URL" --arg email "${MATE_ADMIN_EMAIL:-}" '
  .users = (if $email == "" then [] else [{
      username: $email, email: $email, emailVerified: true, enabled: true,
      firstName: "Platform", lastName: "Admin",
      credentials: [{type: "password", value: env.ADMIN_PASSWORD, temporary: true}],
      realmRoles: ["user", "admin", "offline_access", "uma_authorization"],
      requiredActions: ["UPDATE_PASSWORD"]
    }] end)
  | .identityProviders |= map(select((.config | tostring | contains("REPLACE")) | not))
  | (.clients[] | select(.clientId == "flows-funds-web")) |= (
      .secret       = env.CLIENT_SECRET
    | .rootUrl      = $u
    | .baseUrl      = $u
    | .redirectUris = [$u + "/api/auth/callback/keycloak"]
    | .webOrigins   = [$u]
    | .attributes["post.logout.redirect.uris"] = ([$u + "/login", $u + "/"] | join("##"))
  )
' "$SOURCE_REALM" > "$REALM.tmp"
mv "$REALM.tmp" "$REALM"
# Keycloak reads it as uid 1000. Where that is not the owner it must be readable to all.
if [[ "$owner_uid" == 1000 ]]; then chmod 600 "$REALM"; else chmod 644 "$REALM"; fi
echo "• realm for $PUBLIC_URL written to $REALM"
if [[ "$files_only" == 1 ]]; then
  [[ -z "$admin_password" ]] || echo "  first admin: $MATE_ADMIN_EMAIL / $admin_password (one-time)"
  exit 0
fi

# ── 3. Backup and monitoring ─────────────────────────────────────────────────
if command -v systemctl >/dev/null; then
  if [[ $EUID -eq 0 ]]; then ./infra/install-ops.sh; else sudo ./infra/install-ops.sh; fi \
    || echo "! backup and monitoring are NOT installed. Fix the line above, then: sudo ./infra/install-ops.sh"
else
  echo "! no systemd here: backup and monitoring are not installed"
fi

echo
echo "Keycloak admin console login (docs/DEPLOY.md, \"Keycloak admin console\"):"
echo "    KEYCLOAK_ADMIN and KEYCLOAK_ADMIN_PASSWORD in .env"
if [[ -n "$admin_password" ]]; then
  echo "First platform admin (only created when Keycloak starts with an empty database):"
  echo "    $MATE_ADMIN_EMAIL / $admin_password   (one-time, asks for a new one)"
fi
echo

# ── 4. Start ─────────────────────────────────────────────────────────────────
if [[ "$start" == "0" ]]; then
  echo "Configured, not started. Start with:"
  echo "    ${COMPOSE[*]} up -d --build"
  exit 0
fi
[[ -n "$(value TLS_CERT_DIR)" ]] || { echo "✗ TLS_CERT_DIR is missing in .env (the directory with the certificate, DEPLOY.md §4)."; exit 1; }
command -v docker >/dev/null || { echo "✗ docker is missing, see DEPLOY.md"; exit 1; }
if [[ "$(ss -ltn 2>/dev/null)" == *":443 "* ]]; then
  echo "✗ port 443 is in use. Stop what listens there, then:"
  echo "    ${COMPOSE[*]} up -d --build"
  exit 1
fi
echo "• starting; the first build takes about 10 minutes"
"${COMPOSE[@]}" up -d --build
echo
echo "✔ running. Logs:   ${COMPOSE[*]} logs -f api"
echo "  Check:           curl $PUBLIC_URL/health/ready"
