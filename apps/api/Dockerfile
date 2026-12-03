# syntax=docker/dockerfile:1.19@sha256:b6afd42430b15f2d2a4c5a02b919e98a525b785b1aaff16747d2f623364e39b6
# api image: platform + every bundled module prebuilt (venvs, JVM jar, panel bundles).
# Immutable at runtime: MODULES_PREBUILT=true verifies the baked artefacts and never
# installs; the only writable paths are /tmp and /app/data (emptyDirs). Runs as uid
# 10001, PID 1 is tini, no migration in CMD (the migrate Job runs it). Build from the
# repo root:
#
#   docker build -f apps/api/Dockerfile --build-arg GIT_SHA=$(git rev-parse HEAD) -t mate/api .
#
# Targets: `runtime` (default; k8s and smoke) and `compose` (docker-compose.yml: platform
# only, root, bind-mounted ./modules installed at boot, migrates on start - today's VM).
# Spec: docs/k8s/ha/06-images-ci.md §3.3.

# Empty = Docker Hub; CI sets the Harbor proxy-cache prefix (ending in "/").
ARG PROXY=""

FROM ${PROXY}library/eclipse-temurin:21-jre-jammy@sha256:a1f290685211bdddc1bae17d9de360807e6e2c21db84111d9420416786905e9c AS jre

# --- pybase: what every Python stage and the runtime share ---------------------------
FROM ${PROXY}library/python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS pybase

