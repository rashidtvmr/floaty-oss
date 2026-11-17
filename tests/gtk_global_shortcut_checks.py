#!/usr/bin/env python3
"""Opt-in real GTK/X11 checks for direct Start and out-of-focus global shortcuts.

Run on Linux under Xvfb or a real X11 session:

    xvfb-run -a -s '-screen 0 1920x1080x24' python3 tests/gtk_global_shortcut_checks.py

Everything is synthetic: the controller's CLI launch, confirmation dialog and
source preflight are stubbed, so no capture, AI request, credential or real
desktop setting is touched.

**Scope honesty.** These checks only establish X11 behavior on the machine that
runs them:

* ``DirectStartControllerChecks`` drives the real GTK controller and proves an
  explicit Start/Capture runs without a second confirmation dialog and without
  bypassing the empty-source gate. It does **not** prove OS permission is
  granted; permission prompts are separate and remain mandatory.
* ``GlobalShortcutInjectionChecks`` injects a fake backend, so it proves the
  controller wiring (no real grab, one dispatch per press, registration never
  blocks the main loop, a stale grant after disable never dispatches, and the
  status label is only written from the main loop) but **not** that a grab fires
  while another application is focused.
* ``X11PassiveGrabChecks`` makes **real** ``XGrabKey`` grabs through the isolated
  helper. When ``xdotool`` is installed it also gives a separate external window
  input focus with ``XSetInputFocus`` (``xdotool windowfocus --sync``), verifies
  it with ``XGetInputFocus``, and presses the key through XTEST (libXtst). No
  window manager is needed: ``windowactivate``/``_NET_ACTIVE_WINDOW`` are not
  used, so this runs under a bare Xvfb. A fake backend cannot establish this;
  only a real X11 session can. It is skipped elsewhere.

  The firing check presses the **actual default Start combination**
  (``Ctrl+Alt+S``), not an F-key. On Linux the X server reserves
  ``Ctrl+Alt+F1``..``Ctrl+Alt+F12`` for virtual-terminal switching
  (``XF86Switch_VT_n``) and consumes them before a passive ``XGrabKey`` grab can
  fire, so those combinations are neither shipped defaults nor valid stand-ins
  for an out-of-focus grab. F-keys are only used for the conflict/rebind check,
  which does not depend on the key actually firing.

The Wayland ``org.freedesktop.portal.GlobalShortcuts`` path is **not** exercised
here: it needs a live compositor with the portal. It remains unverified.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "apps/socket_stream_desktop/ui"
sys.path.insert(0, str(UI))

from overlay_guard import detect_session, ensure_panel_backend  # noqa: E402

ensure_panel_backend(detect_session())

try:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk  # noqa: F401
    GTK_AVAILABLE = True
except (ImportError, ValueError):  # pragma: no cover - depends on the machine
    GTK_AVAILABLE = False

import global_shortcuts as gs  # noqa: E402
from shortcuts import Accelerator, ShortcutMap, detect_platform  # noqa: E402

if GTK_AVAILABLE:
    spec = importlib.util.spec_from_file_location("gtk_global_shortcut", UI / "linux-gtk.py")
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
else:  # pragma: no cover - depends on the machine
    controller = None


def pump(milliseconds=200):
    loop = GLib.MainLoop()
    GLib.timeout_add(milliseconds, lambda: (loop.quit(), False)[1])
    loop.run()


def wait_for(predicate, timeout=5000):
    loop = GLib.MainLoop()
    reached = []

    def check():
        if predicate():
            reached.append(True)
            loop.quit()
            return False
        return True

    timer = GLib.timeout_add(10, check)
    deadline = GLib.timeout_add(timeout, lambda: (loop.quit(), False)[1])
    loop.run()
    if reached:
        GLib.source_remove(deadline)
    else:
        GLib.source_remove(timer)
    return bool(reached)


def start_and_wait(backend, bindings, on_action=None, timeout=8.0):
    """Start a real backend and block until its readiness summary arrives.

    ``start`` is asynchronous (it never blocks the caller), so the checks wait
    for the summary here instead of expecting a return value.
    """
    ready = []
    backend.start(bindings, on_action, ready.append)
    deadline = time.monotonic() + timeout
    while not ready and time.monotonic() < deadline:
        time.sleep(0.05)
    return ready[0] if ready else []


class FakeBackend:
    """A backend that records calls and never makes a real grab.

    ``defer=True`` holds readiness until ``complete()``, which models a slow
    helper (or the Wayland portal's approval dialog) so the checks can prove the
    UI stays responsive while registration is in flight.
    """

    name = "fake-injected"

    def __init__(self, defer=False):
        self.started = []
        self.stopped = 0
        self.on_action = None
        self._defer = defer
        self._pending = []

    def start(self, bindings, on_action, on_ready):
        self.started.append(list(bindings))
        self.on_action = on_action
        results = [gs.RegistrationResult(action, acc.display(), True, "registered")
                   for action, acc in bindings]
        if self._defer:
            self._pending.append((on_ready, results))
        else:
            on_ready(results)

    def complete(self, index=-1):
        on_ready, results = self._pending.pop(index)
        on_ready(results)

    def stop(self):
        self.stopped += 1


@unittest.skipUnless(GTK_AVAILABLE, "GTK3 is unavailable")
class DirectStartControllerChecks(unittest.TestCase):
    """An explicit Start/Capture acts directly within the visible scope only."""

    def setUp(self):
        self.window = controller.create_window()
        self.launched = []
        self.confirmations = []
        self.window.run_cli = self._record_launch
        self.window.confirmation = self._record_confirmation
        import source_preflight

        self._preflight = source_preflight.check_sources
        source_preflight.check_sources = lambda *a, **k: ([], ["synthetic readiness"])
        self.addCleanup(self._restore, source_preflight)

    def _restore(self, source_preflight):
        source_preflight.check_sources = self._preflight
        self.window.stop()
        self.window.destroy()

    def _record_launch(self, arguments):
        self.launched.append(list(arguments))
        return True

    def _record_confirmation(self, *_args, **_kwargs):
        self.confirmations.append(_args)
        return False

    def _select(self, audio, screen, conversation=None):
        self.window.audio_check.set_active(audio)
        self.window.screen_check.set_active(screen)
        if conversation is not None:
            self.window.conversation_check.set_active(conversation)

    def test_start_runs_without_a_confirmation_dialog(self):
        self._select(audio=True, screen=True)
        self.window.start(None)
        self.assertTrue(wait_for(lambda: bool(self.launched)), "Start never launched a pipeline")
        self.assertEqual(self.confirmations, [], "Start must not open a confirmation dialog")
        args = self.launched[0]
        self.assertEqual(args[0], "audio-live")
        self.assertIn("--read-screen", args)
        self.assertIn("--authorized", args)

    def test_start_gate_still_requires_a_source(self):
        self._select(audio=False, screen=False)
        self.window.start(None)
        pump(150)
        self.assertEqual(self.launched, [], "Start must refuse an empty selection")
        self.assertEqual(self.confirmations, [])

    def test_conversation_flag_follows_the_checkbox(self):
        self._select(audio=True, screen=False, conversation=True)
        self.window.start(None)
        self.assertTrue(wait_for(lambda: bool(self.launched)))
        self.assertIn("--conversation", self.launched[0])

    def test_conversation_flag_off_keeps_legacy_pipeline(self):
        self._select(audio=True, screen=False, conversation=False)
        self.window.start(None)
        self.assertTrue(wait_for(lambda: bool(self.launched)))
        self.assertNotIn("--conversation", self.launched[0])

    def test_manual_capture_respects_the_ocr_checkbox(self):
        self.window.force_ocr.set_active(False)
        self.window.manual_capture()
        self.assertEqual(len(self.launched), 1)
        self.assertNotIn("--allow-ocr", self.launched[0])
        # Off forces text-only even if a saved config enables region OCR.
        self.assertIn("--no-vision", self.launched[0])
        self.assertIn("--no-ocr-images", self.launched[0])
        self.launched.clear()
        self.window.force_ocr.set_active(True)
        self.window.manual_capture()
        self.assertIn("--allow-ocr", self.launched[0])
        self.assertNotIn("--no-ocr-images", self.launched[0])


@unittest.skipUnless(GTK_AVAILABLE, "GTK3 is unavailable")
class GlobalShortcutInjectionChecks(unittest.TestCase):
    """Controller wiring with an injected backend; no real grab is made."""

    def setUp(self):
        self.window = controller.create_window()

    def tearDown(self):
        if self.window._global_shortcuts is not None:
            self.window._global_shortcuts.stop()
        self.window.destroy()

    def test_injected_backend_is_used_and_no_helper_is_spawned(self):
        backend = FakeBackend()
        self.window.enable_global_shortcuts(backend=backend)
        self.assertIs(self.window._global_shortcuts._backend, backend)
        self.assertEqual(self.window._global_shortcuts.backend_name, "fake-injected")
        self.assertTrue(backend.started, "the injected backend was never asked to register")
        # The status callback is marshalled onto the main loop before it lands.
        self.assertTrue(wait_for(lambda: "registered" in self.window.global_status.get_text()))

    def test_one_global_press_dispatches_once(self):
        backend = FakeBackend()
        self.window.enable_global_shortcuts(backend=backend)
        seen = []
        self.window.shortcuts.register("start", lambda: seen.append("start"))
        # Two callbacks in the same main-loop turn must collapse to one dispatch.
        self.window._global_action("start")
        self.window._global_action("start")
        pump(200)
        self.assertEqual(seen, ["start"])

    def test_exit_stops_the_backend(self):
        backend = FakeBackend()
        self.window.enable_global_shortcuts(backend=backend)
        self.window.on_exit()
        self.assertGreaterEqual(backend.stopped, 1)

    def test_a_delayed_helper_does_not_freeze_the_ui_or_stop(self):
        backend = FakeBackend(defer=True)
        self.window.enable_global_shortcuts(backend=backend)
        # Registration is pending; the main loop must keep heartbeating.
        beats = []
        GLib.timeout_add(20, lambda: (beats.append(1), True)[1])
        pump(300)
        self.assertGreaterEqual(len(beats), 5, "the main loop froze during registration")
        self.assertIn("Registering", self.window.global_status.get_text())
        # Stop must respond while the helper is still not ready.
        self.window._global_shortcuts.stop()
        pump(100)
        self.assertGreaterEqual(backend.stopped, 1)

    def test_stale_grant_after_disable_does_not_dispatch(self):
        backend = FakeBackend(defer=True)
        self.window.enable_global_shortcuts(backend=backend)
        seen = []
        self.window.shortcuts.register("start", lambda: seen.append("start"))
        # Disable before the grant lands.
        self.window.shortcut_enabled.set_active(False)
        self.window._install_shortcuts(self.window.shortcuts, False)
        backend.complete()
        pump(200)
        self.assertEqual(seen, [], "a stale grant must not trigger Start after disable")
        self.assertIn("disabled", self.window.global_status.get_text())

    def test_status_update_from_a_worker_thread_lands_on_the_main_loop(self):
        backend = FakeBackend(defer=True)
        self.window.enable_global_shortcuts(backend=backend)
        worker = threading.Thread(target=backend.complete)
        worker.start()
        worker.join()
        # The worker thread cannot touch the label; GLib.idle_add delivers it.
        self.assertTrue(wait_for(lambda: "registered" in self.window.global_status.get_text()))


def _x11_grab_available():
    if detect_platform() != "x11":
        return False
    backend = gs.X11GrabBackend(timeout=3.0)
    try:
        if not backend.helper_path().is_file():
            return False
        # Probe with the real default Start combination. A real grab needs
        # libX11 and an X display; asking the helper to grab it verifies both.
        accelerator = ShortcutMap.defaults().accelerator_for("start")
        results = start_and_wait(backend, [("start", accelerator)])
    except Exception:  # noqa: BLE001 - any failure means we cannot run here
        return False
    finally:
        backend.stop()
    return bool(results)


@unittest.skipUnless(GTK_AVAILABLE, "GTK3 is unavailable")
@unittest.skipUnless(_x11_grab_available(), "no real X11 display / libX11 for passive grabs")
class X11PassiveGrabChecks(unittest.TestCase):
    """Real XGrabKey grabs: conflict reporting, release, and out-of-focus firing.

    These are the only checks that can establish that a grab fires while another
    application is focused. They are skipped without a real X11 session.
    """

    # Used only by the conflict/rebind check, which needs any free combination
    # and does not press the key. F-keys must not be used for the firing check:
    # the X server reserves Ctrl+Alt+F1..F12 for VT switching and consumes them
    # before a passive grab can fire.
    CANDIDATES = ("ctrl+alt+f9", "ctrl+alt+f10", "ctrl+alt+f11", "ctrl+alt+f12")

    def _free_combo(self):
        for candidate in self.CANDIDATES:
            backend = gs.X11GrabBackend(timeout=3.0)
            results = start_and_wait(backend, [("start", Accelerator.parse(candidate))])
            if results and results[0].ok:
                return candidate, backend
            backend.stop()
        self.skipTest("every candidate combination is already grabbed")

    def test_conflict_is_reported_and_release_allows_rebind(self):
        combo, first = self._free_combo()
        self.addCleanup(first.stop)
        # A second client grabbing the same combination must conflict, not steal.
        second = gs.X11GrabBackend(timeout=3.0)
        self.addCleanup(second.stop)
        conflicted = start_and_wait(second, [("start", Accelerator.parse(combo))])
        self.assertFalse(conflicted[0].ok, "a duplicate grab must not silently succeed")
        self.assertTrue(conflicted[0].reason, "a conflict must carry a reason")
        # Releasing the first grab must let a fresh client register again.
        first.stop()
        third = gs.X11GrabBackend(timeout=3.0)
        self.addCleanup(third.stop)
        rebound = start_and_wait(third, [("start", Accelerator.parse(combo))])
        self.assertTrue(rebound[0].ok, "releasing the grab must free the combination")

    @unittest.skipUnless(shutil.which("xdotool"), "xdotool is required for window focus")
    def test_grab_fires_while_an_external_window_is_focused(self):
        # Press the shipped Start binding, not an F-key stand-in. On Linux the X
        # server reserves Ctrl+Alt+F1..F12 for virtual-terminal switching and
        # consumes them before a passive XGrabKey can fire, so they can neither
        # prove out-of-focus firing nor represent a binding users would ship.
        accelerator = ShortcutMap.defaults().accelerator_for("start")
        fired = []
        backend = gs.X11GrabBackend(timeout=3.0)
        self.addCleanup(backend.stop)
        results = start_and_wait(backend, [("start", accelerator)], fired.append)
        self.assertTrue(results and results[0].ok,
                        f"default Start {accelerator.display()} must grab freely on Xvfb: {results!r}")

        title = "SocketStream external focus fixture 20261117"
        fixture = subprocess.Popen(
            [sys.executable, "-c", (
                "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk, GLib\n"
                f"w = Gtk.Window(title={title!r})\n"
                "w.set_default_size(400, 200); w.show_all()\n"
                "GLib.timeout_add_seconds(20, lambda: Gtk.main_quit() or False); Gtk.main()\n")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(fixture.terminate)

        # Give the fixture input focus directly with XSetInputFocus. This is the
        # WM-independent path: ``windowactivate`` needs _NET_ACTIVE_WINDOW, which
        # Xvfb without a window manager does not provide, but XSetInputFocus is
        # core X11 and needs no WM.
        window_id = self._wait_for_viewable_window(title)
        self.assertIsNotNone(window_id, "the external focus fixture window never appeared")
        self.assertTrue(self._focus_window(window_id),
                        "could not give the external fixture window input focus")
        # Independently confirm the fixture — not our app — owns the input focus,
        # reading it back with XGetInputFocus (falling back to xdotool).
        self.assertEqual(self._input_focus(), window_id,
                         "the external fixture must own the X input focus")

        # XTest synthesizes the press through the normal input pipeline, so the
        # passive grab fires no matter which window is focused. xdotool's own
        # ``key`` command is not used for this: on this build it delivers a
        # synthetic event to the focused window, and synthetic events do not
        # trigger passive grabs.
        self._xtest_key(accelerator)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not fired:
            time.sleep(0.1)
        self.assertEqual(fired, ["start"],
                         "the grab must fire while another application is focused")

    @staticmethod
    def _xtest_key(accelerator):
        """Press the accelerator through XTEST (libXtst).

        XTEST fake input is processed as if it came from the keyboard, so a
        passive ``XGrabKey`` grab activates. The keysym and modifiers are mapped
        with the same names the grab helper uses (e.g. ``s`` and ``Control_L``),
        so the synthesized event.state matches the registered modifier mask.
        """
        import ctypes
        import ctypes.util

        xlib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xtst = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
        xlib.XOpenDisplay.restype = ctypes.c_void_p
        xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        xlib.XStringToKeysym.restype = ctypes.c_ulong
        xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
        xlib.XKeysymToKeycode.restype = ctypes.c_ubyte
        xlib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        xlib.XSync.restype = ctypes.c_int
        xlib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        xtst.XTestFakeKeyEvent.restype = ctypes.c_int
        xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                           ctypes.c_int, ctypes.c_ulong]

        display = xlib.XOpenDisplay(None)
        if not display:
            raise RuntimeError("cannot open the X display for XTEST")
        display = ctypes.c_void_p(display)

        def keycode(name):
            return xlib.XKeysymToKeycode(display, xlib.XStringToKeysym(name.encode()))

        modifiers = []
        if accelerator.ctrl:
            modifiers.append("Control_L")
        if accelerator.alt:
            modifiers.append("Alt_L")
        if accelerator.shift:
            modifiers.append("Shift_L")
        if accelerator.meta:
            modifiers.append("Super_L")
        key = gs.x11_keysym_name(accelerator.key)
        for name in modifiers:
            xtst.XTestFakeKeyEvent(display, keycode(name), 1, 0)
        xtst.XTestFakeKeyEvent(display, keycode(key), 1, 0)
        xtst.XTestFakeKeyEvent(display, keycode(key), 0, 0)
        for name in reversed(modifiers):
            xtst.XTestFakeKeyEvent(display, keycode(name), 0, 0)
        xlib.XSync(display, 0)

    def _wait_for_viewable_window(self, title, timeout=10.0):
        """Return the id of a mapped window with ``title``, or None."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", title],
                capture_output=True, text=True)
            ids = found.stdout.split()
            if ids:
                return ids[-1]
            time.sleep(0.25)
        return None

    def _focus_window(self, window_id):
        """XSetInputFocus via ``xdotool windowfocus --sync``, retrying."""
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            result = subprocess.run(
                ["xdotool", "windowfocus", "--sync", window_id],
                capture_output=True, text=True, timeout=10)
            if result.returncode == 0 and self._input_focus() == window_id:
                return True
            time.sleep(0.1)
        return False

    def _input_focus(self):
        """The window with X input focus, read back with XGetInputFocus.

        Falls back to ``xdotool getwindowfocus`` when libX11 cannot be loaded.
        """
        try:
            import ctypes

            xlib = ctypes.cdll.LoadLibrary("libX11.so.6")
            xlib.XOpenDisplay.restype = ctypes.c_void_p
            display = xlib.XOpenDisplay(None)
            if display:
                focus = ctypes.c_ulong()
                revert = ctypes.c_int()
                xlib.XGetInputFocus(ctypes.c_void_p(display), ctypes.byref(focus),
                                    ctypes.byref(revert))
                xlib.XCloseDisplay(ctypes.c_void_p(display))
                if focus.value:
                    return str(focus.value)
        except Exception:  # noqa: BLE001 - fall back to xdotool below
            pass
        out = subprocess.run(["xdotool", "getwindowfocus"], capture_output=True, text=True)
        return out.stdout.strip()


if __name__ == "__main__":
    unittest.main(verbosity=2)
