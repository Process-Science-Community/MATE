# syntax=docker/dockerfile:1.19
# (1.19: COPY --exclude is stable.)
# Landing page + generated docs site as a static nginx image (k8s; the VM keeps
# serving landing/ from Caddy). Build from the repo root:
#
#   docker build -f landing/Dockerfile -t mate/landing .
#
# The build context is filtered by landing/Dockerfile.dockerignore (BuildKit reads
# it instead of the root .dockerignore), so only the served files reach the image.
# Runs read-only as uid 101 on :8080; the only writable path is /tmp (emptyDir).
# Spec: docs/k8s/ha/06-images-ci.md §3.5.4. Smoke: scripts/ci/image_smoke.py --kind landing.

# Empty = Docker Hub; CI sets the Harbor proxy-cache prefix (ending in "/").
ARG PROXY=""
FROM ${PROXY}nginxinc/nginx-unprivileged:1.30.6-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03

ARG GIT_SHA=unknown
LABEL org.opencontainers.image.title="mate-landing" \
      org.opencontainers.image.source="https://github.com/Process-Science-Community/MATE" \
      org.opencontainers.image.revision="${GIT_SHA}"

COPY landing/nginx.conf /etc/nginx/nginx.conf
# COPY leaves the files root-owned, so uid 101 can read but never modify them.
# nginx.conf is in the context for the line above but is not part of the site.
COPY --exclude=nginx.conf landing/ /usr/share/nginx/html/

USER 101:101
EXPOSE 8080
STOPSIGNAL SIGQUIT
# Bypass /docker-entrypoint.sh: its hooks try to rewrite /etc/nginx/conf.d, which
# is pointless here (nginx.conf includes nothing from it) and fails on a read-only rootfs.
ENTRYPOINT ["nginx", "-g", "daemon off;"]
