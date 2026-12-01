#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
BIN=${SOCKET_STREAM_INSTALL_BIN:-$HOME/.local/bin}
APPS=${XDG_DATA_HOME:-$HOME/.local/share}/applications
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
