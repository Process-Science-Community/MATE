#!/usr/bin/env bash
# Build the web image and start it as production does: not root, modules/ mounted. It has to
# bundle the module panels into that mount and answer. Needs Docker; part of `make ci-images`.
set -euo pipefail
cd "$(dirname "$0")/../.."

image=mate-ci-web:latest
docker build -f apps/web/Dockerfile -t "$image" .
default_user="$(docker run --rm --entrypoint id "$image" -u)"
[[ "$default_user" != 0 ]] || { echo "the web image runs as root"; exit 1; }

# A copy, so that the bundles do not appear in this checkout.
work="$(mktemp -d)"
box=""
# shellcheck disable=SC2329 # called by the trap
clean_up() {
  if [[ -n "$box" ]]; then docker rm -f "$box" > /dev/null; fi
  rm -rf "${work:?}"
}
trap clean_up EXIT
mkdir "$work/modules"
cp -R modules/discovery modules/performance "$work/modules/"
rm -rf "$work"/modules/*/.dist "$work"/modules/*/.venv

box="$(docker run -d --user "$(id -u):$(id -g)" -p 127.0.0.1:3014:3000 -v "$work/modules:/app/modules" \
  -e HOSTNAME=0.0.0.0 -e AUTH_SECRET=ci-only-not-a-secret-000000000000 -e AUTH_URL=http://localhost:3014 \
  -e AUTH_TRUST_HOST=true "$image")"
for ((i = 0; i < 60; i++)); do
  if curl -fsS -o /dev/null http://127.0.0.1:3014/login 2>/dev/null; then break; fi
  sleep 1
done
curl -fsS -o /dev/null -w 'login page: %{http_code}\n' http://127.0.0.1:3014/login \
  || { docker logs --tail 50 "$box"; exit 1; }
for module in discovery performance; do
  [[ -s "$work/modules/$module/.dist/panel.js" ]] \
    || { docker logs "$box" | head -50; echo "no panel bundle for $module"; exit 1; }
done
docker image inspect "$image" --format 'web image: {{.Size}} bytes'
