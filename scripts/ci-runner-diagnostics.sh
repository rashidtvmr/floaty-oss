#!/bin/sh
# CI helper: read-only preflight for a dedicated self-hosted release runner.
#
# Never installs, registers, downloads or authenticates anything. It only
# reports whether the tooling the release jobs require is present, and whether
# the host architecture matches the bundle it is expected to build. With
# --strict it exits non-zero when something is missing so a release job fails
# closed instead of producing a wrong-architecture bundle.
set -eu

PLATFORM=auto
STRICT=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --platform) PLATFORM=${2:-}; shift 2 ;;
    --strict) STRICT=1; shift ;;
    *)
      echo "Usage: $0 [--platform macos|linux|auto] [--strict]" >&2
      exit 2
      ;;
  esac
done

if [ "$PLATFORM" = auto ]; then
  case "$(uname -s)" in
    Darwin) PLATFORM=macos ;;
    Linux) PLATFORM=linux ;;
    *) PLATFORM=unknown ;;
  esac
fi

MISSING=0
check() {
  if command -v "$2" >/dev/null 2>&1; then
    echo "ok   $1 ($2)"
  else
    echo "MISS $1 ($2)"
    MISSING=1
  fi
}

echo "Runner diagnostics: platform=$PLATFORM host=$(uname -s) arch=$(uname -m)"
# The self-hosted builders never call `gh`: only the hosted publisher does, and
# GitHub-hosted runners ship it preinstalled. It is therefore not required here.
check "git" git
check "cargo" cargo
check "rustup" rustup
check "rustfmt" rustfmt
check "cargo-clippy" cargo-clippy
check "python3" python3
# tests/test_release_pipeline.py imports PyYAML, and the release jobs run the
# full Python suite, so the interpreter that runs it must be able to import it.
if python3 -c 'import yaml' >/dev/null 2>&1; then
  echo "ok   PyYAML for python3 (unit suite)"
else
  echo "MISS PyYAML for python3 (unit suite)"
  MISSING=1
fi

if [ "$PLATFORM" = macos ]; then
  check "swiftc" swiftc
  check "codesign" codesign
  check "plutil" plutil
  check "ditto" ditto
  check "shasum" shasum
  if command -v python3.12 >/dev/null 2>&1; then
    echo "ok   python3.12 (Moonshine build)"
  else
    echo "MISS python3.12 (Moonshine build)"
    MISSING=1
  fi
  if [ "$(uname -m)" = arm64 ]; then
    echo "ok   host architecture arm64"
  else
    echo "MISS host architecture is $(uname -m); the macOS bundle targets arm64"
    MISSING=1
  fi
elif [ "$PLATFORM" = linux ]; then
  check "cargo-zigbuild" cargo-zigbuild
  check "zig" zig
  check "xvfb-run" xvfb-run
  check "xdotool" xdotool
  check "xprop" xprop
  check "shasum" shasum
  check "file" file
  check "tar" tar
  # The Linux release job runs `python3.12 scripts/build-moonshine.py`, so the
  # interpreter is required by name, not only as `python3`.
  if command -v python3.12 >/dev/null 2>&1; then
    echo "ok   python3.12 (Moonshine build)"
  else
    echo "MISS python3.12 (Moonshine build)"
    MISSING=1
  fi
  if /usr/bin/python3 -c "import gi" >/dev/null 2>&1; then
    echo "ok   python3-gi (GTK checks)"
  else
    echo "MISS python3-gi (GTK checks)"
    MISSING=1
  fi
  if [ "$(uname -m)" = x86_64 ]; then
    echo "ok   host architecture x86_64"
  else
    echo "MISS host architecture is $(uname -m); the Linux bundle targets x86_64"
    MISSING=1
  fi
else
  echo "unknown platform; expected macOS or Linux" >&2
  MISSING=1
fi

if [ "$MISSING" -ne 0 ]; then
  echo "runner diagnostics: required tooling is missing" >&2
  if [ "$STRICT" -eq 1 ]; then
    exit 1
  fi
fi
exit 0
