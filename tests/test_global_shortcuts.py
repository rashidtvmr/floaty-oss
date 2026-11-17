"""Pure unit tests for legitimate out-of-focus global shortcut registration.

No X11/Wayland session, display or GTK is required: ``global_shortcuts.py`` is
pure standard library, the helper protocol is exercised with a fake process, and
the controller wiring is checked by parsing the source.

The async contract is covered here too: ``refresh``/``stop`` must return
immediately, readiness arrives through ``on_update``, and a stale completion
(after a Save, a disable or an exit) must never become current or dispatch.
"""
import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "apps/socket_stream_desktop/ui"
if str(UI) not in sys.path:
    sys.path.insert(0, str(UI))

import global_shortcuts as gs  # noqa: E402
from shortcuts import Accelerator, ShortcutMap  # noqa: E402

GTK_SOURCE = (UI / "linux-gtk.py").read_text(encoding="utf-8")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _function_source(name):
    tree = ast.parse(GTK_SOURCE)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(GTK_SOURCE, node)
    raise AssertionError(f"function {name} not found")


def _calls_attribute(name, attribute):
    """True when function ``name`` *calls* ``<something>.<attribute>(...)``.

    A plain string search cannot tell a call from a method *definition*: the
    ``SocketStream`` class (and therefore ``def enable_global_shortcuts``) is
    nested inside ``create_window``. Walking the AST for a ``Call`` whose
    callee is an ``Attribute`` with the given name checks the real behavior —
    that the function invokes the method — not merely that the token appears.
    """
    tree = ast.parse(GTK_SOURCE)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            for inner in ast.walk(node):
                if (isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr == attribute):
                    return True
            return False
    raise AssertionError(f"function {name} not found")


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class KeyMappingTests(unittest.TestCase):
    def test_keysym_names_cover_the_accelerator_grammar(self):
        self.assertEqual(gs.x11_keysym_name("a"), "a")
        self.assertEqual(gs.x11_keysym_name("7"), "7")
        self.assertEqual(gs.x11_keysym_name("f5"), "F5")
        self.assertEqual(gs.x11_keysym_name("equals"), "equal")
        self.assertEqual(gs.x11_keysym_name("enter"), "Return")
        self.assertEqual(gs.x11_keysym_name("left"), "Left")

    def test_modifier_mask_maps_meta_to_super_mod4(self):
        self.assertEqual(gs.x11_modifier_mask(Accelerator.parse("ctrl+alt+s")),
                         gs.X11_CONTROL_MASK | gs.X11_MOD1_MASK)
        self.assertEqual(gs.x11_modifier_mask(Accelerator.parse("ctrl+meta+f8")),
                         gs.X11_CONTROL_MASK | gs.X11_MOD4_MASK)
        self.assertEqual(gs.x11_modifier_mask(Accelerator.parse("shift+a")),
                         gs.X11_SHIFT_MASK)

    def test_lock_variants_cover_capslock_and_numlock(self):
        variants = gs.x11_lock_variants(gs.X11_CONTROL_MASK | gs.X11_MOD1_MASK)
        self.assertIn(gs.X11_CONTROL_MASK | gs.X11_MOD1_MASK, variants)
        self.assertIn(gs.X11_CONTROL_MASK | gs.X11_MOD1_MASK | gs.X11_LOCK_MASK, variants)
        self.assertIn(gs.X11_CONTROL_MASK | gs.X11_MOD1_MASK | gs.X11_MOD2_MASK, variants)
        self.assertEqual(len(variants), len(set(variants)))


