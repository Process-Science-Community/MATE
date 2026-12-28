# MATE ProM engine: ProM 6 plugins behind a small HTTP API (see ../README.md).
# ProM needs Java 8. Build context: this directory.
FROM eclipse-temurin:8-jdk AS build
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY ivy.xml ivysettings.xml build.sh ./
COPY src ./src
RUN ./build.sh && rm -rf build/ivy-cache build/tools build/resolve.log

FROM eclipse-temurin:8-jre
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/* \
 && useradd --system --create-home --home-dir /prom prom
WORKDIR /prom
COPY --from=build --chown=prom /src/build/packages ./packages
COPY --from=build --chown=prom /src/build/lib ./lib
COPY --from=build --chown=prom /src/build/classes ./classes
COPY --chown=prom ProM.ini start.sh ./
# Uploaded plugin jars (admin panel); mount a volume here to keep them.
RUN mkdir extensions && chown prom extensions
USER prom
# MATE_PROM_SUPERVISED: the container restarts when the engine exits (compose:
# restart: unless-stopped), so POST /restart may exit to load new jars.
ENV MATE_PROM_PORT=8095 \
    MATE_PROM_SUPERVISED=1 \
    MATE_PROM_JAVA_OPTS="-XX:MaxRAMPercentage=75"
EXPOSE 8095
VOLUME /prom/extensions
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=5 \
  CMD curl -sf -H "X-Mate-Prom-Token: $MATE_PROM_TOKEN" http://localhost:8095/health >/dev/null || exit 1
CMD ["./start.sh"]
