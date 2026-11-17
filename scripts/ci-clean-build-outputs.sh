#!/bin/sh
# CI helper: remove only the build outputs this pipeline creates.
#
# Never clear broad paths such as dist/ or target/ wholesale. The working copy
# may hold user builds, other agents' artifacts, or unrelated dist/ trees. Only
# the exact files and directories produced by the release pipeline are removed.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DIST=${SOCKET_STREAM_DIST_DIR:-"$ROOT/dist"}

removed=0
remove() {
  for path in "$@"; do
    if [ -e "$path" ]; then
      rm -rf -- "$path"
      echo "removed $path"
      removed=1
    fi
  done
}

remove "$DIST/SocketStream.app"

for pattern in \
  "$DIST"/socket_stream_linux-*.tar.gz \
  "$DIST"/socket_stream_linux-*.tar.gz.sha256 \
  "$DIST"/socket_stream-*.tar.gz \
  "$DIST"/socket_stream-*.tar.gz.sha256 \
  "$DIST"/socket_stream-*.zip \
  "$DIST"/socket_stream-*.zip.sha256 \
  "$DIST"/release-manifest-*.json \
  "$DIST"/release-manifest.json \
  "$DIST"/SHA256SUMS; do
  if [ -e "$pattern" ]; then
    remove "$pattern"
  fi
done

# Moonshine freeze/venv outputs and the staged native helper bundle.
remove "$ROOT/target/native-helpers/moonshine"
remove "$ROOT/target/moonshine-build-venv"
remove "$ROOT/target/moonshine-assets"
remove "$ROOT/target/moonshine-freeze"
remove "$ROOT/target/moonshine-downloads"

if [ "$removed" -eq 0 ]; then
  echo "nothing to clean"
fi
