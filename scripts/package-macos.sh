#!/bin/sh
# Create and verify a ZIP, optionally with a local QA installer package.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
DIST_DIR=${SOCKET_STREAM_DIST_DIR:-"$ROOT/dist"}
mkdir -p "$DIST_DIR"
DIST_DIR=$(CDPATH= cd -- "$DIST_DIR" && pwd)
STAGING=$(mktemp -d "$DIST_DIR/.macos-package.XXXXXXXX")
trap 'rm -rf "$STAGING"' EXIT HUP INT TERM

SOCKET_STREAM_DIST_DIR="$STAGING" "$ROOT/scripts/build-macos-app.sh" --no-install
BUNDLE="$STAGING/SocketStream.app"
PYTHON=${SOCKET_STREAM_BUILD_PYTHON:-python3.12}
verify_bundle() {
    codesign --verify --deep --strict "$1"
    "$1/Contents/MacOS/SocketStream" --self-test
    "$1/Contents/Resources/target/native-helpers/moonshine/socket_stream_moonshine/socket_stream_moonshine" --check
    helpers="$1/Contents/Resources/target/native-helpers"
    "$helpers/socket_stream_transcribe" --check --model "$helpers/transcribe-model.gguf"
}
"$PYTHON" "$ROOT/scripts/check-macos-deployment.py" "$BUNDLE"
verify_bundle "$BUNDLE"
# The staged bundle must also report answer-window privacy as applied;
# SOCKET_STREAM_INSTALL_DIR points the check at the staging tree.
SOCKET_STREAM_INSTALL_DIR="$STAGING" "$BUNDLE/Contents/MacOS/socket_stream" privacy-setup --install
NAME="socket_stream_macos-$(uname -m)-$(date +%Y%m%d).zip"
ditto -c -k --keepParent "$BUNDLE" "$STAGING/$NAME"
(cd "$STAGING" && shasum -a 256 "$NAME") > "$STAGING/$NAME.sha256"
ditto -x -k "$STAGING/$NAME" "$STAGING/unpacked"
UNPACKED="$STAGING/unpacked/SocketStream.app"
verify_bundle "$UNPACKED"
# The unpacked ZIP is a verification copy, not a second installer input.
# Release its disk space before building the PKG with the large speech model.
rm -rf "$STAGING/unpacked"

if [ "${SOCKET_STREAM_BUILD_QA_PKG:-0}" = 1 ]; then
    PKG="${NAME%.zip}-qa.pkg"
    VERSION=$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$BUNDLE/Contents/Info.plist")
    pkgbuild --root "$BUNDLE" --identifier dev.socketstream.app --version "$VERSION" \
        --install-location /Applications/SocketStream.app "$STAGING/$PKG"
    rm -rf "$BUNDLE"
    pkgutil --expand-full "$STAGING/$PKG" "$STAGING/expanded"
    "$PYTHON" - "$STAGING/expanded/PackageInfo" "$VERSION" <<'PY'
import sys
import xml.etree.ElementTree as ET

package = ET.parse(sys.argv[1]).getroot()
expected = {
    "identifier": "dev.socketstream.app",
    "version": sys.argv[2],
    "install-location": "/Applications/SocketStream.app",
}
if package.tag != "pkg-info" or any(package.get(k) != v for k, v in expected.items()):
    raise SystemExit("Unexpected macOS installer metadata; package not published.")
PY
    verify_bundle "$STAGING/expanded/Payload"
    (cd "$STAGING" && shasum -a 256 "$PKG") > "$STAGING/$PKG.sha256"
    mv "$STAGING/$PKG" "$STAGING/$PKG.sha256" "$DIST_DIR/"
    printf 'Unnotarized macOS QA installer: %s\n' "$DIST_DIR/$PKG"
fi
mv "$STAGING/$NAME" "$STAGING/$NAME.sha256" "$DIST_DIR/"
printf 'macOS archive: %s\n' "$DIST_DIR/$NAME"
