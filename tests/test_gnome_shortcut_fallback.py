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
        # Route selection gates portal registration and status handling.
        self.assertIn("self._shortcut_route = shortcut_route()", source)
        self.assertIn('session.session_type == "wayland" '
                      "and self._shortcut_route == ROUTE_PORTAL", source)
        self.assertIn("apply_portal_status(self._shortcut_route, status)",
                      source)
        self.assertIn("should_offer(self._shortcut_route,", source)
        self.assertIn("self._gnome_shortcut_fallback.set_portal_active(True)",
                      source)
        # The fallback reuses the portal's main-thread dispatch entry.
        self.assertIn("GLib, self._run_portal_shortcut, "
                      "self._global_shortcut_status", source)
        # Opt-in start path and shutdown both present.
        self.assertIn("GLib.idle_add(self._offer_gnome_shortcut_fallback)",
                      source)
        self.assertIn("self._gnome_shortcut_fallback.stop()", source)
        # Re-saving shortcuts reopens the portal outcome before re-offer,
        # applies rebinds, and stops the endpoint when shortcuts are disabled.
        self.assertIn("self._portal_shortcuts_active = False", source)
        self.assertIn("self._gnome_shortcut_fallback.update_actions(",
                      source)
        self.assertIn("self._gnome_shortcut_fallback.set_enabled(False)",
                      source)

    def test_launchers_and_docs_document_the_route_variable(self):
        for script in ("scripts/start-linux.sh",
                       "scripts/start-linux-identified.sh"):
            text = (ROOT / script).read_text()
            self.assertIn("SOCKET_STREAM_SHORTCUT_ROUTE", text)
            self.assertIn("gnome-custom", text)
        doc = (ROOT / "docs/SHORTCUTS.md").read_text()
        self.assertIn("SOCKET_STREAM_SHORTCUT_ROUTE", doc)
        self.assertIn("Portal registration is disabled entirely", doc)


