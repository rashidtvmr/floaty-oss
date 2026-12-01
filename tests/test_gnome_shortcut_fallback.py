"""Tests for the opt-in GNOME Settings custom-shortcut fallback endpoint.

Covers: one authenticated same-user command per desktop-defined shortcut,
main-thread dispatch through the portal's activation callback, allowlist
(no pin / capture-authorization / session-control actions), mutual exclusion
with the GlobalShortcuts portal, closed-endpoint safety, private socket
permissions, and the enable/undo guide that never writes GNOME settings.
"""
import importlib.util
import os
import shutil
import socket
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "gnome_shortcut_fallback",
    ROOT / "apps/socket_stream_desktop/ui/gnome_shortcut_fallback.py",
)
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


def _test_tmp():
    preferred = Path("/tmp/opencode")
    if preferred.is_dir() and os.access(preferred, os.W_OK):
        return str(preferred)
    return None


class FakeGLib:
    SOURCE_REMOVE = False

    def __init__(self):
        self.idles = []

    def idle_add(self, callback, *args):
        self.idles.append((callback, args))
        return 1

    def drain(self):
        while self.idles:
            callback, args = self.idles.pop(0)
            callback(*args)


class GnomeShortcutFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=_test_tmp()))
        self.path = self.tmp / "shortcut.sock"
        self.glib = FakeGLib()
        self.actions = []
        self.status = []
        self.fallback = self._make()

    def _make(self, **kwargs):
        kwargs.setdefault("socket_path", str(self.path))
        return module.GnomeShortcutFallback(
            self.glib, self.actions.append, self.status.append, **kwargs)

    def tearDown(self):
        self.fallback.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start(self):
        self.assertTrue(self.fallback.start())
        self.glib.drain()

    def _send(self, action, path=None):
        return module.send_command(action, path or str(self.path))

    # -- routing --------------------------------------------------------

    def test_one_desktop_command_dispatches_once_on_main_thread(self):
        self._start()
        self.assertEqual(self._send("capture_screen"), "ok")
        # Dispatch is queued, not run on the socket thread.
        self.assertEqual(self.actions, [])
        self.assertEqual(len(self.glib.idles), 1)
        self.glib.drain()
        self.assertEqual(self.actions, ["capture_screen"])
        # One press, one command: draining again changes nothing.
        self.glib.drain()
        self.assertEqual(self.actions, ["capture_screen"])

    def test_second_line_in_same_connection_is_ignored(self):
        self._start()
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(2.0)
        try:
            conn.connect(str(self.path))
            conn.sendall(b"capture_screen\nscroll_answer_up\n")
            self.assertEqual(conn.recv(64), b"ok\n")
        finally:
            conn.close()
        self.glib.drain()
        self.assertEqual(self.actions, ["capture_screen"])

    def test_allowlist_rejects_pin_and_session_control_actions(self):
        self._start()
        for action in ("pin_question", "start", "stop", "quit",
                       "toggle_stealth", "listen_audio", "open_settings"):
            self.assertEqual(self._send(action), "err unknown-action")
        self.glib.drain()
        self.assertEqual(self.actions, [])

    def test_fallback_actions_match_portal_allowlist_only(self):
        self.assertEqual(
            set(module.FALLBACK_ACTIONS),
            {"capture_screen", "scroll_answer_top", "scroll_answer_bottom",
             "scroll_answer_up", "scroll_answer_down"})
        for forbidden in ("pin_question", "start", "stop", "quit",
                          "toggle_stealth", "listen_audio"):
            self.assertNotIn(forbidden, module.FALLBACK_ACTIONS)

    def test_every_allowed_action_dispatches_exactly_once(self):
        self._start()
        for action in module.FALLBACK_ACTIONS:
            self.assertEqual(self._send(action), "ok")
        self.glib.drain()
        self.assertEqual(self.actions, list(module.FALLBACK_ACTIONS))

    # -- authentication -------------------------------------------------

    @unittest.skipUnless(sys.platform.startswith("linux"),
                         "SO_PEERCRED is Linux-only")
    def test_local_peer_uid_matches_process_uid(self):
        left, right = socket.socketpair()
        try:
            self.assertEqual(module.peer_uid(left), os.getuid())
            self.assertEqual(module.peer_uid(right), os.getuid())
        finally:
            left.close()
            right.close()

    def test_wrong_user_command_is_denied(self):
        self.fallback = self._make(
            peer_uid_func=lambda _conn: os.getuid() + 1)
        self._start()
        self.assertEqual(self._send("capture_screen"), "err denied")
        self.glib.drain()
        self.assertEqual(self.actions, [])

    def test_unavailable_peer_credentials_are_denied(self):
        self.fallback = self._make(peer_uid_func=lambda _conn: None)
        self._start()
        self.assertEqual(self._send("capture_screen"), "err denied")
        self.glib.drain()
        self.assertEqual(self.actions, [])

    # -- mutual exclusion with the portal -------------------------------

    def test_portal_active_closes_endpoint_and_drops_queued_command(self):
        self._start()
        self.assertEqual(self._send("capture_screen"), "ok")
        self.fallback.set_portal_active(True)
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(OSError):
            self._send("capture_screen")
        self.glib.drain()
        self.assertEqual(self.actions, [])
        self.assertTrue(any("GlobalShortcuts portal is active" in text
                            for text in self.status))

    def test_portal_active_blocks_restart(self):
        self._start()
        self.fallback.set_portal_active(True)
        self.assertFalse(self.fallback.start())
        self.assertFalse(os.path.exists(self.path))
        self.glib.drain()
        self.assertEqual(self.actions, [])

    def test_second_instance_does_not_steal_a_live_endpoint(self):
        self._start()
        other = self._make()
        try:
            self.assertFalse(other.start())
            self.glib.drain()
            self.assertTrue(any("already served" in text
                                for text in self.status))
            # The first endpoint still answers.
            self.assertEqual(self._send("scroll_answer_up"), "ok")
            self.glib.drain()
            self.assertEqual(self.actions, ["scroll_answer_up"])
        finally:
            other.stop()

    # -- closed endpoint ------------------------------------------------

    def test_stop_unlinks_socket_and_refuses_commands(self):
        self._start()
        self.assertTrue(os.path.exists(self.path))
        self.fallback.stop()
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(OSError):
            self._send("capture_screen")
        self.glib.drain()
        self.assertEqual(self.actions, [])

    def test_stale_socket_file_is_cleared_on_start(self):
        self.path.write_bytes(b"")
        self.assertTrue(self.fallback.start())
        self.glib.drain()
        self.assertEqual(self._send("capture_screen"), "ok")
        self.glib.drain()
        self.assertEqual(self.actions, ["capture_screen"])

    # -- permissions and guide ------------------------------------------

    def test_socket_is_private_to_the_user(self):
        self._start()
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode & 0o077, 0)

    def test_guide_documents_enable_and_undo_without_writing_settings(self):
        guide = self.fallback.guide()
        self.assertIn("GNOME Settings", guide)
        self.assertIn("Custom Shortcuts", guide)
        self.assertIn("Enable:", guide)
        self.assertIn("Undo:", guide)
        self.assertIn("never writes these bindings", guide)
        for action in module.FALLBACK_ACTIONS:
            self.assertIn(action, guide)
        self.assertIn("gnome_shortcut_fallback.py --socket", guide)
        self.assertNotIn("gsettings set", guide)
        self.assertNotIn("dconf write", guide)

    def test_start_emits_guide_as_status(self):
        self._start()
        self.assertTrue(any("Undo:" in text for text in self.status))

    def test_endpoint_is_invocable_as_a_command_line(self):
        self._start()
        exit_code = module.main(["--socket", str(self.path), "scroll_answer_up"])
        self.assertEqual(exit_code, 0)
        self.glib.drain()
        self.assertEqual(self.actions, ["scroll_answer_up"])

    def test_cli_fails_cleanly_when_endpoint_is_closed(self):
        with self.assertRaises(OSError):
            self._send("capture_screen")
        exit_code = module.main(["--socket", str(self.path), "capture_screen"])
        self.assertEqual(exit_code, 1)

    # -- structural guarantees ------------------------------------------

    def test_module_never_grabs_keys_reads_input_or_writes_settings(self):
        source = (ROOT / "apps/socket_stream_desktop/ui/"
                         "gnome_shortcut_fallback.py").read_text()
        for forbidden in ("subprocess", "gsettings", "dconf",
                          "XGrabKey", "grab_key", "keylogger",
                          "XQueryKeymap", ".present(", "grab_focus",
                          "show_all", "present_with_time"):
            self.assertNotIn(forbidden, source)

    def test_dispatch_never_presents_a_window(self):
        # Focus stays where it is: only GLib.idle_add reaches the app.
        self._start()
        self._send("capture_screen")
        callback, args = self.glib.idles[-1]
        self.assertIs(callback.__func__,
                      module.GnomeShortcutFallback._dispatch)
        self.assertEqual(args, ("capture_screen",))
        self.assertFalse(any("present" in name for name in vars(module)))

    def test_linux_gtk_wires_fallback_to_portal_dispatch(self):
        source = (ROOT / "apps/socket_stream_desktop/ui/linux-gtk.py").read_text()
        # Failure status offers the fallback; portal success closes it.
        self.assertIn("self._offer_gnome_shortcut_fallback()", source)
        self.assertIn('elif status.startswith("Global shortcut")', source)
        self.assertIn("self._gnome_shortcut_fallback.set_portal_active(True)",
                      source)
        # The fallback reuses the portal's main-thread dispatch entry.
        self.assertIn("GLib, self._run_portal_shortcut, "
                      "self._global_shortcut_status", source)
        # Opt-in start path and shutdown both present.
        self.assertIn("GLib.idle_add(self._offer_gnome_shortcut_fallback)",
                      source)
        self.assertIn("self._gnome_shortcut_fallback.stop()", source)
        # Re-saving shortcuts reopens the portal outcome before re-offer.
        self.assertIn("self._portal_shortcuts_active = False", source)


class RealGLibDispatchTest(unittest.TestCase):
    """Socket thread → real GLib idle → main-context dispatch."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=_test_tmp()))
        self.path = self.tmp / "shortcut.sock"

    def tearDown(self):
        if getattr(self, "fallback", None) is not None:
            self.fallback.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(importlib.util.find_spec("gi"),
                         "PyGObject required")
    def test_real_glib_marshals_to_main_context(self):
        import gi
        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        received = []
        status = []
        self.fallback = module.GnomeShortcutFallback(
            GLib, received.append, status.append, socket_path=str(self.path))
        self.assertTrue(self.fallback.start())
        self.assertEqual(module.send_command("scroll_answer_down",
                                             str(self.path)), "ok")
        context = GLib.MainContext.default()
        deadline = time.monotonic() + 5.0
        while not received and time.monotonic() < deadline:
            context.iteration(False)
        self.assertEqual(received, ["scroll_answer_down"])
        # A closed endpoint fails after stop, on the real socket.
        self.fallback.stop()
        with self.assertRaises(OSError):
            module.send_command("scroll_answer_down", str(self.path))


if __name__ == "__main__":
    unittest.main()
