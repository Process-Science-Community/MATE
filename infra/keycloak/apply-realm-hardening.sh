#!/usr/bin/env bash
# Re-apply the realm hardening settings that must survive a redeploy.
#
# The realm JSON (flows-funds-realm.json) is only imported into an EMPTY
# Keycloak DB (`start --import-realm`). On an existing VM that import is skipped,
# so edits to the JSON never reach the running realm. This one-shot service
# patches the handful of hardening attributes directly, idempotently, on every
# deploy — after Keycloak reports healthy.
#
# Scope is deliberately tiny:
#   - three hardening attributes plus the login theme (loginTheme=mate,
#     infra/keycloak/themes);
#   - the web client's secret, set to KEYCLOAK_CLIENT_SECRET, so the development secret
#     from the public realm file cannot stay valid and web and Keycloak cannot disagree;
#   - the demo account from the public realm file is disabled while its published
#     password is still in place (nobody has completed the forced password change).
# It does NOT manage other clients, roles, users, or identity providers, so it can never
# clobber the brokered WWU IdP (configure-university-idp.sh) or any other admin-console
# change. Re-running with the same values is a no-op.
#
# Safe failure: `set -e` makes the container exit non-zero on any kcadm error;
# Keycloak and the app keep running, the settings just stay unpatched. Check
# this container's logs after a deploy to confirm the success line prints.
set -euo pipefail

KCADM=/opt/keycloak/bin/kcadm.sh
# Internal address of the Keycloak service. The /auth suffix matches
# KC_HTTP_RELATIVE_PATH in the prod overlay — without it every kcadm call 404s.
SERVER="${KC_APPLY_SERVER:-http://keycloak:8080/auth}"
REALM=flows-funds

"$KCADM" config credentials \
  --server "$SERVER" \
  --realm master \
  --user "$KEYCLOAK_ADMIN" \
  --password "$KEYCLOAK_ADMIN_PASSWORD"

"$KCADM" update "realms/$REALM" \
  -s sslRequired=EXTERNAL \
  -s ssoSessionIdleTimeout=28800 \
  -s ssoSessionMaxLifespan=86400 \
  -s loginTheme=mate

echo "realm '$REALM' hardening applied: sslRequired=EXTERNAL ssoSessionIdleTimeout=28800 ssoSessionMaxLifespan=86400 loginTheme=mate"

# csv output, because the image has no jq: "id" without quotes, one per line.
web_client="$("$KCADM" get clients -r "$REALM" -q clientId=flows-funds-web --fields id --format csv --noquotes)"
[[ -n "$web_client" ]] || { echo "client flows-funds-web not found in realm '$REALM'" >&2; exit 1; }
# From stdin, so the secret is in no process list.
printf '{"secret": "%s"}' "$KEYCLOAK_CLIENT_SECRET" | "$KCADM" update "clients/$web_client" -r "$REALM" -m -f -
echo "client 'flows-funds-web': secret set from KEYCLOAK_CLIENT_SECRET"

demo="$("$KCADM" get users -r "$REALM" -q username=admin@flows-funds.local -q exact=true --fields id,requiredActions)"
if [[ "$demo" == *UPDATE_PASSWORD* && "$demo" =~ \"id\"\ :\ \"([0-9a-f-]+)\" ]]; then
  "$KCADM" update "users/${BASH_REMATCH[1]}" -r "$REALM" -s enabled=false
  echo "demo account admin@flows-funds.local still had its published password: disabled"
fi
