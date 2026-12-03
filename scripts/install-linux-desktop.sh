#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
BIN=${SOCKET_STREAM_INSTALL_BIN:-$HOME/.local/bin}
APPS=${XDG_DATA_HOME:-$HOME/.local/share}/applications

usage() {
    printf 'Usage: %s [--setup-mutter-guard BUNDLE|--check-mutter-guard BUNDLE]\n' "$0" >&2
    printf 'BUNDLE must contain one matching build-N, install-N, src-N/*.dsc, and capture-N.patch.\n' >&2
    exit 2
}

resolve_mutter_bundle() {
    bundle=$1
    [ -d "$bundle" ] || { printf 'Mutter guard bundle not found: %s\n' "$bundle" >&2; return 1; }
    # Version token is the only join key. Select installed source version when
    # available; never select first recursive match.
    installed_version=${SOCKET_STREAM_MUTTER_VERSION:-}
    if [ -z "$installed_version" ] && command -v dpkg-query >/dev/null 2>&1; then
        installed_version=$(dpkg-query -W -f='${source:Version}' libmutter-18-0 2>/dev/null || true)
    fi
    matches=0
    for build_path in "$bundle"/build-*; do
        [ -d "$build_path" ] || continue
        token=${build_path##*/build-}
        dest_path=$bundle/install-$token
        src_path=$bundle/src-$token
        patch_path=$bundle/capture-$token.patch
        [ -d "$dest_path" ] && [ -d "$src_path" ] && [ -f "$patch_path" ] || continue
        set -- "$src_path"/*.dsc
        [ -f "$1" ] || continue
        [ "$#" -eq 1 ] || { printf 'Ambiguous Mutter source descriptors for bundle token %s.\n' "$token" >&2; return 1; }
        if [ -n "$installed_version" ] && ! printf '%s' "$(basename "$1")" | grep -Fq -- "$installed_version"; then
            continue
        fi
        matches=$((matches + 1)); build=$build_path; destdir=$dest_path; dsc=$1; patch=$patch_path
    done
    [ "$matches" -eq 1 ] || {
        printf 'Expected exactly one matching build-N/install-N/src-N/capture-N set; found %s.\n' "$matches" >&2
        return 1
    }
    printf '%s\n%s\n%s\n%s\n' "$build" "$destdir" "$dsc" "$patch"
}

setup_mutter_guard() {
    bundle=$1
    [ "$(uname -s)" = Linux ] || { printf 'Mutter guard unsupported on this OS (Linux GNOME only).\n' >&2; return 1; }
    case ":${XDG_CURRENT_DESKTOP:-}:" in *:GNOME:*|*:gnome:*) ;; *) printf 'Mutter guard requires GNOME desktop; no activation performed.\n' >&2; return 1 ;; esac
    [ "$(id -u)" -ne 0 ] || { printf 'Mutter guard setup must run as desktop user, not root.\n' >&2; return 1; }
    selected=$(resolve_mutter_bundle "$bundle") || return
    build=$(printf '%s\n' "$selected" | sed -n '1p'); destdir=$(printf '%s\n' "$selected" | sed -n '2p')
    dsc=$(printf '%s\n' "$selected" | sed -n '3p'); patch=$(printf '%s\n' "$selected" | sed -n '4p')
    command -v sudo >/dev/null 2>&1 || { printf 'Mutter guard publisher requires sudo; install skipped. Install sudo and retry.\n' >&2; return 1; }
    command -v patchelf >/dev/null 2>&1 || { printf 'Mutter guard publisher requires patchelf. Install it (for Debian/Ubuntu: sudo apt install patchelf) and retry.\n' >&2; return 1; }
    printf 'Publishing validated Mutter runtime...\n'
    sudo /usr/bin/python3 "$ROOT/native/mutter-capture-filter/stage_runtime.py" \
        --build "$build" --destdir "$destdir" --source-dsc "$dsc" --patch "$patch"
    printf 'Arming compositor guard for current desktop user; logout/login activates it.\n'
    exec python3 "$ROOT/security-lab/overlay_probe.py" --setup-exclusion
}

if [ "$#" -gt 0 ]; then
    if [ "$1" = --check-mutter-guard ] && [ "$#" -eq 2 ]; then
        [ "$(uname -s)" = Linux ] || { printf 'Mutter guard unsupported on this OS (Linux only).\n' >&2; exit 1; }
        resolve_mutter_bundle "$2"
        exit $?
    fi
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
Exec=env SOCKET_STREAM_HOME=$ROOT $BIN/socketstream-identified-start
TryExec=$BIN/socketstream-identified-start
Terminal=false
Categories=Utility;
X-GNOME-UsesNotifications=true
EOF
printf 'Installed %s\n' "$APPS/io.github.socketstream.SocketStream.desktop"
printf 'Launch through GNOME app menu; stop with: %s socket-stream stop\n' "$HOME/.local/bin/practice-appctl"
printf 'GTK temporary files use %s (override with SOCKET_STREAM_TMPDIR).\n' "${XDG_CACHE_HOME:-$HOME/.cache}/ss-tmp"
