#!/bin/sh
# CI helper: publish-time gate for a release.
#
# Runs on the hosted publisher after both platform builds have uploaded their
# artifacts. Every expected asset for the version must exist, no unexpected
# asset may be present, every recorded checksum must match the file on disk, and
# every platform manifest must agree with the release version *and* with the
# commit the release tag resolves to. A missing, extra or mismatched asset
# aborts the publish so an incomplete or mislabelled release is never presented
# as complete.
#
# The expected commit is passed in by the publisher (resolved from the tag, not
# from HEAD), so a build made from the wrong revision cannot be published under
# this tag even if both platform manifests happen to agree with each other.
#
# Usage: ci-verify-release-assets.sh ASSET_DIR VERSION EXPECTED_TAG_COMMIT
set -eu

DIR=${1:-}
VERSION=${2:-}
EXPECTED_COMMIT=${3:-}
if [ -z "$DIR" ] || [ -z "$VERSION" ] || [ -z "$EXPECTED_COMMIT" ]; then
  echo "Usage: $0 ASSET_DIR VERSION EXPECTED_TAG_COMMIT" >&2
  exit 2
fi
[ -d "$DIR" ] || { echo "asset directory not found: $DIR" >&2; exit 1; }

# The expected commit must be a full resolved git object id. This rejects an
# empty value, a branch name, a short ref, or anything carrying a newline.
case "$EXPECTED_COMMIT" in
  *[!0-9a-f]*)
    echo "expected tag commit is not a hexadecimal object id: '$EXPECTED_COMMIT'" >&2
    exit 2
    ;;
esac
[ "${#EXPECTED_COMMIT}" -eq 40 ] || {
  echo "expected tag commit must be a full 40-char object id (got ${#EXPECTED_COMMIT})" >&2
  exit 2
}

cd "$DIR"

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    echo "no shasum/sha256sum available" >&2
    exit 1
  fi
}

MACOS_ZIP="socket_stream-$VERSION-macos-arm64.zip"
LINUX_TAR="socket_stream-$VERSION-linux-x86_64.tar.gz"
EXPECTED="$MACOS_ZIP
$MACOS_ZIP.sha256
release-manifest-macos-arm64.json
$LINUX_TAR
$LINUX_TAR.sha256
release-manifest-linux-x86_64.json"

missing=0
for name in $EXPECTED; do
  if [ ! -f "$name" ]; then
    echo "MISSING expected release asset: $name" >&2
    missing=1
  fi
done
[ "$missing" -eq 0 ] || { echo "refusing to publish an incomplete release" >&2; exit 1; }

# Reject anything that is not part of the exact, known asset set. SHA256SUMS and
# release-manifest.json are generated below by this script; everything else must
# be one of the six verified inputs. Hidden files (dotfiles such as .DS_Store)
# are enumerated too, because a bare `*` glob would skip them and let an
# unexpected hidden asset slip into the published release.
unexpected=0
for path in * .[!.]* ..?*; do
  [ -f "$path" ] || continue
  case "$path" in
    "$MACOS_ZIP" | "$MACOS_ZIP.sha256" | "release-manifest-macos-arm64.json" | \
    "$LINUX_TAR" | "$LINUX_TAR.sha256" | "release-manifest-linux-x86_64.json" | \
    "SHA256SUMS" | "release-manifest.json") ;;
    *)
      echo "UNEXPECTED release asset: $path" >&2
      unexpected=1
      ;;
  esac
done
[ "$unexpected" -eq 0 ] || { echo "refusing to publish unexpected assets" >&2; exit 1; }

for sidecar in "$MACOS_ZIP.sha256" "$LINUX_TAR.sha256"; do
  expected_hash=$(awk '{print $1}' "$sidecar")
  recorded_name=$(awk '{print $2}' "$sidecar")
  [ -f "$recorded_name" ] || { echo "checksum file references a missing file: $recorded_name" >&2; exit 1; }
  actual_hash=$(sha256_of "$recorded_name")
  [ "$expected_hash" = "$actual_hash" ] || {
    echo "checksum mismatch for $recorded_name" >&2
    echo "  expected $expected_hash" >&2
    echo "  actual   $actual_hash" >&2
    exit 1
  }
  echo "checksum ok: $recorded_name"
done

# Combined checksum file for humans and downstream verifiers.
: > SHA256SUMS
for artifact in "$MACOS_ZIP" "$LINUX_TAR"; do
  printf '%s  %s\n' "$(sha256_of "$artifact")" "$artifact" >> SHA256SUMS
done

# Merge the platform manifests and confirm they describe the release version and
# the exact commit the tag resolves to.
VERSION="$VERSION" EXPECTED_COMMIT="$EXPECTED_COMMIT" python3 - <<'PY'
import json
import os
import sys

version = os.environ["VERSION"]
expected_commit = os.environ["EXPECTED_COMMIT"]
paths = ["release-manifest-macos-arm64.json", "release-manifest-linux-x86_64.json"]
manifests = []
for path in paths:
    with open(path, encoding="utf-8") as handle:
        manifests.append(json.load(handle))

for manifest in manifests:
    if manifest.get("version") != version:
        sys.exit(f"manifest version {manifest.get('version')!r} != release version {version!r}")
    commit = manifest.get("source_commit")
    if commit != expected_commit:
        sys.exit(
            f"manifest source_commit {commit!r} does not match the commit the tag "
            f"resolves to ({expected_commit!r})"
        )

merged = {
    "schema": 1,
    "product": "socket_stream",
    "version": version,
    "source_commit": expected_commit,
    "platforms": [
        {
            "os": m["os"],
            "arch": m["arch"],
            "signing": m["signing"],
            "artifacts": m["artifacts"],
        }
        for m in manifests
    ],
}
with open("release-manifest.json", "w", encoding="utf-8") as handle:
    json.dump(merged, handle, indent=2, sort_keys=True)
    handle.write("\n")
print(json.dumps(merged, indent=2, sort_keys=True))
PY

echo "release assets verified for $VERSION at $EXPECTED_COMMIT"