class PortalTriggerTests(unittest.TestCase):
    """``preferred_trigger`` must use valid keysym names, not upper-cased ones."""

    def test_every_default_keeps_the_keysym_case(self):
        map_ = ShortcutMap.defaults()
        self.assertEqual(len(map_.actions()), 19)
        triggers = {action: gs.portal_trigger(map_.accelerator_for(action))
                    for action in map_.actions()}
        # The five named keys that the old ``.upper()`` broke.
        self.assertEqual(triggers["open_settings"], "CTRL+ALT+comma")
        self.assertEqual(triggers["previous_question"], "CTRL+ALT+Left")
        self.assertEqual(triggers["next_question"], "CTRL+ALT+Right")
        self.assertEqual(triggers["scroll_answer_up"], "CTRL+ALT+Up")
        self.assertEqual(triggers["scroll_answer_down"], "CTRL+ALT+Down")
        self.assertEqual(triggers["show_overlay"], "CTRL+ALT+SHIFT+o")
        for trigger in triggers.values():
            self.assertNotIn("META", trigger)
            self.assertNotIn("COMMA", trigger)
            self.assertNotIn("LEFT", trigger)
            self.assertNotIn("RIGHT", trigger)
            self.assertNotIn("UP", trigger)
            self.assertNotIn("DOWN", trigger)
            self.assertNotIn("RETURN", trigger)

    def test_meta_maps_to_logo_and_named_keys_are_preserved(self):
        self.assertEqual(gs.portal_trigger(Accelerator.parse("ctrl+meta+f8")), "CTRL+LOGO+F8")
        self.assertEqual(gs.portal_trigger(Accelerator.parse("ctrl+alt+enter")), "CTRL+ALT+Return")
        self.assertEqual(gs.portal_trigger(Accelerator.parse("shift+space")), "SHIFT+space")
        self.assertEqual(gs.portal_trigger(Accelerator.parse("meta+comma")), "LOGO+comma")

    def test_portal_backend_binding_uses_the_trigger_builder(self):
        backend = gs.PortalBackend()
        binding = backend._binding("open_settings", Accelerator.parse("ctrl+alt+comma"))
        self.assertEqual(binding["trigger"], "CTRL+ALT+comma")
        self.assertEqual(binding["description"], "Open settings")


class DebouncerTests(unittest.TestCase):
    def test_one_dispatch_per_action_within_the_window(self):
        clock = [100.0]
        debounce = gs.Debouncer(window=0.120, clock=lambda: clock[0])
        self.assertTrue(debounce.allow("start"))
        self.assertFalse(debounce.allow("start"))
        # A different action is independent.
        self.assertTrue(debounce.allow("stop"))
        clock[0] += 0.121
        self.assertTrue(debounce.allow("start"))

    def test_reset_clears_one_or_all_actions(self):
        debounce = gs.Debouncer(window=10.0, clock=lambda: 0.0)
        self.assertTrue(debounce.allow("start"))
        self.assertTrue(debounce.allow("stop"))
        debounce.reset("start")
        self.assertTrue(debounce.allow("start"))
        self.assertFalse(debounce.allow("stop"))
        debounce.reset()
        self.assertTrue(debounce.allow("stop"))


class FakeBackend:
    """Records calls; ``defer=True`` holds readiness until ``complete()``."""

    def __init__(self, results=None, name="x11-grab", defer=False):
        self.name = name
        self.started = []
        self.stopped = 0
        self.on_action = None
        self._results = results
        self._defer = defer
        self._pending = []

    def start(self, bindings, on_action, on_ready):
        self.started.append(list(bindings))
        self.on_action = on_action
        results = self._results
        if results is None:
            results = [gs.RegistrationResult(a, acc.display(), True, "registered")
                       for a, acc in bindings]
        if self._defer:
            self._pending.append((on_ready, results))
        else:
            on_ready(results)

    def complete(self, index=-1):
        """Deliver one deferred readiness result (default: the latest)."""
        on_ready, results = self._pending.pop(index)
        on_ready(results)

    def stop(self):
        self.stopped += 1


class FakeMap:
    """A minimal shortcut map for generation-sensitive tests."""

    def __init__(self, actions):
        self._actions = list(actions)

    def actions(self):
        return list(self._actions)

    def accelerator_for(self, _action):
        return Accelerator.parse("ctrl+alt+s")


