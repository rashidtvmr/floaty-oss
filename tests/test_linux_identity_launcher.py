from pathlib import Path
import os
import subprocess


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


def test_linux_installer_exposes_optional_guard_setup_without_default_activation():
    desktop = (ROOT / "scripts/install-linux-desktop.sh").read_text()
    assert "--setup-mutter-guard" in desktop
    assert "sudo /usr/bin/python3" in desktop
    assert "overlay_probe.py" in desktop
    assert "logout/login" in desktop
    assert "setup_mutter_guard \"$2\"" in desktop


def test_linux_installer_resolves_matching_bundle_deterministically(tmp_path):
    bundle = tmp_path / "mutter-guard-staging"
    for token in ("2.1", "2.2"):
        (bundle / f"build-{token}").mkdir(parents=True)
        (bundle / f"install-{token}").mkdir()
        (bundle / f"src-{token}").mkdir()
        (bundle / f"src-{token}" / f"mutter_50.1-0ubuntu{token}.dsc").write_text("dsc")
        (bundle / f"capture-{token}.patch").write_text("patch")
    script = ROOT / "scripts/install-linux-desktop.sh"
    result = subprocess.run(
        [str(script), "--check-mutter-guard", str(bundle)],
        text=True, capture_output=True, check=True,
        env={**os.environ, "PATH": os.environ["PATH"], "SOCKET_STREAM_MUTTER_VERSION": "50.1-0ubuntu2.1"},
    )
    assert result.stdout.splitlines() == [
        str(bundle / "build-2.1"), str(bundle / "install-2.1"),
        str(bundle / "src-2.1" / "mutter_50.1-0ubuntu2.1.dsc"),
        str(bundle / "capture-2.1.patch"),
    ]


def test_linux_installer_rejects_ambiguous_matching_bundle(tmp_path):
    bundle = tmp_path / "mixed"
    for token in ("2.1", "2.2"):
        (bundle / f"build-{token}").mkdir(parents=True)
        (bundle / f"install-{token}").mkdir()
        (bundle / f"src-{token}").mkdir()
        (bundle / f"src-{token}" / f"mutter-{token}.dsc").write_text("dsc")
        (bundle / f"capture-{token}.patch").write_text("patch")
    result = subprocess.run(
        [str(ROOT / "scripts/install-linux-desktop.sh"), "--check-mutter-guard", str(bundle)],
        text=True, capture_output=True,
    )
    assert result.returncode != 0
    assert "exactly one matching" in result.stderr


def test_identified_launcher_uses_private_tmp_and_serializes_startup():
    script = (ROOT / "scripts/start-linux-identified.sh").read_text()
    assert "ss-tmp" in script
    assert 'export TMPDIR="$TMPROOT" TEMP="$TMPROOT" TMP="$TMPROOT"' in script
    assert 'exec 9>"$LOCKFILE"' in script
    assert "flock -n 9" in script
    assert "--wait" not in script  # Scope commands run synchronously already.


def test_packaged_launcher_uses_archive_root_not_source_tree_or_home_tool():
    script = (ROOT / "scripts/start-linux-identified.sh").read_text()
    assert "SOCKET_STREAM_HOME" in script
    assert "$ROOT/socket_stream" in script
    assert "practice-appctl" not in script
