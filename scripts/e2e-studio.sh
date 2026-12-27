#!/usr/bin/env bash
# make e2e: Playwright checks of the core flows (sign-in, import, first result, dashboard,
# share) and of the module Studio (page parity + viz catalog).
# Scaffolds the git-ignored modules/e2e_studio, copies the fixture module
# apps/web/e2e/fixtures/e2e_viz to modules/e2e_viz, starts a stand-in for Keycloak
# (e2e/fixtures/oidc.mjs) and the lite stack with those two and discovery on spare
# ports, runs apps/web/e2e, then stops both and removes the two modules.
# Extra arguments go to `playwright test`.
#
#   scripts/e2e-studio.sh
#   E2E_API_PORT=8778 E2E_WEB_PORT=3778 scripts/e2e-studio.sh --headed
#
# Uses a throwaway data dir, so the user's data/lite is never touched.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MOD=e2e_studio
VIZ=e2e_viz
PORT="${E2E_API_PORT:-8777}"
WEB_PORT="${E2E_WEB_PORT:-3777}"
OIDC_PORT="${E2E_OIDC_PORT:-13777}"
STACK_LOG="$(mktemp "${TMPDIR:-/tmp}/mate-e2e-stack.XXXXXX")"
DATA_DIR="$(mktemp -d "${TMPDIR:-/tmp}/mate-e2e-data.XXXXXX")"

die() { echo "e2e-studio: $*" >&2; exit 1; }

for m in "$MOD" "$VIZ"; do
  [ -e "modules/$m" ] && die "modules/$m already exists (left over from a killed run?). Remove it and retry."
done

STACK_PID=""
OIDC_PID=""
cleanup() {
  trap - INT TERM EXIT
  [ -n "$OIDC_PID" ] && kill "$OIDC_PID" 2>/dev/null
  if [ -n "$STACK_PID" ] && kill -0 "$STACK_PID" 2>/dev/null; then
    echo "e2e-studio: stopping the stack"
    kill -TERM "$STACK_PID" 2>/dev/null || true
    wait "$STACK_PID" 2>/dev/null || true
  fi
  rm -rf "modules/$MOD" "modules/$VIZ" "$DATA_DIR"
  echo "e2e-studio: stack log kept at $STACK_LOG"
}
trap cleanup INT TERM EXIT

echo "e2e-studio: scaffolding modules/$MOD"
uv run --extra dev mate-module new "$MOD"
echo "e2e-studio: copying the fixture module to modules/$VIZ"
cp -R "apps/web/e2e/fixtures/$VIZ" "modules/$VIZ"

# The core flows sign in as ordinary users; the demo login alone is always an admin.
node apps/web/e2e/fixtures/oidc.mjs "$OIDC_PORT" &
OIDC_PID=$!
export KEYCLOAK_ISSUER="http://localhost:$OIDC_PORT/realms/flows-funds"
export KEYCLOAK_JWKS_URL="http://127.0.0.1:$OIDC_PORT/realms/flows-funds/protocol/openid-connect/certs"
export KEYCLOAK_CLIENT_SECRET=stand-in

echo "e2e-studio: starting the lite stack (API :$PORT, web :$WEB_PORT)"
LITE_DIR="$DATA_DIR" MODULES="$MOD,$VIZ,discovery" PORT="$PORT" WEB_PORT="$WEB_PORT" DEBUGPY_PORT=0 bash scripts/lite.sh >"$STACK_LOG" 2>&1 &
STACK_PID=$!

# lite.sh prints its banner once /health answers (module deps may install first).
for _ in $(seq 1 600); do
  grep -q "MATE lite is up" "$STACK_LOG" && break
  kill -0 "$STACK_PID" 2>/dev/null || { tail -40 "$STACK_LOG" >&2; die "the stack exited early"; }
  sleep 1
done
grep -q "MATE lite is up" "$STACK_LOG" || { tail -40 "$STACK_LOG" >&2; die "the stack did not come up in 10 minutes"; }

E2E_WEB_URL="http://localhost:$WEB_PORT" \
  E2E_API_URL="http://127.0.0.1:$PORT" \
  E2E_MODULE="$MOD" \
  E2E_VIZ_MODULE="$VIZ" \
  pnpm --dir apps/web exec playwright test "$@"