class ServiceTests(unittest.TestCase):
    def _service(self, backend, dispatch=None, platform="x11"):
        updates = []
        service = gs.GlobalShortcutService(
            dispatch or (lambda _a: None), platform=platform, backend=backend,
            on_update=lambda: updates.append(service.status_text()))
        return service, updates

    def test_refresh_registers_every_bound_action_and_composes_status(self):
        backend = FakeBackend()
        service, updates = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        count = len(ShortcutMap.defaults().actions())
        self.assertEqual(len(service.registrations()), count)
        self.assertTrue(all(r.ok for r in service.registrations()))
        self.assertIn(f"{count} of {count} registered", service.status_text())
        self.assertIn("never stolen", service.status_text())
        self.assertTrue(updates, "the status callback must fire")

    def test_conflicts_are_reported_per_action(self):
        results = [gs.RegistrationResult("start", "Ctrl+Alt+S", True, "registered"),
                   gs.RegistrationResult("quit", "Ctrl+Alt+Q", False,
                                         "already grabbed by another client")]
        service, _ = self._service(FakeBackend(results))
        service.refresh(ShortcutMap.defaults(), True)
        text = service.status_text()
        self.assertIn("quit", text)
        self.assertIn("never stolen", text)

    def test_disabled_releases_and_reports(self):
        backend = FakeBackend()
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.refresh(ShortcutMap.defaults(), False)
        self.assertGreaterEqual(backend.stopped, 1)
        self.assertEqual(service.registrations(), [])
        self.assertIn("disabled", service.status_text())

    def test_rebind_stops_the_previous_registration(self):
        backend = FakeBackend()
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.refresh(ShortcutMap.defaults(), True)
        self.assertEqual(len(backend.started), 2)
        self.assertGreaterEqual(backend.stopped, 2)

    def test_backend_actions_are_forwarded_to_dispatch(self):
        seen = []
        backend = FakeBackend()
        service, _ = self._service(backend, dispatch=seen.append)
        service.refresh(ShortcutMap.defaults(), True)
        backend.on_action("start")
        self.assertEqual(seen, ["start"])

    def test_stop_releases_the_backend(self):
        backend = FakeBackend()
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.stop()
        self.assertGreaterEqual(backend.stopped, 1)

    def test_wayland_without_portal_reports_unsupported_not_xwayland_grabs(self):
        # The backend identity must be the real Wayland portal backend: a fake
        # named "x11-grab" would mask the wrong fallback and never exercise the
        # honest "portal unavailable" status.
        results = [gs.RegistrationResult("start", "Ctrl+Alt+S", False,
                                         "portal dependencies unavailable")]
        service, _ = self._service(FakeBackend(results, name="wayland-portal"),
                                   platform="wayland")
        service.refresh(ShortcutMap.defaults(), True)
        text = service.status_text()
        self.assertIn("unavailable", text)
        self.assertIn("XWayland grabs only work while an XWayland window is focused", text)
        self.assertIn("not used as a fallback", text)
        self.assertNotIn("active (X11 passive grabs)", text)

    def test_custom_backend_reports_active_by_its_own_name(self):
        # A backend that is neither the X11 grab helper nor the Wayland portal
        # must be described by its own name, never presented as one of them.
        results = [gs.RegistrationResult("start", "Ctrl+Alt+S", True, "registered"),
                   gs.RegistrationResult("quit", "Ctrl+Alt+Q", False, "not bound")]
        service, _ = self._service(FakeBackend(results, name="fake-injected"))
        service.refresh(ShortcutMap.defaults(), True)
        text = service.status_text()
        self.assertIn("active via fake-injected", text)
        self.assertIn("1 of 2 registered", text)
        self.assertIn("quit", text)
        self.assertNotIn("X11 passive grabs", text)
        self.assertNotIn("desktop portal", text)

    def test_null_backend_stays_unavailable_and_never_claims_active(self):
        service, _ = self._service(gs.NullBackend("no display"))
        service.refresh(ShortcutMap.defaults(), True)
        text = service.status_text()
        self.assertIn("Global shortcuts unavailable", text)
        self.assertIn("no display", text)
        self.assertNotIn("active via", text)
        self.assertNotIn("registered", text)

    # -- async contract ---------------------------------------------------

    def test_refresh_returns_immediately_with_registering_status(self):
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend)
        start = time.monotonic()
        service.refresh(ShortcutMap.defaults(), True)
        self.assertLess(time.monotonic() - start, 0.2,
                        "refresh must not wait for helper readiness")
        self.assertIn("Registering", service.status_text())
        self.assertEqual(service.registrations(), [])
        self.assertTrue(backend._pending, "readiness must still be in flight")

    def test_stale_completion_after_disable_is_ignored(self):
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.refresh(ShortcutMap.defaults(), False)  # disable before it lands
        backend.complete()                               # the old grant arrives late
        self.assertEqual(service.registrations(), [])
        self.assertIn("disabled", service.status_text())

    def test_stale_completion_after_stop_is_ignored(self):
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.stop()
        backend.complete()
        self.assertEqual(service.registrations(), [])

    def test_only_the_latest_generation_becomes_current(self):
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend)
        service.refresh(FakeMap(["start"]), True)
        service.refresh(FakeMap(["start", "quit"]), True)
        backend.complete(1)  # the latest refresh
        self.assertEqual(len(service.registrations()), 2)
        backend.complete(0)  # the stale one must not overwrite it
        self.assertEqual(len(service.registrations()), 2)

    def test_a_stale_backend_activation_never_dispatches(self):
        seen = []
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend, dispatch=seen.append)
        service.refresh(ShortcutMap.defaults(), True)
        service.stop()
        backend.on_action("start")  # a late grant must not trigger Start
        self.assertEqual(seen, [])

    def test_a_current_backend_activation_dispatches(self):
        seen = []
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend, dispatch=seen.append)
        service.refresh(ShortcutMap.defaults(), True)
        backend.complete()
        backend.on_action("start")
        self.assertEqual(seen, ["start"])

    def test_suspend_releases_and_blocks_a_late_grant(self):
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.suspend()
        self.assertGreaterEqual(backend.stopped, 1)
        backend.complete()  # the released helper's grant arrives late
        self.assertEqual(service.registrations(), [])
        self.assertIn("paused while recording", service.status_text())

    def test_refresh_after_suspend_reregisters(self):
        backend = FakeBackend(defer=True)
        service, _ = self._service(backend)
        service.refresh(ShortcutMap.defaults(), True)
        service.suspend()
        service.refresh(ShortcutMap.defaults(), True)
        backend.complete()  # the resume refresh
        self.assertTrue(service.registrations())


