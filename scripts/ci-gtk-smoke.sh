#!/bin/sh
# CI helper: headless GTK checks on Linux.
#
# Three layers run, all on a synthetic X server, none on a real desktop:
#
#   1. Startup smoke: the GTK shell must open a window and stay alive. A clean
#      exit before the timeout means it crashed during startup.
#   2. Feature checks: tests/gtk_workspace_checks.py drives the real GTK
#      controller (conversation feed, pinning, history, copy, appearance,
#      provider dialogs, and the native CLI loopback when opted in).
#   3. Global-shortcut checks: tests/gtk_global_shortcut_checks.py drives the
#      real controller wiring and, on a real X11 display, real XGrabKey passive
#      grabs.
#
# The display is Xvfb, so no global shortcut is ever registered on a user's
# desktop, and no screen, audio, portal or credential is touched. The session is
# forced to X11 with the Wayland display cleared so the GTK backend and the
# shortcut tests take the X11 path deterministically. All GTK subprocesses also
# run with a private config tree and runtime dir (default provider: mock) created
# after the build and removed on exit, so the invoking user's profiles, API keys
# and single-instance lock are never read or written -- HOME stays untouched.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

# The GTK bindings (python3-gi) live in the distro interpreter, not in a
# setup-python toolchain, so default to the system interpreter.
PYTHON=${SOCKET_STREAM_GTK_PYTHON:-/usr/bin/python3}
GUI=apps/socket_stream_desktop/ui/linux-gtk.py
LOG=${SOCKET_STREAM_GTK_LOG:-"$ROOT/target/ci-gtk-smoke.log"}
TIMEOUT=${SOCKET_STREAM_GTK_TIMEOUT:-5}
WORKSPACE_CHECKS=tests/gtk_workspace_checks.py
SHORTCUT_CHECKS=tests/gtk_global_shortcut_checks.py

for tool in xvfb-run xdotool xprop; do
  command -v "$tool" >/dev/null 2>&1 || {
    echo "$tool is required for the headless GTK checks" >&2
    exit 1
  }
done
[ -f "$GUI" ] || { echo "missing GTK shell: $GUI" >&2; exit 1; }
[ -f "$WORKSPACE_CHECKS" ] || { echo "missing $WORKSPACE_CHECKS" >&2; exit 1; }
[ -f "$SHORTCUT_CHECKS" ] || { echo "missing $SHORTCUT_CHECKS" >&2; exit 1; }

echo "== Build CLI for the GTK shell =="
cargo build --locked -p socket_stream

# Point the shell and the opt-in native integration checks at the CLI built from
# this checkout. No file is copied into the user's tree.
CLI_BIN="$ROOT/target/debug/socket_stream"
[ -x "$CLI_BIN" ] || { echo "current CLI not found at $CLI_BIN" >&2; exit 1; }
export SOCKET_STREAM_CLI="$CLI_BIN"

# Force the isolated X11 session: never inherit a Wayland session or a desktop
# identifier that would change the backend or the shortcut path.
export XDG_SESSION_TYPE=x11
export GDK_BACKEND=x11
unset WAYLAND_DISPLAY
unset XDG_CURRENT_DESKTOP
# Never inherit a synthetic uinput device from the surrounding environment. On a
# self-hosted host this variable could otherwise point the GTK input checks at a
# real /dev/uinput device and inject events into the physical desktop. The checks
# must use only XTest against Xvfb.
unset SOCKET_STREAM_GTK_UINPUT_FD

# Isolate configuration, saved provider settings and the single-instance runtime
# lock from the invoking user. A dedicated CI account usually has none of these,
# but this helper can also run from an interactive shell or a persistent
# self-hosted user: a real provider profile, API key or a stale runtime lock must
# never be read by (or written through) the GTK shell. This happens AFTER the
# cargo build above so the Rust toolchain keeps the real HOME and credentials.
PRIVATE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/socketstream-ci-gtk.XXXXXX")
cleanup_private_dir() {
  if [ -n "${PRIVATE_DIR:-}" ] && [ -d "$PRIVATE_DIR" ]; then
    rm -rf -- "$PRIVATE_DIR"
  fi
}
trap cleanup_private_dir EXIT
trap 'exit 1' HUP INT TERM

CONFIG_HOME="$PRIVATE_DIR/config"
RUNTIME_DIR="$PRIVATE_DIR/runtime"
CONFIG_DIR="$CONFIG_HOME/socket_stream"
mkdir -p "$CONFIG_DIR" "$RUNTIME_DIR"
chmod 0700 "$CONFIG_HOME" "$CONFIG_DIR" "$RUNTIME_DIR"

# Minimal, credential-free config and provider book: the mock provider needs no
# API key, base URL or network, so nothing here can carry a user credential.
# provider-settings.json is written 0600 and the directory 0700 to satisfy the
# same-mode checks the app applies to its real settings files.
CONFIG_FILE="$CONFIG_DIR/config.json"
PROVIDER_FILE="$CONFIG_DIR/provider-settings.json"
printf '%s\n' '{}' >"$CONFIG_FILE"
printf '%s\n' '{"version":2,"SOCKET_STREAM_PROVIDER":"mock"}' >"$PROVIDER_FILE"
chmod 0600 "$CONFIG_FILE" "$PROVIDER_FILE"

# Export before the first GTK subprocess (the startup smoke) so every one of
# them -- startup, feature checks and shortcut checks -- reads this private tree
# instead of the user's profile or runtime lock. HOME is deliberately untouched.
export XDG_CONFIG_HOME="$CONFIG_HOME"
export SOCKET_STREAM_CONFIG="$CONFIG_FILE"
export XDG_RUNTIME_DIR="$RUNTIME_DIR"

run_xvfb() {
  xvfb-run -a -s "-screen 0 1920x1080x24" "$@"
}

mkdir -p "$(dirname -- "$LOG")"

echo "== GTK startup smoke under Xvfb (expecting timeout $TIMEOUT) =="
set +e
timeout "${TIMEOUT}s" xvfb-run -a "$PYTHON" "$GUI" >"$LOG" 2>&1
code=$?
set -e
if [ "$code" -ne 124 ]; then
  cat "$LOG" >&2
  echo "GTK window exited too early (exit $code); expected the timeout 124" >&2
  exit 1
fi
echo "GTK startup smoke passed: window stayed open for ${TIMEOUT}s under Xvfb."

echo "== GTK workspace feature checks (conversation feed, panel, appearance) =="
SOCKET_STREAM_GTK_NATIVE_E2E=1 \
SOCKET_STREAM_GTK_POINTER_CHECKS=1 \
  run_xvfb "$PYTHON" "$WORKSPACE_CHECKS"

echo "== GTK global-shortcut checks (real X11 passive grabs) =="
SOCKET_STREAM_GTK_NATIVE_E2E=1 \
  run_xvfb "$PYTHON" "$SHORTCUT_CHECKS"

echo "GTK checks passed: startup smoke, workspace features and global shortcuts."
