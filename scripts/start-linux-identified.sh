#!/bin/sh
set -eu

# Keep GNOME's application identity attached to the GTK process.  Global
# Shortcuts rejects unowned processes with "An app id is required"; the
# desktop entry supplies the app id and systemd's app-gnome scope supplies the
# matching cgroup identity.  This wrapper never changes existing keybindings.
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
APPCTL=${PRACTICE_APPCTL:-$HOME/.local/bin/practice-appctl}
UNIT="app-gnome-io.github.socketstream.SocketStream-$$"
TMPROOT=${SOCKET_STREAM_TMPDIR:-${XDG_CACHE_HOME:-$HOME/.cache}/ss-tmp}
LOCKFILE=${SOCKET_STREAM_LOCKFILE:-${XDG_RUNTIME_DIR:-$HOME/.cache}/socketstream-start.lock}

mkdir -p "$TMPROOT" "$(dirname -- "$LOCKFILE")"
chmod 700 "$TMPROOT"
if [ ! -d "$TMPROOT" ] || [ ! -w "$TMPROOT" ]; then
    echo "SocketStream temporary directory is not writable: $TMPROOT" >&2
    exit 1
fi
if ! command -v flock >/dev/null 2>&1; then
    echo "flock is required to prevent duplicate SocketStream controllers" >&2
    exit 2
fi
exec 9>"$LOCKFILE"
if ! flock -n 9; then
    echo "SocketStream is already running" >&2
    exit 1
fi

if [ ! -x "$APPCTL" ]; then
    echo "practice-appctl not found: $APPCTL" >&2
    exit 2
fi
if ! command -v systemd-run >/dev/null 2>&1; then
    echo "systemd-run is required for GNOME portal application identity" >&2
    exit 2
fi

export TMPDIR="$TMPROOT" TEMP="$TMPROOT" TMP="$TMPROOT"
exec systemd-run --user --scope --quiet --collect --wait --unit="$UNIT" \
    --working-directory="$ROOT" -- "$APPCTL" socket-stream start
