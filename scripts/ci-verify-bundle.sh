#!/bin/sh
# CI helper: fail-closed verification of a built release bundle.
#
# Confirms the bundle contains the CLI, the desktop shell and every native
# helper it claims to ship, checks the Moonshine PLATFORM.json matches the
# requested architecture, writes a `.sha256` sidecar and a machine-readable
# release manifest that records the source commit, architecture and signing
# status. Any missing or mismatched component aborts the release.
#
# Usage:
#   ci-verify-bundle.sh macos --app DIR --zip FILE --arch arm64 \
#       --version V --manifest FILE [--signing TEXT]
#   ci-verify-bundle.sh linux --archive FILE --arch x86_64 \
#       --version V --manifest FILE
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

usage() {
  cat >&2 <<'EOF'
Usage:
  ci-verify-bundle.sh macos --app DIR --zip FILE --arch arm64 --version V --manifest FILE [--signing TEXT]
  ci-verify-bundle.sh linux --archive FILE --arch x86_64 --version V --manifest FILE
EOF
  exit 2
}

KIND=${1:-}
[ -n "$KIND" ] || usage
shift
case "$KIND" in macos|linux) ;; *) usage ;; esac

APP=
ZIP=
ARCHIVE=
ARCH=
VERSION=
MANIFEST=
SIGNING=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --app) APP=${2:-}; shift 2 ;;
    --zip) ZIP=${2:-}; shift 2 ;;
    --archive) ARCHIVE=${2:-}; shift 2 ;;
    --arch) ARCH=${2:-}; shift 2 ;;
    --version) VERSION=${2:-}; shift 2 ;;
    --manifest) MANIFEST=${2:-}; shift 2 ;;
    --signing) SIGNING=${2:-}; shift 2 ;;
    *) usage ;;
  esac
done
[ -n "$ARCH" ] && [ -n "$VERSION" ] && [ -n "$MANIFEST" ] || usage

fail() { echo "verify-bundle: $1" >&2; exit 1; }
require_file() { [ -f "$1" ] || fail "missing required file: $1"; }
require_dir() { [ -d "$1" ] || fail "missing required directory: $1"; }

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    fail "no shasum/sha256sum available"
  fi
}

COMMIT=$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo "uncommitted")

if [ "$KIND" = macos ]; then
  [ -n "$APP" ] && [ -n "$ZIP" ] || usage
  require_dir "$APP"
  require_file "$ZIP"
  require_file "$APP/Contents/Info.plist"
  require_file "$APP/Contents/MacOS/SocketStream"
  require_file "$APP/Contents/MacOS/socket_stream"
  for helper in socket_stream_a11y socket_stream_ocr socket_stream_system_audio socket_stream_audio_stream; do
    require_file "$APP/Contents/Resources/target/native-helpers/$helper"
  done
  MOONSHINE="$APP/Contents/Resources/target/native-helpers/moonshine/socket_stream_moonshine"
  require_dir "$MOONSHINE"
  require_file "$MOONSHINE/PLATFORM.json"

  if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$APP/Contents/Info.plist" >/dev/null || fail "Info.plist failed plutil -lint"
  fi

  python3 - "$MOONSHINE/PLATFORM.json" "$ARCH" <<'PY' || fail "Moonshine PLATFORM.json does not match the requested architecture"
import json, sys
data = json.load(open(sys.argv[1]))
assert data.get("system") == "Darwin", data
assert data.get("machine") == sys.argv[2], data
PY

  if [ -z "$SIGNING" ]; then
    if command -v codesign >/dev/null 2>&1 && codesign -dv "$APP" 2>&1 | grep -q "Signature=adhoc"; then
      SIGNING="ad-hoc signed developer build (not notarized)"
    elif command -v codesign >/dev/null 2>&1 && codesign --verify --deep --strict "$APP" >/dev/null 2>&1; then
      SIGNING="signed with a local identity (verified, not notarized)"
    else
      SIGNING="unsigned or unverifiable (not notarized)"
    fi
  fi

  ARTIFACT=$(basename -- "$ZIP")
  ARTIFACT_PATH=$ZIP
  SHA=$(sha256_of "$ZIP")