# tini - PID 1 (signal forwarding to uvicorn, zombie reaping; no -g: module workers
#        and offload children have their own process groups and PDEATHSIG).
# libgomp1 - OpenMP runtime for ortools (discovery) and TensorFlow (cv4cdd).
# postgresql-client-16 - pg_dump/pg_restore for storage/db_backup.py. The MAJOR
#        VERSION MUST MATCH THE SERVER (a newer pg_dump emits directives an older
#        server rejects on restore), so it comes from PGDG, not Debian. Bump with
#        the server.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tini libgomp1 postgresql-common \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends postgresql-client-16 \
    && rm -rf /var/lib/apt/lists/*

# Temurin JRE for JVM modules (`runtime: {kind: jvm}`, modules/PROTOCOL.md). A full JRE,
# not jlink'd: module jars may need any JDK module. jammy binaries run on bookworm.
COPY --from=jre /opt/java/openjdk /opt/java/openjdk

# uv from PyPI at the exact version dev and CI use (no ghcr.io pull, no floating tag).
RUN pip install --no-cache-dir uv==0.11.32

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    JAVA_HOME=/opt/java/openjdk \
    PATH=/app/.venv/bin:/opt/java/openjdk/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system

WORKDIR /app

# --- platform: /app/.venv + the api/SDK source (no modules) -------------------------
FROM pybase AS platform
# git: module manifests may name git dependencies (pcomp); the installer runs here at
# build time, and at boot in the compose target. Not in the runtime image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# Layer 1: third-party platform deps, keyed on the lock only. --frozen: install exactly
# what uv.lock pins; a stale lock fails the build (fix with `uv lock`).
COPY .python-version pyproject.toml uv.lock ./
COPY apps/api/pyproject.toml apps/api/README.md apps/api/
COPY packages/module-sdk-py/pyproject.toml packages/module-sdk-py/README.md packages/module-sdk-py/
RUN uv sync --frozen --no-dev --no-install-workspace --no-cache

COPY apps/api/src apps/api/src
COPY apps/api/alembic apps/api/alembic
COPY apps/api/alembic.ini apps/api/alembic.ini
COPY packages/module-sdk-py/src packages/module-sdk-py/src
RUN uv sync --frozen --no-dev --no-cache

EXPOSE 8000

# --- compose: docker-compose.yml's api (bind-mounted ./modules, venvs built at boot) --
FROM platform AS compose
# uv's own defaults again (as before the k8s image): subprocess modules may get a
# managed CPython under UV_PYTHON_INSTALL_DIR on the data volume.
ENV DATA_DIR=/app/data \
    MODULES_DIR=/app/modules \
    MODULES_PREBUILT=false \
    UV_PYTHON_DOWNLOADS=automatic \
    UV_PYTHON_PREFERENCE=managed
ENTRYPOINT ["/usr/bin/tini", "-e", "143", "--"]
# Single host, single replica: migrating on start is still right here (k8s uses the
# migrate Job and the runtime target, which never migrates).
CMD ["sh", "-c", "alembic -c apps/api/alembic.ini upgrade head && exec mate-api --host 0.0.0.0 --port 8000"]

# --- manifests: only what the dependency layer depends on ---------------------------
FROM pybase AS manifests
COPY modules /src/modules
RUN find /src/modules -mindepth 2 \( -type f -o -type l \) \
        ! -path '/src/modules/*/manifest.yaml' ! -path '/src/modules/*/pyproject.toml' -delete \
    && find /src/modules -mindepth 1 -type d -empty -delete

# --- builder: module venvs, code, warmups -------------------------------------------
FROM platform AS builder
ARG GIT_SHA=unknown
# Commit time of the last manifest change (CI computes it): rebuilds of one SHA then
# resolve identically. Empty = resolve against the index as of now.
ARG UV_EXCLUDE_NEWER=""
ENV MODULES_DIR=/app/modules \
    DATA_DIR=/tmp/build-data \
    MATE_BUILD_SHA=${GIT_SHA}

# Layer 2: venvs + third-party deps, keyed on the manifests (and the platform code
# above, which runs the installer). A code-only module change keeps this layer.
# Hardlinks from one in-RUN cache: identical wheels across venvs share inodes.
COPY --from=manifests /src/modules /app/modules
RUN if [ -z "$UV_EXCLUDE_NEWER" ]; then unset UV_EXCLUDE_NEWER; fi \
    && export UV_CACHE_DIR=/app/.uv-cache UV_LINK_MODE=hardlink \
    && python -m mate.api.modules.prebuild --modules-dir /app/modules --deps-only \
    && rm -rf /app/.uv-cache

# Layer 3: module code. Hashes match the deps layer, so this only installs each module
# project (--no-deps), writes .installed-hash, import-checks every module and writes
# /app/modules/.prebuilt-index.json. Any failure fails the build.
COPY modules /app/modules
RUN if [ -z "$UV_EXCLUDE_NEWER" ]; then unset UV_EXCLUDE_NEWER; fi \
    && export UV_CACHE_DIR=/app/.uv-cache UV_LINK_MODE=hardlink \
    && python -m mate.api.modules.prebuild --modules-dir /app/modules \
    && rm -rf /app/.uv-cache /tmp/build-data

# Warmups: tiktoken encodings (read-only at runtime via TIKTOKEN_CACHE_DIR), bytecode
# for everything (PYTHONDONTWRITEBYTECODE=1 at runtime), the Alembic head the migrate
# Job and backups compare against.
RUN if [ -x /app/modules/concept_drift_explainer/.venv/bin/python ]; then \
        TIKTOKEN_CACHE_DIR=/app/cache/tiktoken /app/modules/concept_drift_explainer/.venv/bin/python \
          -c "import tiktoken; [tiktoken.get_encoding(e) for e in ('cl100k_base', 'o200k_base')]"; \
    fi \
    && python -m compileall -q /app/modules /app/apps /app/packages \
    && alembic -c apps/api/alembic.ini heads | awk '{print $1}' > /app/ALEMBIC_HEAD \
    && test "$(wc -l < /app/ALEMBIC_HEAD)" -eq 1 \
    && rm -rf /tmp/build-data

# --- panels: module frontend bundles (the web image no longer makes them) -----------
FROM ${PROXY}library/node:22.18.0-bookworm-slim@sha256:752ea8a2f758c34002a0461bd9f1cee4f9a3c36d48494586f60ffce1fc708e0e AS panels
WORKDIR /bundler
COPY apps/web/scripts/bundler/package.json apps/web/scripts/bundler/package-lock.json ./
RUN npm ci --no-fund --no-audit
# Next to its node_modules, so the script's nodePaths fallback resolves the bundled
# (non-external) deps such as bpmn-js.
COPY apps/web/scripts/bundle-modules.mjs apps/web/lib/runtime-externals.json ./
COPY modules /src/modules
# The bundler exits non-zero on any panel error (no `;` here): a broken panel fails the
# build, not a user's page. /out holds only the .dist trees for the runtime stage.
RUN NODE_ENV=production FF_MODULES_DIR=/src/modules FF_RUNTIME_EXTERNALS=/bundler/runtime-externals.json \
        node bundle-modules.mjs \
    && mkdir -p /out \
    && cd /src/modules \
    && for d in */.dist; do mkdir -p "/out/${d%/.dist}" && cp -a "$d" "/out/${d%/.dist}/"; done