class BackendSelectionTests(unittest.TestCase):
    def test_platform_selects_the_honest_backend(self):
        self.assertIsInstance(gs.backend_for_platform("x11"), gs.X11GrabBackend)
        self.assertIsInstance(gs.backend_for_platform("wayland"), gs.PortalBackend)
        self.assertIsInstance(gs.backend_for_platform("unknown"), gs.NullBackend)

    def test_null_backend_reports_unavailable(self):
        backend = gs.NullBackend("no display")
        ready = []
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, ready.append)
        self.assertFalse(ready[0][0].ok)
        self.assertIn("no display", ready[0][0].reason)


class FakeStdout:
    def __init__(self, lines):
        self._lines = list(lines)
        self.closed = False

    def __iter__(self):
        return iter(self._lines)

    def close(self):
        self.closed = True


class FakeStdin:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self, lines):
        self.stdout = FakeStdout(lines)
        self.stdin = FakeStdin()
        self.pid = 4321
        self._poll = None
        self.terminated = False

    def poll(self):
        return self._poll

    def terminate(self):
        self.terminated = True
        self._poll = 0

    def wait(self, timeout=None):
        return 0


class SlowReapProc(FakeProc):
    """A process whose ``wait`` blocks until the test releases it."""

    def __init__(self, lines):
        super().__init__(lines)
        self.release = threading.Event()
        self.reaped = threading.Event()

    def wait(self, timeout=None):
        self.release.wait(5)
        self.reaped.set()
        return 0


