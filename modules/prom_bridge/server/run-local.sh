#!/usr/bin/env bash
# Build (if needed) and run mate-prom on this machine, without Docker.
#   ./run-local.sh            resolve packages, compile, start on 127.0.0.1:8095
#   JAVA8=/path/to/java ...   use this Java 8 runtime
# Needs: a Java 8 runtime (ProM 6 runs on Java 8 only) and any JDK >= 9 for
# javac --release 8 and Ivy (or a JDK 8 for all three).
set -euo pipefail
cd "$(dirname "$0")"
JAVA8="${JAVA8:-${JAVA_HOME:+$JAVA_HOME/bin/java}}"
JAVA8="${JAVA8:-java}"
./build.sh
cp ProM.ini build/
cd build  # ProM reads ProM.ini from, and resolves LIB_FOLDER against, the working directory
exec env MATE_PROM_BIND="${MATE_PROM_BIND:-127.0.0.1}" "$JAVA8" ${MATE_PROM_JAVA_OPTS:--Xmx4g} \
  -Djava.awt.headless=true \
  -Djava.system.class.loader=org.processmining.framework.util.ProMClassLoader \
  -Djava.util.Arrays.useLegacyMergeSort=true \
  -Djava.util.prefs.PreferencesFactory=java.util.prefs.FileSystemPreferencesFactory \
  -Djava.util.prefs.userRoot=prefs -Djava.util.prefs.systemRoot=prefs \
  -cp "classes:packages/*:lib/*" org.mate.prom.Server
