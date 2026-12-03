#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
BIN=${SOCKET_STREAM_INSTALL_BIN:-$HOME/.local/bin}
APPS=${XDG_DATA_HOME:-$HOME/.local/share}/applications

usage() {
    printf 'Usage: %s [--setup-mutter-guard BUNDLE]\n' "$0" >&2
    printf 'BUNDLE must contain one build/, install/, source .dsc, and capture .patch.\n' >&2
    exit 2
}

setup_mutter_guard() {
    bundle=$1
    [ "$(uname -s)" = Linux ] || { printf 'Mutter guard unsupported on this OS (Linux GNOME only).\n' >&2; return 1; }
    [ -d "$bundle" ] || { printf 'Mutter guard bundle not found: %s\n' "$bundle" >&2; return 1; }
    build=$(find "$bundle" -mindepth 1 -maxdepth 1 -type d -name 'build*' -print -quit)
    destdir=$(find "$bundle" -mindepth 1 -maxdepth 1 -type d \( -name 'install*' -o -name 'destdir*' \) -print -quit)
    dsc=$(find "$bundle" -type f -name '*.dsc' -print -quit)
    patch=$(find "$bundle" -type f \( -name '*.patch' -o -name 'capture.patch' \) -print -quit)
    [ -n "$build" ] && [ -n "$destdir" ] && [ -n "$dsc" ] && [ -n "$patch" ] || {
        printf 'Mutter guard bundle incomplete; expected build*, install*/destdir*, .dsc and .patch.\n' >&2
        return 1
    }
    command -v sudo >/dev/null 2>&1 || { printf 'Mutter guard publisher requires sudo; install skipped.\n' >&2; return 1; }
    printf 'Publishing validated Mutter runtime (non-interactive sudo)...\n'
    sudo -n /usr/bin/python3 "$ROOT/native/mutter-capture-filter/stage_runtime.py" \
        --build "$build" --destdir "$destdir" --source-dsc "$dsc" --patch "$patch"
    printf 'Arming compositor guard for current desktop user; logout/login activates it.\n'
    exec python3 "$ROOT/security-lab/overlay_probe.py" --setup-exclusion
}

if [ "$#" -gt 0 ]; then
    [ "$1" = --setup-mutter-guard ] && [ "$#" -eq 2 ] || usage
    setup_mutter_guard "$2"
    exit $?
fi

mkdir -p "$BIN" "$APPS"
cp "$ROOT/scripts/start-linux-identified.sh" "$BIN/socketstream-identified-start"
chmod 755 "$BIN/socketstream-identified-start"
cat > "$APPS/io.github.socketstream.SocketStream.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=SocketStream
Comment=Consent-based practice assistant
Exec=$BIN/socketstream-identified-start
TryExec=$BIN/socketstream-identified-start
Terminal=false
Categories=Utility;
X-GNOME-UsesNotifications=true
EOF
printf 'Installed %s\n' "$APPS/io.github.socketstream.SocketStream.desktop"
printf 'Launch through GNOME app menu; stop with: %s socket-stream stop\n' "$HOME/.local/bin/practice-appctl"
printf 'GTK temporary files use %s (override with SOCKET_STREAM_TMPDIR).\n' "${XDG_CACHE_HOME:-$HOME/.cache}/ss-tmp"