class X11BackendProtocolTests(unittest.TestCase):
    def _backend(self, lines, timeout=2.0, popen=None):
        proc = FakeProc(lines)
        backend = gs.X11GrabBackend(python="python3", helper_path="/tmp/helper.py",
                                    popen=popen or (lambda command, **kwargs: proc),
                                    timeout=timeout)
        return backend, proc

    def test_summary_and_activated_lines_are_parsed(self):
        summary = {"type": "summary", "backend": "x11-grab",
                   "registered": ["start"], "conflicts": [{"action": "quit", "reason": "reserved"}]}
        backend, proc = self._backend([json.dumps(summary) + "\n",
                                       json.dumps({"type": "activated", "action": "start"}) + "\n"])
        seen, ready = [], []
        backend.start([("start", Accelerator.parse("ctrl+alt+s")),
                       ("quit", Accelerator.parse("ctrl+alt+q"))], seen.append, ready.append)
        self.assertTrue(_wait_for(lambda: bool(ready)), "readiness never arrived")
        by_action = {r.action: r for r in ready[0]}
        self.assertTrue(by_action["start"].ok)
        self.assertFalse(by_action["quit"].ok)
        self.assertEqual(by_action["quit"].reason, "reserved")
        self.assertTrue(_wait_for(lambda: bool(seen)))
        self.assertEqual(seen, ["start"])
        backend.stop()
        self.assertTrue(proc.terminated)

    def test_payload_carries_keysym_and_modifiers(self):
        backend, _proc = self._backend([])
        payload = backend.payload([("start", Accelerator.parse("ctrl+alt+left"))])
        self.assertEqual(payload["bindings"],
                         [{"action": "start", "keysym": "Left",
                           "modifiers": gs.X11_CONTROL_MASK | gs.X11_MOD1_MASK}])

    def test_missing_summary_is_reported(self):
        backend, _proc = self._backend(["not json\n"], timeout=0.2)
        ready = []
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, ready.append)
        self.assertTrue(_wait_for(lambda: bool(ready)))
        self.assertFalse(ready[0][0].ok)
        self.assertIn("readiness", ready[0][0].reason)

    def test_helper_launch_failure_is_reported(self):
        def popen(_command, **_kwargs):
            raise OSError("no such file")

        backend = gs.X11GrabBackend(python="python3", helper_path="/tmp/helper.py",
                                    popen=popen, timeout=0.2)
        ready = []
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, ready.append)
        self.assertFalse(ready[0][0].ok)
        self.assertIn("could not start", ready[0][0].reason)

    def test_helper_is_spawned_with_a_parent_owned_stdin_pipe(self):
        captured = {}

        def popen(_command, **kwargs):
            captured.update(kwargs)
            return FakeProc([])

        backend = gs.X11GrabBackend(python="python3", helper_path="/tmp/helper.py",
                                    popen=popen, timeout=0.2)
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, lambda _r: None)
        self.assertIs(captured.get("stdin"), subprocess.PIPE)
        self.assertIsNot(captured.get("stdin"), subprocess.DEVNULL)
        backend.stop()

    def test_stop_closes_the_parent_pipe(self):
        backend, proc = self._backend([])
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, lambda _r: None)
        backend.stop()
        self.assertTrue(proc.stdin.closed,
                        "closing stdin is what lets the helper release on a crash")

    def test_start_returns_before_readiness_arrives(self):
        backend, proc = self._backend([], timeout=5.0)
        ready = []
        start = time.monotonic()
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, ready.append)
        self.assertLess(time.monotonic() - start, 0.5,
                        "start must not block the caller on the helper summary")
        self.assertEqual(ready, [])
        backend.stop()

    def test_stop_returns_before_the_helper_is_reaped(self):
        proc = SlowReapProc([])
        backend = gs.X11GrabBackend(python="python3", helper_path="/tmp/helper.py",
                                    popen=lambda command, **kwargs: proc, timeout=0.2)
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, lambda _r: None)
        start = time.monotonic()
        backend.stop()
        self.assertLess(time.monotonic() - start, 0.5,
                        "stop must not wait for the helper to exit")
        proc.release.set()
        self.assertTrue(proc.reaped.wait(2))

    def test_granted_trigger_is_reported_instead_of_the_requested_one(self):
        summary = {"type": "summary", "backend": "wayland-portal",
                   "registered": ["start"],
                   "granted": [{"action": "start", "trigger": "LOGO+S"}],
                   "conflicts": [], "unavailable": ""}
        backend, _proc = self._backend([json.dumps(summary) + "\n"])
        ready = []
        backend.start([("start", Accelerator.parse("ctrl+alt+s"))], None, ready.append)
        self.assertTrue(_wait_for(lambda: bool(ready)))
        self.assertTrue(ready[0][0].ok)
        self.assertEqual(ready[0][0].reason, "LOGO+S")


