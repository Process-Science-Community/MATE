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
COPY --chown=prom ProM.ini ./
USER prom
ENV MATE_PROM_PORT=8095 \
    MATE_PROM_JAVA_OPTS="-XX:MaxRAMPercentage=75"
EXPOSE 8095
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=5 \
  CMD curl -sf http://localhost:8095/health >/dev/null || exit 1
# Same flags as run-local.sh: headless, ProM's class loader, private
# preferences root (ProM caches its plugin list there).
CMD exec java $MATE_PROM_JAVA_OPTS -Djava.awt.headless=true \
  -Djava.system.class.loader=org.processmining.framework.util.ProMClassLoader \
  -Djava.util.Arrays.useLegacyMergeSort=true \
  -Djava.util.prefs.PreferencesFactory=java.util.prefs.FileSystemPreferencesFactory \
  -Djava.util.prefs.userRoot=prefs -Djava.util.prefs.systemRoot=prefs \
  -cp "classes:packages/*:lib/*" org.mate.prom.Server
