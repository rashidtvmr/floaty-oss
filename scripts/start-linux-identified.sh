#!/bin/sh
set -eu

# Keep GNOME's application identity attached to the GTK process.  Global
# Shortcuts rejects unowned processes with "An app id is required"; the
# desktop entry supplies the app id and systemd's app-gnome scope supplies the
# matching cgroup identity.  This wrapper never changes existing keybindings.
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
APPCTL=${PRACTICE_APPCTL:-$HOME/.local/bin/practice-appctl}
UNIT="app-gnome-io.github.socketstream.SocketStream-$$"

if [ ! -x "$APPCTL" ]; then
    echo "practice-appctl not found: $APPCTL" >&2
    exit 2
fi
if ! command -v systemd-run >/dev/null 2>&1; then
    echo "systemd-run is required for GNOME portal application identity" >&2
    exit 2
fi

exec systemd-run --user --scope --quiet --collect --unit="$UNIT" \
    --working-directory="$ROOT" -- "$APPCTL" socket-stream start