class X11HelperProcessTests(unittest.TestCase):
    """The helper must release its grabs when the parent's pipe closes."""

    def _helper(self):
        return _load("global_shortcuts_helper", UI / "global_shortcuts_helper.py")

    def test_parent_pipe_fd_accepts_a_pipe_and_rejects_a_file(self):
        helper = self._helper()
        read_fd, write_fd = os.pipe()
        try:
            self.assertEqual(helper.parent_pipe_fd(read_fd), read_fd)
        finally:
            os.close(read_fd)
            os.close(write_fd)
        with tempfile.TemporaryFile() as handle:
            self.assertIsNone(helper.parent_pipe_fd(handle.fileno()))

    def test_stdin_closed_detects_eof(self):
        helper = self._helper()
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"x")
        os.close(write_fd)
        self.assertFalse(helper.stdin_closed(read_fd))  # one buffered byte
        self.assertTrue(helper.stdin_closed(read_fd))   # then EOF
        os.close(read_fd)

    def test_pump_events_exits_when_the_parent_pipe_closes(self):
        helper = self._helper()
        read_fd, write_fd = os.pipe()
        os.close(write_fd)  # the parent's end is gone

        class FakeLib:
            def XPending(self, _display):
                return 0

        running = {"go": True}
        start = time.monotonic()
        helper.pump_events(FakeLib(), None, 999, read_fd, running, {}, 0)
        self.assertLess(time.monotonic() - start, 2.0,
                        "the loop must exit on EOF, not spin")
        os.close(read_fd)

    def test_pump_events_keeps_running_without_a_parent_pipe(self):
        helper = self._helper()
        connection, writer = os.pipe()

        class FakeLib:
            def XPending(self, _display):
                return 0

        running = {"go": True}
        timer = threading.Timer(0.4, lambda: running.__setitem__("go", False))
        timer.start()
        try:
            helper.pump_events(FakeLib(), None, connection, None, running, {}, 0)
        finally:
            timer.cancel()
            os.close(connection)
            os.close(writer)
        self.assertFalse(running["go"])


class FakeShortcuts:
    def __init__(self):
        self.dispatched = []

    def accelerator_for(self, action):
        return action

    def dispatch(self, accelerator):
        self.dispatched.append(accelerator)


class DispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(GTK_SOURCE)
        function = next(node for node in ast.walk(tree)
                        if isinstance(node, ast.FunctionDef) and node.name == "_dispatch_action")
        scope = {}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "_dispatch_action", "exec"), scope)
        cls.dispatch = staticmethod(scope["_dispatch_action"])

    def _fake(self, clock):
        class Fake:
            def __init__(self):
                self._exiting = False
                self._recording_action = ""
                self.shortcut_entries = {}
                self.shortcuts = FakeShortcuts()
                self._global_debounce = gs.Debouncer(window=0.120, clock=lambda: clock[0])
                self.written = []
                self.active = False
                self.focus = None

            def is_active(self):
                return self.active

            def get_focus(self):
                return self.focus

            def write(self, text):
                self.written.append(text)

        return Fake()

    def test_local_and_global_paths_debounce_into_one_dispatch(self):
        clock = [0.0]
        fake = self._fake(clock)
        self.assertTrue(self.dispatch(fake, "start", "local"))
        self.assertFalse(self.dispatch(fake, "start", "global"))
        self.assertEqual(fake.shortcuts.dispatched, ["start"])
        clock[0] = 0.2
        self.assertTrue(self.dispatch(fake, "start", "global"))
        self.assertEqual(fake.shortcuts.dispatched, ["start", "start"])

    def test_recording_and_exit_guards_block_dispatch(self):
        clock = [0.0]
        fake = self._fake(clock)
        fake._recording_action = "start"
        self.assertFalse(self.dispatch(fake, "start", "local"))
        fake._recording_action = ""
        fake._exiting = True
        self.assertFalse(self.dispatch(fake, "start", "global"))
        self.assertEqual(fake.shortcuts.dispatched, [])

    def test_shortcut_entry_focus_blocks_dispatch(self):
        clock = [0.0]
        fake = self._fake(clock)
        entry = object()
        fake.shortcut_entries = {"start": entry}
        fake.active = True
        fake.focus = entry
        self.assertFalse(self.dispatch(fake, "start", "local"))
        self.assertEqual(fake.shortcuts.dispatched, [])


