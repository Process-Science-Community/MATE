# shellcheck shell=bash
# `scripts/deploy.sh --prepare`: once, for an installation from before 2026-12-27
# (docs/DEPLOY.md). deploy.sh pipes this to the VM in front of deploy-remote.sh.
#
# Saves what the first start of the new version deletes, and writes into .env what the new
# version asks for. It restarts nothing: the running version goes on with its old settings,
# and the deployment tells the databases their new passwords. Safe to run again.

is_weak() { # is_weak <value>: what infra/preflight.sh refuses
  [[ ${#1} -lt 12 || "$1" == *change-me* || "$1" == flows-funds-web-dev-secret || "$1" == mate-graph-dev ]]
}

set_env() { # set_env <KEY> <value>, in the new .env
  drop_env "$1"
  printf '%s=%s\n' "$1" "$2" >> "$NEW_ENV"
  log "    $1 $3"
}
drop_env() { # awk, because it also ends a last line that has no newline
  awk -v start="$1=" 'index($0, start) != 1' "$NEW_ENV" > "$NEW_ENV.part"
  mv "$NEW_ENV.part" "$NEW_ENV"
}

# Keycloak keeps this one in its own database and only it can change it.
rotate_keycloak_admin() { # rotate_keycloak_admin <new password>
  local old; old="$(dotenv KEYCLOAK_ADMIN_PASSWORD)"
  # The variables' names only, so that no process list shows a password.
  # shellcheck disable=SC2016  # expanded in the container
  KC_USER="$(dotenv KEYCLOAK_ADMIN)" KC_OLD="${old:-admin}" KC_NEW="$1" \
    compose exec -T -e KC_USER -e KC_OLD -e KC_NEW keycloak bash -c '
      kcadm() { /opt/keycloak/bin/kcadm.sh "$@" --config /tmp/kcadm-prepare; }
      trap "rm -f /tmp/kcadm-prepare" EXIT
      kcadm config credentials --server http://localhost:8080/auth --realm master \
        --user "${KC_USER:-admin}" --password "$KC_OLD" &&
      kcadm set-password -r master --username "${KC_USER:-admin}" --new-password "$KC_NEW"
    ' < /dev/null > /dev/null 2>&1
}

prepare_upgrade() {
  local stamp old_rows days key value owner by_hand=()
  stamp="$(date -u +%Y%m%d-%H%M%S)"
  umask 077
  wait_until 30 db_ready app-db mate || die "app-db is not running; the platform has to be up for this"

  log "1/3 usage history"
  days="$(dotenv USAGE_RETENTION_DAYS)"; [[ "$days" =~ ^[0-9]+$ ]] || days=90
  old_rows="$(db_query app-db mate "select count(*) from analytics_events where server_received_at < now() - interval '$days days'")"
  if ((old_rows)); then
    compose exec -T app-db pg_dump -U mate -d mate -Fc -t 'public.analytics_*' < /dev/null > "$RECORD/usage-$stamp.dump.part" \
      || { rm -f "$RECORD/usage-$stamp.dump.part"; die "the usage history could not be exported. Nothing was changed"; }
    mv "$RECORD/usage-$stamp.dump.part" "$RECORD/usage-$stamp.dump"
    log "    the first start deletes $old_rows events older than $days days and removes typed text from the others"
    log "    all of it as it is now: $RECORD/usage-$stamp.dump"
    log "    it holds personal data and is in no backup: move it to where it may be kept, or delete it"
  else
    log "    nothing is older than $days days"
  fi
  value="$(dotenv JOB_RETENTION_DAYS)"
  if [[ "$value" == 0 ]]; then
    log "    JOB_RETENTION_DAYS=0 stays: finished jobs are kept for ever. The new default is 90"
  elif [[ -z "$value" ]]; then
    log "    $(db_query app-db mate "select count(*) from jobs where status in ('completed', 'failed', 'cancelled') and coalesce(finished_at, created_at) < now() - interval '90 days'") finished jobs older than 90 days go from the job list at the first start. To keep them: JOB_RETENTION_DAYS=0"
  fi

  log "2/3 .env (before: $RECORD/env-$stamp)"
  cp .env "$RECORD/env-$stamp"
  NEW_ENV="$MATE_DIR/.env.new"
  cp .env "$NEW_ENV"
  owner="$(stat -c '%u %g' "$MATE_DIR" 2>/dev/null || stat -f '%u %g' "$MATE_DIR")"
  if [[ -z "$(dotenv MATE_UID)" && "${owner% *}" != 0 ]]; then
    set_env MATE_UID "${owner% *}" "is the owner of $MATE_DIR"
    set_env MATE_GID "${owner#* }" "too"
  fi
  if [[ -z "$(dotenv SECRETS_ENCRYPTION_KEY)" ]]; then
    set_env SECRETS_ENCRYPTION_KEY "$(openssl rand -base64 32)" "written. Keep a copy off this machine: stored AI keys are lost without it"
  fi
  # `force` is gone. The older version understands `on` as well, so nobody who objects is
  # tracked again after a rollback; its own default was `force`.
  case "$(dotenv USER_TRACKING_ONBOARDING)" in
    "" | force) set_env USER_TRACKING_ONBOARDING on "is on: people are told and can object" ;;
  esac
  for key in AUTH_SECRET KEYCLOAK_CLIENT_SECRET APP_DB_PASSWORD KEYCLOAK_DB_PASSWORD; do
    if is_weak "$(dotenv "$key")"; then set_env "$key" "$(openssl rand -hex 24)" "was missing or a default: new"; fi
  done
  if is_weak "$(dotenv KEYCLOAK_ADMIN_PASSWORD)"; then
    value="$(openssl rand -hex 24)"
    set_env KEYCLOAK_ADMIN_PASSWORD "$value" "was missing or a default: new"
    if ! rotate_keycloak_admin "$value"; then
      drop_env KEYCLOAK_ADMIN_PASSWORD
      log "    KEYCLOAK_ADMIN_PASSWORD taken back: Keycloak did not accept the change"
      by_hand+=("KEYCLOAK_ADMIN_PASSWORD: change it in the Keycloak admin console, then write it here")
    fi
  fi
  chmod 600 "$NEW_ENV"
  mv "$NEW_ENV" .env

  log "3/3 what is left to you, in $MATE_DIR/.env"
  for key in TLS_CERT_DIR OPERATOR_ADDRESS OPERATOR_REPRESENTATIVE OPERATOR_EMAIL PRIVACY_CONTACT; do
    [[ -n "$(dotenv "$key")" ]] || by_hand+=("$key")
  done
  value=",$(dotenv COMPOSE_PROFILES),"
  if [[ "$value" == *,graph,* ]] && is_weak "$(dotenv NEO4J_PASSWORD)"; then by_hand+=("NEO4J_PASSWORD"); fi
  if [[ "$value" == *,prom,* ]] && is_weak "$(dotenv MATE_PROM_TOKEN)"; then by_hand+=("MATE_PROM_TOKEN"); fi
  printf '    %s\n' "${by_hand[@]:-nothing}"
  log "nothing was restarted. Until the deployment do not run \`docker compose up\` here: the databases still have their old passwords"
}
