#!/bin/sh
# Start the engine once, from its install folder (build/ locally, /prom in Docker).
#   JAVA (java), MATE_PROM_JAVA_OPTS, MATE_PROM_EXTENSIONS_DIR (extensions)
# A start that never reached "listening" leaves $ext/.booting behind (the
# server deletes it once up). The next start then moves the uploaded jars to
# $ext/disabled, so a broken upload cannot keep the engine down.
ext="${MATE_PROM_EXTENSIONS_DIR:-extensions}"
mkdir -p "$ext"
if [ -e "$ext/.booting" ] && ls "$ext"/*.jar >/dev/null 2>&1; then
  mkdir -p "$ext/disabled"
  mv "$ext"/*.jar "$ext/disabled/"
  echo "[mate-prom] the last start failed: uploaded jars moved to $ext/disabled" >&2
fi
touch "$ext/.booting"
# Logs and nets a killed engine was reading or writing at that moment.
rm -f "${TMPDIR:-/tmp}"/mate-log-* "${TMPDIR:-/tmp}"/mate-net-*
# Headless, ProM's class loader, private preferences root (ProM caches its plugin list there).
exec "${JAVA:-java}" ${MATE_PROM_JAVA_OPTS:-} -Djava.awt.headless=true \
  -Djava.system.class.loader=org.processmining.framework.util.ProMClassLoader \
  -Djava.util.Arrays.useLegacyMergeSort=true \
  -Djava.util.prefs.PreferencesFactory=java.util.prefs.FileSystemPreferencesFactory \
  -Djava.util.prefs.userRoot=prefs -Djava.util.prefs.systemRoot=prefs \
  -cp "classes:packages/*:$ext/*:lib/*" org.mate.prom.Server