class PortalHelperTests(unittest.TestCase):
    """The portal helper's summary must reach the parent before the loop exits."""

    def _portal(self):
        module = _load("global_shortcuts_portal", UI / "global_shortcuts_portal.py")
        emitted = []
        module.emit = emitted.append

        class FakeLoop:
            def is_running(self):
                return False

            def quit(self):
                pass

        class FakeGLib:
            def MainLoop(self):
                return FakeLoop()

            def source_remove(self, _source_id):
                pass

            def timeout_add_seconds(self, *_args):
                return 1

        portal = module.PortalShortcuts([{"action": "start"}], object(), FakeGLib())
        return module, portal, emitted

    def test_summary_is_emitted_on_bind_not_after_loop_exit(self):
        _module, portal, emitted = self._portal()
        # Simulate a successful bind: the summary must be emitted immediately so
        # the parent's readiness read succeeds.
        portal.on_shortcuts_bound({"shortcuts": [("start", {})]})
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["type"], "summary")
        self.assertEqual(emitted[0]["registered"], ["start"])
        self.assertEqual(emitted[0]["unavailable"], "")

    def test_summary_is_never_emitted_twice(self):
        _module, portal, emitted = self._portal()
        portal.on_shortcuts_bound({"shortcuts": [("start", {})]})
        portal.report()  # a later report must not duplicate the summary line
        self.assertEqual(len(emitted), 1)

    def test_failure_reports_unavailable(self):
        _module, portal, emitted = self._portal()
        portal.fail("the compositor denied the request")
        portal.report()
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["unavailable"], "the compositor denied the request")

    def test_ungranted_bindings_are_conflicts_not_silent(self):
        _module, portal, emitted = self._portal()
        portal.bindings = [{"action": "start"}, {"action": "quit"}]
        portal.on_shortcuts_bound({"shortcuts": [("start", {})]})
        self.assertEqual(emitted[0]["registered"], ["start"])
        self.assertEqual([c["action"] for c in emitted[0]["conflicts"]], ["quit"])

    def test_granted_trigger_description_is_reported(self):
        _module, portal, emitted = self._portal()
        portal.on_shortcuts_bound(
            {"shortcuts": [("start", {"trigger_description": "LOGO+S"})]})
        self.assertEqual(emitted[0]["granted"], [{"action": "start", "trigger": "LOGO+S"}])

    def test_portal_waits_longer_for_approval_than_x11(self):
        self.assertGreater(gs.PortalBackend.timeout, gs.X11GrabBackend.timeout)


