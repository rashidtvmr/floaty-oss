from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_identified_launcher_uses_desktop_app_scope_without_keybinding_mutation():
    script = (ROOT / "scripts/start-linux-identified.sh").read_text()
    desktop = (ROOT / "scripts/install-linux-desktop.sh").read_text()
    assert "app-gnome-io.github.socketstream.SocketStream-" in script
    assert "systemd-run --user --scope" in script
    assert '"$APPCTL" socket-stream start' in script
    assert "io.github.socketstream.SocketStream.desktop" in desktop
    assert "Exec=$BIN/socketstream-identified-start" in desktop
    assert "gsettings" not in script + desktop
    assert "dconf" not in script + desktop


def test_identified_launcher_uses_private_tmp_and_serializes_startup():
    script = (ROOT / "scripts/start-linux-identified.sh").read_text()
    assert "ss-tmp" in script
    assert 'export TMPDIR="$TMPROOT" TEMP="$TMPROOT" TMP="$TMPROOT"' in script
    assert 'exec 9>"$LOCKFILE"' in script
    assert "flock -n 9" in script
    assert "--wait" not in script  # Scope commands run synchronously already.
