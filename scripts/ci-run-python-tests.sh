#!/bin/sh
# CI helper: Python syntax checks plus the unit and acceptance suites.
#
# The suites are discovered at run time. Never pin a test count here: other
# agents add and remove tests concurrently, and a pinned count would either
# mask a regression or fail a green tree.
#
# The current CLI is compiled first so the acceptance suite exercises this
# checkout. Acceptance tests skip themselves when no binary is present, so a
# stale `target/debug/socket_stream` would otherwise silently stand in for the
# code under review.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

PYTHON=${PYTHON:-python3}
MODE=all
for argument in "$@"; do
  case "$argument" in
    --unit) MODE=unit ;;
    --acceptance) MODE=acceptance ;;
    --all) MODE=all ;;
    *)
      echo "Usage: $0 [--unit|--acceptance|--all]" >&2
      exit 2
      ;;
  esac
done

echo "== Python syntax check =="
# Discover every shipped script and UI module instead of a fixed list, so a new
# module cannot silently escape the gate. py_compile only compiles: it never
# imports GTK, reads a user config or touches the desktop.
#
# The file list is passed null-delimited (find -print0 | sort -z | xargs -0) so a
# path containing spaces or other shell metacharacters can never be word-split or
# glob-expanded into the wrong argument.
SYNTAX_COUNT=$(find scripts apps/socket_stream_desktop/ui \
  -type f -name '*.py' ! -path '*/__pycache__/*' -print | wc -l | tr -d ' ')
[ "$SYNTAX_COUNT" -gt 0 ] || { echo "no Python syntax targets found" >&2; exit 1; }
find scripts apps/socket_stream_desktop/ui \
  -type f -name '*.py' ! -path '*/__pycache__/*' -print0 \
  | sort -z \
  | xargs -0 "$PYTHON" -m py_compile

if [ "$MODE" = unit ] || [ "$MODE" = all ]; then
  echo "== Python dependencies =="
  # tests/test_release_pipeline.py imports PyYAML. The interpreter that runs the
  # full suite must be able to import it; a missing dependency is a hard failure
  # so a green run never silently skips the workflow contract tests. CI installs
  # it explicitly (see .github/workflows/ci.yml); this script never installs
  # anything. Prerequisite: PyYAML for the interpreter in $PYTHON.
  if ! "$PYTHON" -c 'import yaml' >/dev/null 2>&1; then
    echo "PyYAML is required by the unit suite but is not importable by $PYTHON" >&2
    echo "Install it for that interpreter, for example:" >&2
    echo "  $PYTHON -m pip install --disable-pip-version-check pyyaml" >&2
    exit 1
  fi
  echo "ok   PyYAML available for $PYTHON"
fi

echo "== Build current CLI =="
cargo build --locked -p socket_stream

if [ "$MODE" = unit ] || [ "$MODE" = all ]; then
  echo "== Unit tests (tests/) =="
  "$PYTHON" -m unittest discover -s tests -p 'test_*.py' -v
fi

if [ "$MODE" = acceptance ] || [ "$MODE" = all ]; then
  echo "== Acceptance tests (tests/acceptance/) =="
  # tests/acceptance is intentionally not a Python package, so it is excluded
  # from `discover -s tests` and must be discovered separately.
  "$PYTHON" -m unittest discover -s tests/acceptance -p 'test_*.py' -v
fi