else
  [ -n "$ARCHIVE" ] || usage
  require_file "$ARCHIVE"

  # Validate the archive by member name, never by substring: a member such as
  # "evil/bin/socket_stream" or "bin/socket_stream/../../etc/passwd" must not
  # satisfy a required path, and a symlink must not masquerade as a required
  # regular file. Only the single known PLATFORM.json member is ever extracted,
  # and only after every member name has been checked for traversal.
  python3 - "$ARCHIVE" "$ARCH" <<'PY' || fail "Linux archive validation failed"
import json
import sys
import tarfile

archive, arch = sys.argv[1], sys.argv[2]
required = [
    "bin/socket_stream",
    "apps/socket_stream_desktop/ui/linux-gtk.py",
    "scripts/linux-portal-capture.py",
    "scripts/linux-accessibility.py",
    "SOURCE-COMMIT.txt",
    "target/native-helpers/moonshine/socket_stream_moonshine/PLATFORM.json",
]


def die(message):
    sys.exit("archive is invalid: " + message)


with tarfile.open(archive, "r:gz") as handle:
    members = handle.getmembers()

    tops = set()
    by_path = {}
    for member in members:
        name = member.name
        if name.startswith("/") or name.startswith("\\"):
            die(f"absolute member path {name!r}")
        if "\\" in name:
            die(f"member path contains a backslash {name!r}")
        parts = [part for part in name.split("/") if part not in ("", ".")]
        if ".." in parts:
            die(f"member path escapes the archive root {name!r}")
        if not parts:
            continue
        tops.add(parts[0])
        by_path["/".join(parts)] = member

    if len(tops) != 1:
        die(f"expected exactly one top-level directory, found {sorted(tops)}")
    top = tops.pop()

    for relative in required:
        key = f"{top}/{relative}"
        member = by_path.get(key)
        if member is None:
            die(f"missing required path {key}")
        if not member.isfile():
            die(f"required path {key} is not a regular file (tar type {member.type!r})")

    platform_key = f"{top}/target/native-helpers/moonshine/socket_stream_moonshine/PLATFORM.json"
    extracted = handle.extractfile(by_path[platform_key])
    if extracted is None:
        die("Moonshine PLATFORM.json is not a readable regular file")
    data = json.load(extracted)

if data.get("system") != "Linux":
    die(f"Moonshine PLATFORM.json system is {data.get('system')!r}, expected 'Linux'")
if data.get("machine") != arch:
    die(f"Moonshine PLATFORM.json machine is {data.get('machine')!r}, expected {arch!r}")
print(f"archive ok: {len(by_path)} members, top-level {top!r}")
PY

  SIGNING="portable Linux archive (no platform code signing)"
  ARTIFACT=$(basename -- "$ARCHIVE")
  ARTIFACT_PATH=$ARCHIVE
  SHA=$(sha256_of "$ARCHIVE")
fi

# The checksum sidecar sits next to its artifact so a downloader can verify it
# in place, and the manifest records the same digest.
printf '%s  %s\n' "$SHA" "$ARTIFACT" > "$ARTIFACT_PATH.sha256"

MANIFEST_PATH="$MANIFEST" \
VERSION="$VERSION" \
KIND="$KIND" \
ARCH="$ARCH" \
SHA="$SHA" \
ARTIFACT="$ARTIFACT" \
SIGNING="$SIGNING" \
COMMIT="$COMMIT" \
python3 - <<'PY'
import datetime
import json
import os

manifest = {
    "schema": 1,
    "product": "socket_stream",
    "version": os.environ["VERSION"],
    "os": {"macos": "macOS", "linux": "Linux"}[os.environ["KIND"]],
    "arch": os.environ["ARCH"],
    "source_commit": os.environ["COMMIT"],
    "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "signing": os.environ["SIGNING"],
    "artifacts": [{"name": os.environ["ARTIFACT"], "sha256": os.environ["SHA"]}],
}
with open(os.environ["MANIFEST_PATH"], "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, indent=2, sort_keys=True)
    handle.write("\n")
print(json.dumps(manifest, indent=2, sort_keys=True))
PY

echo "verify-bundle: ok $ARTIFACT sha256=$SHA"