class RouteSelectionTest(unittest.TestCase):
    """Explicit opt-in route: gnome-custom serves instead of the portal."""

    ENV = "SOCKET_STREAM_SHORTCUT_ROUTE"

    def test_route_defaults_to_portal_and_honors_opt_in(self):
        self.assertEqual(module.shortcut_route({}), module.ROUTE_PORTAL)
        self.assertEqual(module.shortcut_route({self.ENV: ""}),
                         module.ROUTE_PORTAL)
        for value in ("gnome-custom", "gnome", "custom", "fallback",
                      "  GNOME-Custom "):
            self.assertEqual(
                module.shortcut_route({self.ENV: value}),
                module.ROUTE_GNOME_CUSTOM, value)
        for value in ("portal", "xdg", "auto"):
            self.assertEqual(module.shortcut_route({self.ENV: value}),
                             module.ROUTE_PORTAL, value)

    def test_unknown_route_value_is_reported_and_keeps_portal(self):
        self.assertEqual(module.shortcut_route({self.ENV: "gnomecustom"}),
                         module.ROUTE_PORTAL)
        self.assertFalse(module.route_recognized({self.ENV: "gnomecustom"}))
        self.assertTrue(module.route_recognized({}))
        self.assertTrue(module.route_recognized({self.ENV: "gnome-custom"}))

    def test_status_mapping_per_route(self):
        # Portal route: failure offers the fallback, success closes it.
        self.assertEqual(module.apply_portal_status(
            module.ROUTE_PORTAL, "Global shortcuts unavailable: nope"),
            "offer")
        self.assertEqual(module.apply_portal_status(
            module.ROUTE_PORTAL, "Global shortcut consent denied"), "offer")
        self.assertEqual(module.apply_portal_status(
            module.ROUTE_PORTAL, "Global shortcuts active"), "close-fallback")
        self.assertEqual(module.apply_portal_status(
            module.ROUTE_PORTAL, "Ready"), "ignore")
        # gnome-custom route ignores portal status entirely — including a
        # misrouted "Global shortcuts active" report.
        for status in ("Global shortcuts active", "Global shortcuts active "
                       "but Chrome swallowed the keys",
                       "Global shortcuts unavailable: nope"):
            self.assertEqual(module.apply_portal_status(
                module.ROUTE_GNOME_CUSTOM, status), "ignore", status)

    def test_offer_matrix_for_route_enabled_and_portal_state(self):
        # Disabled shortcuts never offer the endpoint.
        for route in (module.ROUTE_PORTAL, module.ROUTE_GNOME_CUSTOM):
            for active in (False, True):
                self.assertFalse(module.should_offer(route, active, False))
        # Portal active closes the portal route but not the chosen alternate.
        self.assertFalse(module.should_offer(module.ROUTE_PORTAL, True, True))
        self.assertTrue(module.should_offer(module.ROUTE_PORTAL, False, True))
        self.assertTrue(module.should_offer(module.ROUTE_GNOME_CUSTOM,
                                            True, True))

    def test_active_but_misrouted_portal_still_serves_exactly_once(self):
        """Observed host case: portal claims active, keys never arrive."""
        tmp = Path(tempfile.mkdtemp(dir=_test_tmp()))
        self.addCleanup(shutil.rmtree, tmp, True)
        glib, actions, status = FakeGLib(), [], []
        path = tmp / "shortcut.sock"
        fb = module.GnomeShortcutFallback(
            glib, actions.append, status.append, socket_path=str(path))
        self.addCleanup(fb.stop)
        self.assertTrue(fb.start())
        glib.drain()
        # linux-gtk applies this decision before touching the endpoint.
        if module.apply_portal_status(module.ROUTE_GNOME_CUSTOM,
                                      "Global shortcuts active") == "close-fallback":
            fb.set_portal_active(True)
        self.assertEqual(module.send_command("capture_screen", str(path)), "ok")
        glib.drain()
        self.assertEqual(actions, ["capture_screen"])
        self.assertTrue(path.exists())
        # The portal route would have closed the same endpoint.
        self.assertEqual(module.apply_portal_status(
            module.ROUTE_PORTAL, "Global shortcuts active"), "close-fallback")
        fb.set_portal_active(True)
        self.assertFalse(path.exists())

    def test_disabled_shortcuts_close_and_reopen_the_endpoint(self):
        tmp = Path(tempfile.mkdtemp(dir=_test_tmp()))
        self.addCleanup(shutil.rmtree, tmp, True)
        glib, actions, status = FakeGLib(), [], []
        path = tmp / "shortcut.sock"
        fb = module.GnomeShortcutFallback(
            glib, actions.append, status.append, socket_path=str(path))
        self.addCleanup(fb.stop)
        self.assertTrue(fb.set_enabled(True))
        glib.drain()
        self.assertTrue(path.exists())
        fb.set_enabled(False)
        glib.drain()
        self.assertFalse(path.exists())
        self.assertTrue(any("shortcuts disabled" in text for text in status))
        with self.assertRaises(OSError):
            module.send_command("capture_screen", str(path))
        # Re-enabling (Save with the switch on) restores the route.
        self.assertTrue(fb.set_enabled(True))
        self.assertEqual(module.send_command("capture_screen", str(path)), "ok")
        glib.drain()
        self.assertEqual(actions, ["capture_screen"])

    def test_rebind_and_unbind_follow_the_saved_action_set(self):
        tmp = Path(tempfile.mkdtemp(dir=_test_tmp()))
        self.addCleanup(shutil.rmtree, tmp, True)
        glib, actions, status = FakeGLib(), [], []
        path = tmp / "shortcut.sock"
        fb = module.GnomeShortcutFallback(
            glib, actions.append, status.append,
            actions=("capture_screen", "scroll_answer_up"),
            socket_path=str(path))
        self.addCleanup(fb.stop)
        self.assertTrue(fb.start())
        glib.drain()
        # User rebinds: only the surviving action stays servable.
        fb.update_actions(("scroll_answer_up",))
        self.assertEqual(module.send_command("capture_screen", str(path)),
                         "err unknown-action")
        self.assertEqual(module.send_command("scroll_answer_up", str(path)),
                         "ok")
        glib.drain()
        self.assertEqual(actions, ["scroll_answer_up"])
        # Unbind/disable of the action set refuses everything.
        fb.update_actions(())
        self.assertEqual(module.send_command("scroll_answer_up", str(path)),
                         "err unknown-action")
        glib.drain()
        self.assertEqual(actions, ["scroll_answer_up"])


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
