# syntax=docker/dockerfile:1.19@sha256:b6afd42430b15f2d2a4c5a02b919e98a525b785b1aaff16747d2f623364e39b6
# web image: the Next.js standalone server, hostname-agnostic (the browser calls the
# api same-origin), reproducible (frozen lockfile, pinned pnpm, build id = git SHA),
# read-only at runtime. Runs as uid 10001, PID 1 is tini. Writable: /tmp and
# /app/apps/web/.next/cache (emptyDirs). Panels are NOT bundled here: the api image
# bakes modules/*/.dist. Build from the repo root:
#
#   docker build -f apps/web/Dockerfile --build-arg GIT_SHA=$(git rev-parse HEAD) -t mate/web .
#
# Targets: `runner` (default; k8s, VM, smoke), `deps` (compose.dev.yml: `pnpm dev`
# against the mounted source) and `bundler` (docker-compose.yml's one-shot
# module-bundler: esbuilds the bind-mounted ./modules panels until the VM runs the api
# image with baked bundles). Spec: docs/k8s/ha/06-images-ci.md §3.5.1, 05-web.md §3.7.

# Empty = Docker Hub; CI sets the Harbor proxy-cache prefix (ending in "/").
ARG PROXY=""

FROM ${PROXY}library/node:22.18.0-alpine@sha256:1b2479dd35a99687d6638f5976fd235e26c5b37e8122f786fcd5fe231d63de5b AS node

# --- base: pnpm at the exact version that writes pnpm-lock.yaml ---------------------
FROM node AS base
# Keep in step with "packageManager" in the root package.json. npm, not corepack:
# pinned older Node images ship a corepack with stale signature keys.
RUN npm install -g --no-fund --no-audit pnpm@10.28.0
ENV NEXT_TELEMETRY_DISABLED=1
WORKDIR /repo

# --- deps: the web app's dependency closure, exactly as locked ----------------------
FROM base AS deps
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/web/package.json apps/web/package.json
COPY packages/module-sdk-ts/package.json packages/module-sdk-ts/package.json
COPY packages/shared-types/package.json packages/shared-types/package.json
# A lockfile out of step with a package.json fails here (fix with `pnpm install`).
RUN pnpm install --frozen-lockfile --filter "@mate/web..."

# --- builder: next build + static carry-over ----------------------------------------
FROM deps AS builder
# The commit being built. It is the Next build id and deploymentId (lib/build-identity.ts),
# so a rebuild of one commit gives byte-identical .next/static; empty = Next's defaults.
ARG GIT_SHA=""
# The browser's api base, inlined at build time (lib/api.ts). Empty = same-origin
# /api/v1, which is what the cluster and the VM's Caddy serve, so one image fits every
# hostname. Only a stack without a same-origin proxy (local docker-compose.yml) sets it.
ARG NEXT_PUBLIC_API_URL=""
ENV NEXT_DEPLOYMENT_ID=${GIT_SHA} \
    NEXT_PUBLIC_API_URL=${NEXT_PUBLIC_API_URL} \
    OUTPUT_FILE_TRACING_ROOT=/repo
# Without the carried static files: they are not source, and changing them must not
# invalidate the next build layer.
COPY --exclude=.static-carry apps/web apps/web
COPY packages/module-sdk-ts packages/module-sdk-ts
COPY packages/shared-types packages/shared-types
# Module panels (modules/<id>/panel/) are imported through the `@modules/*` alias, so
# webpack and tsc need them; the node_modules link lets tsc resolve their react/next
# types from apps/web.
COPY modules modules
RUN ln -s ../apps/web/node_modules modules/node_modules
WORKDIR /repo/apps/web
# build:next = `next build` only (panel bundles come from the api image).
RUN pnpm run build:next
# Static carry-over (05-web.md §3.8): the CI web job fills apps/web/.static-carry/ with
# .next/static of the web images deployed to staging and prod, so a browser still on
# the previous release finds its chunks on a new pod. Content-hashed names never
# collide, so carried files only ever add. The pruning, release-keeping script is
# scripts/carry-static.mjs (step W6); until it exists, carry everything, never
# overwriting a file of this build.
COPY apps/web/.static-carry/ /carry/
RUN if [ -f scripts/carry-static.mjs ]; then \
        node scripts/carry-static.mjs --carry /carry --into .next/static --sha "$GIT_SHA" --keep 5; \
    else \
        cd /carry && find . -type f ! -name .keep | while read -r f; do \
            dest="/repo/apps/web/.next/static/$f"; \
            [ -e "$dest" ] || { mkdir -p "${dest%/*}" && cp -p "$f" "$dest"; }; \
        done; \
    fi

# --- bundler: VM compose only (docker-compose.yml `module-bundler`) ------------------
FROM node AS bundler
# The same locked bundler the api image's panels stage uses (apps/web/scripts/bundler).
WORKDIR /opt/ff-bundler
COPY apps/web/scripts/bundler/package.json apps/web/scripts/bundler/package-lock.json ./
RUN npm ci --no-fund --no-audit
# Next to its node_modules, so the script resolves the bundled (non-external) deps.
COPY apps/web/scripts/bundle-modules.mjs apps/web/lib/runtime-externals.json ./
ENV NODE_ENV=production \
    FF_MODULES_DIR=/app/modules \
    FF_RUNTIME_EXTERNALS=/opt/ff-bundler/runtime-externals.json
CMD ["node", "/opt/ff-bundler/bundle-modules.mjs"]

# --- runner --------------------------------------------------------------------------
FROM node AS runner
ARG GIT_SHA=""
LABEL org.opencontainers.image.revision=${GIT_SHA} \
      org.opencontainers.image.source=https://github.com/Process-Science-Community/MATE
RUN apk add --no-cache tini
WORKDIR /app
# Root-owned and read-only for everyone (a-w): uid 10001 reads, never modifies. Next's
# standalone output carries its own traced node_modules.
COPY --from=builder --chown=0:0 --chmod=a-w /repo/apps/web/.next/standalone /app/
COPY --from=builder --chown=0:0 --chmod=a-w /repo/apps/web/.next/static /app/apps/web/.next/static
COPY --from=builder --chown=0:0 --chmod=a-w /repo/apps/web/public /app/apps/web/public
# Mount point of the .next/cache emptyDir (the one path Next writes besides /tmp).
RUN mkdir -p /app/apps/web/.next/cache
# HOSTNAME: listen on all interfaces (Docker and k8s set HOSTNAME to the container or
# pod name otherwise). NEXT_MANUAL_SIG_HANDLE: lib/lifecycle.ts drains on SIGTERM
# (readiness off, WEB_SHUTDOWN_DELAY_S, store flush) instead of Next exiting at once.
ENV NODE_ENV=production \
    HOSTNAME=0.0.0.0 \
    PORT=3000 \
    NEXT_TELEMETRY_DISABLED=1 \
    NEXT_MANUAL_SIG_HANDLE=true \
    MATE_BUILD_SHA=${GIT_SHA} \
    HOME=/tmp
USER 10001:10001
EXPOSE 3000
# No HEALTHCHECK: k8s probes /healthz and /readyz; compose defines its own check.
ENTRYPOINT ["/sbin/tini", "--"]
CMD ["node", "/app/apps/web/server.js"]
