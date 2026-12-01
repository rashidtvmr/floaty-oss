"""Integration: real linux-gtk app, gnome-custom route, headless broadway.

Verifies route selection disables portal registration, the desktop-command
endpoint serves exactly one dispatch per command, a misrouted portal
"Global shortcuts active" report cannot close the chosen route, and the
shortcuts enable switch closes/opens the endpoint. Host GNOME settings are
never written (no gsettings calls anywhere in the app path).
"""
import importlib.util
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "apps/socket_stream_desktop/ui"

os.environ["SOCKET_STREAM_SHORTCUT_ROUTE"] = "gnome-custom"
os.environ.setdefault("SOCKET_STREAM_CLI", "/bin/true")
_tmp = os.path.join(tempfile.mkdtemp(prefix="ss-route-"), "config.json")
os.environ["SOCKET_STREAM_CONFIG"] = _tmp
sys.path.insert(0, str(UI))

spec = importlib.util.spec_from_file_location("linux_gtk_app", UI / "linux-gtk.py")
app = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app
spec.loader.exec_module(app)

from gi.repository import GLib  # noqa: E402

import gnome_shortcut_fallback as gsf  # noqa: E402


def pump(seconds=1.0):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.01)


def logtext(window):
    buf = window.output.get_buffer()
    start, end = buf.get_bounds()
    return buf.get_text(start, end, True)


def main():
    results = {}

    window = app.create_window()
    pump(2.0)

    results["route_is_gnome_custom"] = window._shortcut_route == "gnome-custom"
    results["portal_never_constructed"] = window._global_shortcuts is None

    text = logtext(window)
    results["status_logged"] = (
        "GlobalShortcuts portal registration disabled" in text)
    results["guide_logged"] = "Undo:" in text and "Custom Shortcuts" in text

    sock = Path(gsf.default_socket_path())
    results["endpoint_up"] = sock.exists()
    results["endpoint_mode_0600"] = (
        sock.exists() and oct(sock.stat().st_mode & 0o777) == "0o600")

    # Misrouted portal report must NOT close the chosen route.
    window._global_shortcut_status("Global shortcuts active")
    pump(0.5)
    results["misrouted_active_keeps_endpoint"] = sock.exists()

    # Manual desktop command sends exactly once (scroll is side-effect light).
    calls = []
    original = window.floating.scroll_answer
    window.floating.scroll_answer = lambda d: (calls.append(d), original(d))[1]
    reply = gsf.send_command("scroll_answer_up")
    pump(1.0)
    results["command_replied_ok"] = reply == "ok"
    results["dispatched_exactly_once"] = len(calls) == 1

    # Unknown action refused by the running app endpoint.
    results["unknown_action_refused"] = (
        gsf.send_command("pin_question") == "err unknown-action")

    # Shortcuts disabled (UI switch + Save) closes the endpoint.
    window.shortcut_enabled.set_active(False)
    window.save_shortcuts()
    pump(1.0)
    results["disabled_closes_endpoint"] = not sock.exists()
    results["disabled_status_logged"] = "shortcuts disabled" in logtext(window)

    # Re-enable restores it, and one command dispatches once again.
    window.shortcut_enabled.set_active(True)
    window.save_shortcuts()
    pump(1.0)
    results["reenabled_reopens_endpoint"] = sock.exists()
    calls.clear()
    results["reenabled_command_ok"] = (
        gsf.send_command("scroll_answer_down") == "ok")
    pump(1.0)
    results["reenabled_dispatch_once"] = len(calls) == 1

    window.on_exit()
    pump(0.5)
    results["endpoint_removed_on_exit"] = not sock.exists()

    ok = all(results.values())
    for key, value in results.items():
        print(f"{key}={'PASS' if value else 'FAIL'}")
    print("INTEGRATION:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