# --- runtime -------------------------------------------------------------------------
FROM pybase AS runtime
ARG GIT_SHA=unknown
ARG ALEMBIC_HEAD=""
ARG CREATED=""
LABEL org.opencontainers.image.revision=${GIT_SHA} \
      org.opencontainers.image.source=https://github.com/Process-Science-Community/MATE \
      org.opencontainers.image.created=${CREATED} \
      io.mate.alembic-head=${ALEMBIC_HEAD}

# Root-owned and read-only (a-w) for everyone: uid 10001 can read and execute, never
# modify. --chmod on the COPY instead of a later `chmod -R`, which would duplicate
# every file of /app into another multi-GB layer. Hard links survive the copy.
# The platform venv (~0.9 GB, changes with uv.lock) is its own layer, so a code-only
# commit does not re-ship it. Module venvs share one layer with the code (~4.4 GB):
# splitting them out is a follow-up (the project install of layer 3 writes into them).
COPY --from=builder --chown=0:0 --chmod=a-w /app/.venv /app/.venv
COPY --from=builder --chown=0:0 --chmod=a-w --exclude=.venv /app /app
COPY --from=panels --chown=0:0 --chmod=a-w /out/ /app/modules/

# panel_sha256 into the index, now that the bundles exist; then make the index
# read-only too. /app/data is the emptyDir mount point (and, on a single host, a
# volume uid 10001 must own).
RUN chmod u+w /app/modules /app/modules/.prebuilt-index.json \
    && python - <<'EOF'
import hashlib, json, os
from pathlib import Path

index = Path("/app/modules/.prebuilt-index.json")
data = json.loads(index.read_text())
for module_id, entry in data["modules"].items():
    panel = Path("/app/modules") / module_id / ".dist" / "panel.js"
    entry["panel_sha256"] = hashlib.sha256(panel.read_bytes()).hexdigest() if panel.is_file() else None
tmp = index.with_suffix(".tmp")
tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
os.replace(tmp, index)
EOF
RUN chmod a-w /app/modules /app/modules/.prebuilt-index.json \
    && if [ -n "$ALEMBIC_HEAD" ] && [ "$ALEMBIC_HEAD" != "$(cat /app/ALEMBIC_HEAD)" ]; then \
         echo "ALEMBIC_HEAD build arg $ALEMBIC_HEAD != $(cat /app/ALEMBIC_HEAD)" >&2; exit 1; \
       fi \
    && mkdir /app/data && chown 10001:10001 /app/data

ENV HOME=/tmp \
    TMPDIR=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    MPLCONFIGDIR=/tmp/.mpl \
    JAVA_TOOL_OPTIONS="-XX:-UsePerfData -Djava.util.prefs.userRoot=/tmp/.java" \
    MODULES_DIR=/app/modules \
    DATA_DIR=/app/data \
    MODULES_PREBUILT=true \
    UV_NO_CACHE=1 \
    TIKTOKEN_CACHE_DIR=/app/cache/tiktoken \
    MATE_BUILD_SHA=${GIT_SHA} \
    MATE_IMAGE=api

USER 10001:10001
EXPOSE 8000
# uvicorn re-raises SIGTERM after its graceful shutdown, so a clean stop exits 143;
# `-e 143` reports that as 0 (a crash still exits non-zero). No `-g` (see pybase).
ENTRYPOINT ["/usr/bin/tini", "-e", "143", "--"]
CMD ["mate-api", "--host", "0.0.0.0", "--port", "8000"]
