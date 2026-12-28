#!/usr/bin/env bash
# Resolve the ProM packages of ivy.xml and compile the server into build/.
#   build/packages/  ProM package jars (scanned for plugins at start-up)
#   build/lib/       third-party libraries (not scanned: ProM.ini LIB_FOLDER)
#   build/classes/   the server
# Re-resolves only when ivy.xml or ivysettings.xml changed.
set -euo pipefail
cd "$(dirname "$0")"
IVY_VERSION=2.5.2
mkdir -p build/tools
[ -f build/tools/ivy.jar ] || curl -sfL -o build/tools/ivy.jar \
  "https://repo1.maven.org/maven2/org/apache/ivy/ivy/$IVY_VERSION/ivy-$IVY_VERSION.jar"

sha() { if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi; }
stamp=$(cat ivy.xml ivysettings.xml | sha | cut -c1-16)
if [ "$(cat build/.resolved 2>/dev/null || true)" != "$stamp" ]; then
  rm -rf build/jars
  java -Divy.cache.dir="$PWD/build/ivy-cache" -jar build/tools/ivy.jar \
    -settings ivysettings.xml -ivy ivy.xml -confs default \
    -retrieve 'build/jars/[organisation]/[artifact]-[revision](-[classifier]).[ext]' >build/resolve.log 2>&1 \
    || { tail -30 build/resolve.log; exit 1; }
  # Only now: a failed resolve (offline, GitHub down) keeps the engine that is there.
  rm -rf build/packages build/lib
  mkdir -p build/packages build/lib
  mv build/jars/prom/*.jar build/packages/
  find build/jars -name '*.jar' -exec mv {} build/lib/ \;
  rm -rf build/jars
  echo "$stamp" >build/.resolved
fi

rm -rf build/classes && mkdir -p build/classes
# javac 8 itself has no --release.
if javac --release 8 -version >/dev/null 2>&1; then target=(--release 8); else target=(-source 8 -target 8); fi
javac "${target[@]}" -nowarn -encoding UTF-8 -cp "build/packages/*:build/lib/*" -d build/classes src/org/mate/prom/*.java
echo "mate-prom built: $(ls build/packages | wc -l | tr -d ' ') ProM packages, $(ls build/lib | wc -l | tr -d ' ') libraries"