class PortalParentPipeTests(unittest.TestCase):
    """The portal helper must abort its session when the parent pipe closes."""

    def _module(self):
        return _load("global_shortcuts_portal", UI / "global_shortcuts_portal.py")

    def _glib(self):
        class FakeChannel:
            def set_flags(self, _flags):
                pass

            def get_flags(self):
                return 0

        class FakeIOChannel:
            @staticmethod
            def unix_new(_fd):
                return FakeChannel()

        class FakeGLib:
            PRIORITY_DEFAULT = 0
            IOFlags = SimpleNamespace(NONBLOCK=1)
            IOCondition = SimpleNamespace(IN=1, HUP=2, ERR=4)
            IOChannel = FakeIOChannel

            @staticmethod
            def io_add_watch(channel, priority, condition, func):
                return func

        return FakeGLib

    def test_watch_parent_aborts_the_session_on_eof(self):
        module = self._module()
        glib = self._glib()
        read_fd, write_fd = os.pipe()
        finished = []

        class FakeController:
            def finish(self):
                finished.append(True)

        os.close(write_fd)  # the parent's end is gone
        try:
            handler = module.watch_parent(FakeController(), glib, fd=read_fd)
            self.assertTrue(callable(handler))
            self.assertFalse(handler(None, glib.IOCondition.IN))
            self.assertEqual(finished, [True])
        finally:
            os.close(read_fd)

    def test_watch_parent_ignores_a_non_pipe(self):
        module = self._module()
        with tempfile.TemporaryFile() as handle:
            self.assertIsNone(
                module.watch_parent(object(), self._glib(), fd=handle.fileno()))

    def test_parent_pipe_fd_accepts_a_pipe_and_rejects_a_file(self):
        module = self._module()
        read_fd, write_fd = os.pipe()
        try:
            self.assertEqual(module.parent_pipe_fd(read_fd), read_fd)
        finally:
            os.close(read_fd)
            os.close(write_fd)
        with tempfile.TemporaryFile() as handle:
            self.assertIsNone(module.parent_pipe_fd(handle.fileno()))


class ControllerWiringTests(unittest.TestCase):
    def test_global_backend_starts_only_in_the_real_gui_run(self):
        # The method *definition* lives inside create_window (the SocketStream
        # class is nested there), so a string search is wrong. The requirement
        # is about the *call*: only _run_gui may invoke it.
        self.assertTrue(_calls_attribute("_run_gui", "enable_global_shortcuts"))
        self.assertFalse(_calls_attribute("create_window", "enable_global_shortcuts"))

    def test_run_gui_shows_the_window_before_scheduling_registration(self):
        source = _function_source("_run_gui")
        # The window is shown first; registration is deferred onto the main loop
        # so it can never block Gtk.main before the UI is visible.
        self.assertLess(source.index("window.show_all()"),
                        source.index("window.enable_global_shortcuts()"))
        self.assertIn("GLib.idle_add", source)

    def test_install_refreshes_and_exit_stops(self):
        self.assertIn("self._global_shortcuts.refresh", _function_source("_install_shortcuts"))
        self.assertIn("self._global_shortcuts.stop", _function_source("on_exit"))

    def test_global_callback_marshals_through_glib_idle(self):
        source = _function_source("_global_action")
        self.assertIn("GLib.idle_add", source)
        self.assertIn("_dispatch_action", source)

    def test_status_updates_marshal_through_glib_idle(self):
        source = _function_source("_global_shortcuts_updated")
        self.assertIn("GLib.idle_add", source)
        self.assertIn("_apply_global_status", source)
        self.assertIn("_update_global_status", _function_source("_apply_global_status"))

    def test_service_is_constructed_with_the_status_callback(self):
        self.assertIn("on_update=self._global_shortcuts_updated",
                      _function_source("enable_global_shortcuts"))

    def test_recording_suspends_and_restores_the_grabs(self):
        # A passive grab would swallow the very keys being recorded.
        self.assertIn("self._global_shortcuts.suspend()",
                      _function_source("record_shortcut"))
        self.assertIn("_resume_global_shortcuts",
                      _function_source("_cancel_shortcut_recording"))
        self.assertIn("_resume_global_shortcuts",
                      _function_source("record_shortcut_key"))
        self.assertIn("_install_shortcuts",
                      _function_source("_resume_global_shortcuts"))

    def test_helper_scripts_are_present_and_scoped(self):
        x11 = (UI / "global_shortcuts_helper.py").read_text(encoding="utf-8")
        self.assertIn("XGrabKey", x11)
        self.assertIn("XUngrabKey", x11)
        self.assertIn("BadAccess", x11)
        self.assertIn("parent_pipe_fd", x11)
        portal = (UI / "global_shortcuts_portal.py").read_text(encoding="utf-8")
        self.assertIn("org.freedesktop.portal.GlobalShortcuts", portal)
        self.assertIn("BindShortcuts", portal)
        self.assertIn("watch_parent", portal)


if __name__ == "__main__":
    unittest.main()
