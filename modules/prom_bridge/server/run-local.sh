#!/usr/bin/env bash
# Build (if needed) and run mate-prom on this machine, without Docker.
#   ./run-local.sh            resolve packages, compile, start on 127.0.0.1:8095
#   JAVA8=/path/to/java ...   use this Java 8 runtime
# Needs: a Java 8 runtime (ProM 6 runs on Java 8 only) and any JDK >= 9 for
# javac --release 8 and Ivy (or a JDK 8 for all three).
# The engine is restarted whenever it exits: after a crash, and after an admin
# changed the uploaded plugin jars (POST /restart). Ctrl-C stops both.
set -euo pipefail
cd "$(dirname "$0")"
JAVA8="${JAVA8:-${JAVA_HOME:+$JAVA_HOME/bin/java}}"
./build.sh
cp ProM.ini build/
cd build  # ProM reads ProM.ini from, and resolves LIB_FOLDER against, the working directory
export JAVA="${JAVA8:-java}" MATE_PROM_SUPERVISED=1 \
  MATE_PROM_BIND="${MATE_PROM_BIND:-127.0.0.1}" MATE_PROM_JAVA_OPTS="${MATE_PROM_JAVA_OPTS:--Xmx4g}"
pid=
trap '[ -n "$pid" ] && kill "$pid" 2>/dev/null; exit 0' INT TERM
while :; do
  ../start.sh &
  pid=$!
  wait "$pid" || echo "[mate-prom] engine exited ($?), starting again in 2 s" >&2
  sleep 2
done
