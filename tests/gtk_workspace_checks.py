#!/usr/bin/env python3
"""Opt-in real GTK3 checks; run on Linux under Xvfb or a desktop session.

    xvfb-run -a -s '-screen 0 1920x1080x24' python3 tests/gtk_workspace_checks.py

All questions/processes are synthetic. Preferences use a temporary directory.
SOCKET_STREAM_GTK_ARTIFACT_DIR optionally retains drawings of these test windows.
This checks the native UI, not received screen-share pixels or audio hardware.
"""
import importlib.util
import ctypes
import ctypes.util
import json
import os
import shutil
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
sys.path.insert(0, str(UI))

from overlay_guard import detect_session, ensure_panel_backend

ensure_panel_backend(detect_session())
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

import ui_theme

spec = importlib.util.spec_from_file_location("gtk_workspace", UI / "linux-gtk.py")
controller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controller)


def pump(milliseconds=180):
    loop = GLib.MainLoop()
    GLib.timeout_add(milliseconds, lambda: (loop.quit(), False)[1])
    loop.run()


def stamp():
    return time.strftime("%H:%M:%S.%f")[:-3]


def wait_for(predicate, timeout=4000):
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


def text_of(widget):
    buffer = widget.get_buffer()
    return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)


def artifact(widget, name):
    directory = os.environ.get("SOCKET_STREAM_GTK_ARTIFACT_DIR")
    if not directory:
        return
    import cairo

    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, widget.get_allocated_width(), widget.get_allocated_height())
    widget.draw(cairo.Context(surface))
    surface.write_to_png(str(path / (name + ".png")))


SOLUTION = (
    "Question: How can you solve Two Sum in O(n) time?\nAnswer: "
    "Use a **hash map** to remember the indices of numbers you've already seen.\n\n"
    "### Solution\n```python\ndef two_sum(nums, target):\n    seen = {}\n"
    "    for i, value in enumerate(nums):\n        complement = target - value\n"
    "        if complement in seen:\n            return [seen[complement], i]\n"
    "        seen[value] = i\n    return []\n```\n"
    "Look up the complement **before** inserting the current value, so an index is never reused.\n\n"
    "**Time:** O(n) average · **Space:** O(n)\n\n"
    "Works with duplicates, negative values, and a solution using the first element."
)

FAKE_CLI = '''#!/usr/bin/python3
import json, signal, sys
sequence = 0
def emit(kind, **fields):
    global sequence
    sequence += 1
    print(json.dumps(dict(schema=1, type=kind, session_id="synthetic-process", sequence=sequence,
                          source="microphone", **fields)), flush=True)
def stop(*_):
    emit("answer_delta", request_id="two", text="LATE AFTER STOP")
    emit("session_stopped")
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
emit("session_started")
emit("question_detected", request_id="one", text="First synthetic question?")
emit("answer_delta", request_id="one", text="First synthetic answer")
emit("answer_completed", request_id="one")
if sys.argv[1] == "replay-events":
    emit("session_stopped")
    raise SystemExit(0)
for command in sys.stdin:
    if command.strip() == "pause":
        emit("session_paused")
    elif command.strip() == "resume":
        emit("session_resumed")
        emit("question_detected", request_id="two", text="Second synthetic question?")
        emit("answer_delta", request_id="two", text="Second synthetic answer")
'''


class WorkspaceChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Gtk.init_check()[0]:
            raise RuntimeError("GTK3 needs a display; use xvfb-run or your Linux desktop")
        cls.gtk_messages = []
        cls.callback_errors = []
        cls.log_handler = GLib.log_set_handler(
            "Gtk", GLib.LogLevelFlags.LEVEL_WARNING | GLib.LogLevelFlags.LEVEL_CRITICAL,
            lambda domain, level, message, data: cls.gtk_messages.append(message), None)
        cls.old_excepthook = sys.excepthook
        sys.excepthook = lambda kind, error, trace: cls.callback_errors.append(f"{kind.__name__}: {error}")
        cls.old_cli = controller.CLI

    @classmethod
    def tearDownClass(cls):
        sys.excepthook = cls.old_excepthook
        GLib.log_remove_handler("Gtk", cls.log_handler)
        controller.CLI = cls.old_cli

    def setUp(self):
        self.gtk_messages.clear()
        self.callback_errors.clear()
        self.directory = tempfile.TemporaryDirectory(prefix="socket-stream-gtk-")
        self.path = Path(self.directory.name)
        self.saved_env = {key: os.environ.get(key) for key in ("SOCKET_STREAM_CONFIG", "XDG_CONFIG_HOME")}
        os.environ["SOCKET_STREAM_CONFIG"] = str(self.path / "config.json")
        os.environ["XDG_CONFIG_HOME"] = str(self.path)
        fake = self.path / "synthetic-cli"
        fake.write_text(FAKE_CLI)
        fake.chmod(0o700)
        controller.CLI = fake
        self.app = controller.create_window()
        self.app.show_all()
        self.panel = self.app.floating
        self.panel.show()
        self.sequence = 0
        pump()

    def tearDown(self):
        self.app.on_exit()
        self.assertTrue(wait_for(lambda: getattr(self.panel, "_destroyed", False)), "owned child did not exit")
        self.assertEqual(self.callback_errors, [], "GTK callback exceptions")
        self.assertEqual(self.gtk_messages, [], "GTK warnings/criticals")
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.directory.cleanup()

    def send(self, kind, rid=None, **fields):
        self.sequence += 1
        event = dict(schema=1, type=kind, session_id="gtk-test", sequence=self.sequence, source="microphone", **fields)
        if rid is not None:
            event["request_id"] = rid
        self.app.apply_live_event(event)

    def seed(self, answer=SOLUTION):
        self.app.active_provider = "Synthetic preview"
        self.send("session_started")
        self.send("question_detected", "one", text="How can you solve Two Sum in O(n) time?")
        self.send("answer_delta", "one", text=answer)
        self.send("answer_completed", "one")
        pump()

    def test_theme_layout_and_compact_reading_space(self):
        provider = Gtk.CssProvider()
        errors = []
        provider.connect("parsing-error", lambda _p, _s, error: errors.append(str(error)))
        provider.load_from_data(ui_theme.CSS)
        self.assertEqual(errors, [])
        self.seed()
        self.panel.pin_question()
        pump()
        artifact(self.app, "workspace-session")
        artifact(self.panel.window, "answer-panel")
        for page in ("capture", "appearance", "shortcuts", "tools"):
            self.app.navigate(page)
            self.app.resize(840, 580)
            pump(200)
            self.assertEqual(self.app.workspace_stack.get_visible_child_name(), page)
            self.assertLessEqual(self.app.get_size().width, 1000, page)
            artifact(self.app, "workspace-" + page)
        self.panel.compact_button.set_active(True)
        pump(200)
        self.assertEqual(tuple(self.panel.window.get_size()), (560, 456))
        self.assertGreaterEqual(self.panel.answer_scroll.get_allocated_height(), 100)
        self.assertGreater(self.panel.answer_scroll.get_vadjustment().get_upper(),
                           self.panel.answer_scroll.get_vadjustment().get_page_size())
        self.assertEqual(self.panel.window.get_opacity(), 1.0)
        artifact(self.panel.window, "answer-compact")

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_POINTER_CHECKS") == "1", "opt-in pointer checks")
    def test_real_pointer_drag_resize_and_panel_identity(self):
        if not shutil.which("xdotool") or not shutil.which("xprop"):
            self.skipTest("xdotool and xprop are required")
        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11

        self.assertTrue(isinstance(self.panel.window.get_window(), GdkX11.X11Window))
        xid = self.panel.window.get_window().get_xid()
        properties = subprocess.check_output(["xprop", "-id", str(xid), "WM_CLASS", "_NET_WM_WINDOW_TYPE"], text=True)
        self.assertIn('"socket_stream_overlay"', properties)
        pointer = dict(line.split("=", 1) for line in subprocess.check_output(
            ["xdotool", "getmouselocation", "--shell"], text=True).splitlines() if "=" in line)
        from gtk_input import DesktopInput
        screen = self.app.get_screen()
        device = DesktopInput(screen.get_width(), screen.get_height())

        def move_drag(handle, dx, dy):
            self.panel.window.get_window().raise_()
            pump(60)
            wx, wy = self.panel.window.get_position()
            hx, hy = handle.translate_coordinates(self.panel.window, 0, 0)
            x = wx + hx + handle.get_allocated_width() // 2
            y = wy + hy + handle.get_allocated_height() // 2
            if os.environ.get("SOCKET_STREAM_DEBUG"):
                print(f"Pointer target: {x},{y}; XID={xid}; handle={hx},{hy}", flush=True)
            for action in (lambda: device.move(x, y), lambda: device.button(True),
                           lambda: device.move(x + dx, y + dy), lambda: device.button(False)):
                action()
                pump(90)
                if os.environ.get("SOCKET_STREAM_DEBUG"):
                    print(subprocess.check_output(["xdotool", "getmouselocation", "--shell"], text=True).strip(), flush=True)

        try:
            before = tuple(self.panel.window.get_position())
            if os.environ.get("SOCKET_STREAM_DEBUG"):
                print(f"[t] {stamp()} drag1-begin", flush=True)
            move_drag(self.panel.drag_handle, 64, 36)
            after = tuple(self.panel.window.get_position())
            self.assertEqual(after, (before[0] + 64, before[1] + 36))
            size = tuple(self.panel.window.get_size())
            if os.environ.get("SOCKET_STREAM_DEBUG"):
                print(f"[t] {stamp()} drag1-done drag2-begin", flush=True)
            move_drag(self.panel.resize_handle, 80, 60)
            self.assertEqual(tuple(self.panel.window.get_size()), (size[0] + 80, size[1] + 60))
            print(f"Pointer checks ({device.backend}): moved {before} -> {after}; resized {size} -> {tuple(self.panel.window.get_size())}; WM_CLASS=socket_stream_overlay", flush=True)
        finally:
            if os.environ.get("SOCKET_STREAM_DEBUG"):
                print(f"[t] {stamp()} drag-restore", flush=True)
            device.button(False)
            device.move(int(pointer["X"]), int(pointer["Y"]))
            device.close()

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_POINTER_CHECKS") == "1", "opt-in X11 key checks")
    def test_x11_meta_binding_receives_real_key_events(self):
        if not shutil.which("xdotool"):
            self.skipTest("xdotool is required")
        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11

        self.seed()
        self.app._install_shortcuts(controller.parse_bindings({"pin_question": "meta+f8"}), True)
        self.panel.hide()
        self.app.set_focus(None)
        # XQueryPointer is known to remain stale after compositor-routed
        # movement on this GNOME Wayland session.  Use a server timestamp and
        # direct focus request instead; the keys below still come from the
        # physical uinput device rather than GTK's synthetic API.
        # GDK exposes the server timestamp from the mapped X11 window; do not
        # use the local epoch clock (its units/epoch are not X timestamps).
        server_time = GdkX11.x11_get_server_time(self.app.get_window())
        self.app.present_with_time(server_time)
        self.app.get_window().focus(server_time)
        pump()
        if os.environ.get("SOCKET_STREAM_DEBUG"):
            print(f"[t] {stamp()} key-test presented", flush=True)
        self.assertIsInstance(self.app.get_window(), GdkX11.X11Window)
        from gtk_input import DesktopInput
        screen = self.app.get_screen()
        device = DesktopInput(screen.get_width(), screen.get_height())
        try:
            if device.fd is None:
                subprocess.run(["xdotool", "windowfocus", "--sync", str(self.app.get_window().get_xid())], check=True, timeout=3)
            else:
                self.assertTrue(wait_for(self.app.has_toplevel_focus, timeout=1200),
                                "control window did not receive compositor focus")
            self.assertTrue(wait_for(self.app.has_toplevel_focus, timeout=1200), "control window did not receive desktop focus")
            for key, pressed in (("super", True), ("f8", True), ("f8", False), ("super", False)):
                device.key(key, pressed)
                pump(60)
            self.assertTrue(self.app.live_state.display_snapshot()["pinned"], "Meta/Super shortcut did not dispatch")
            print(f"Meta/Super + F8 dispatched through {device.backend}", flush=True)
        finally:
            device.close()

    def test_conversation_inline_pins_and_copy(self):
        self.seed()
        self.assertIs(self.app.live_state, self.panel._model.state)
        self.assertEqual(set(self.panel._pin_buttons), {"one"})
        self.panel._pin_buttons["one"].clicked()
        self.send("question_detected", "two", text="What is binary search?")
        self.send("answer_delta", "two", text="Second answer")
        self.send("answer_completed", "two")
        self.send("transcript_updated", text="New speech in the same session")
        pump()
        rendered = text_of(self.panel.answer)
        self.assertIn("two_sum", rendered)
        self.assertNotIn("```", rendered)
        self.assertNotIn("Question:", rendered)
        self.assertEqual(rendered.count("How can you solve Two Sum in O(n) time?"), 1)
        self.assertEqual(rendered.count("What is binary search?"), 1)
        self.assertEqual(rendered.count("Second answer"), 1)
        self.assertLess(rendered.index("two_sum"), rendered.index("What is binary search?"))
        self.assertEqual(set(self.panel._pin_buttons), {"one", "two"})
        self.assertTrue(self.panel._pin_buttons["one"].get_active())
        self.assertFalse(self.panel._pin_buttons["two"].get_active())
        self.assertEqual(self.panel.latest_button.get_label(), "1 new · Latest")
        self.assertEqual(len(self.app.session_questions.get_children()), 2)
        self.assertNotIn("questions", [child.get_name() for child in self.panel.history_stack.get_children()])
        self.assertIsNone(self.panel.history_stack.get_child_by_name("questions"))
        self.assertEqual(self.app.live_state.snapshot()["answer"], "Second answer")
        self.assertIn("New speech", text_of(self.panel.transcript))
        artifact(self.panel.window, "conversation-two-turns")
        copied = []
        self.panel._on_copy = copied.append
        self.panel.copy_button.clicked()
        self.assertIn("```python", copied[0])
        self.assertNotIn("Question:", copied[0])
        self.panel._pin_buttons["two"].clicked()
        pump()
        self.assertFalse(self.panel._pin_buttons["one"].get_active())
        self.assertTrue(self.panel._pin_buttons["two"].get_active())
        self.assertEqual(self.panel.answer_text(), "Second answer")
        self.panel.copy_button.clicked()
        self.assertEqual(copied[-1], "Second answer")
        self.panel._pin_buttons["two"].clicked()
        pump()
        self.assertFalse(self.app.live_state.display_snapshot()["pinned"])
        self.assertEqual(text_of(self.panel.answer), rendered)
        self.panel.history_button.set_active(True)
        self.panel.history_stack.set_visible_child_name("transcript")
        pump()
        artifact(self.panel.window, "conversation-source-preview")
        self.panel.history_button.set_active(False)

    def test_conversation_resets_without_old_pins_or_answers(self):
        self.seed("Original answer")
        self.panel._pin_buttons["one"].clicked()
        self.send("session_stopped")
        self.send("session_started")
        self.send("question_detected", "new", text="New practice question")
        self.send("answer_delta", "new", text="New practice answer")
        self.send("answer_completed", "new")
        pump()
        self.assertEqual(set(self.panel._pin_buttons), {"new"})
        self.assertFalse(self.panel._pin_buttons["new"].get_active())
        self.assertNotIn("Original answer", text_of(self.panel.answer))
        self.assertIn("New practice question", text_of(self.panel.answer))
        self.assertIn("New practice answer", text_of(self.panel.answer))

    def test_appearance_preview_save_and_reduced_motion(self):
        config = self.path / "config.json"
        self.app.navigate("appearance")
        self.app.opacity_scale.set_value(72)
        self.app.font_size.set_value(20)
        self.app.reduced_motion.set_active(True)
        self.assertFalse(config.exists(), "preview must not write preferences")
        self.assertEqual(self.panel.opacity, 0.72)
        self.assertEqual(self.panel.font_size, 20)
        self.assertFalse(self.panel._motion_enabled)
        self.assertEqual(self.panel.answer_stack.get_transition_duration(), 0)
        self.assertEqual(self.app.workspace_stack.get_transition_duration(), 0)
        self.panel.hide()
        self.panel.show()
        self.assertIsNone(self.panel._fade_tick)
        self.app.save_appearance()
        saved = json.loads(config.read_text())["desktop"]["appearance"]
        self.assertEqual(saved, dict(opacity=0.72, font_size=20, reduced_motion=True,
                                 cursor_blending=True, theme="light"))
        settings = Gtk.Settings.get_default()
        old = settings.get_property("gtk-enable-animations")
        try:
            settings.set_property("gtk-enable-animations", False)
            self.app.reduced_motion.set_active(False)
            self.assertFalse(self.panel._motion_enabled)
            self.assertEqual(self.app.workspace_stack.get_transition_duration(), 0)
        finally:
            settings.set_property("gtk-enable-animations", old)

    def test_cursor_blending_live_toggle_and_persistence(self):
        """Exercise both input-shape modes and the two synchronized controls."""
        if not self.panel.input_shape_supported:
            self.skipTest("cursor blending requires X11/XWayland input shapes")
        self.seed()
        self.app.navigate("appearance")
        self.assertTrue(self.panel.cursor_blending)
        self.assertTrue(self.app.cursor_blending_check.get_active())
        self.app.save_appearance()
        self.panel.passthrough_button.set_active(False)
        pump()
        self.assertFalse(self.panel.cursor_blending)
        self.app.opacity_scale.set_value(72)
        self.app.font_size.set_value(20)
        self.assertFalse(self.app.cursor_blending_check.get_active())
        self.assertTrue(self.panel._input_locked)
        self.assertTrue(self.panel.hide_button.get_sensitive())
        self.assertTrue(self.panel.pin_button.get_sensitive())
        self.assertTrue(self.panel.resize_handle.get_sensitive())
        self.panel.passthrough_button.set_active(True)
        pump()
        self.assertTrue(self.panel.cursor_blending)
        self.assertTrue(self.app.cursor_blending_check.get_active())
        saved = json.loads((self.path / "config.json").read_text())["desktop"]["appearance"]
        self.assertEqual(saved, dict(opacity=0.9, font_size=16,
                                 reduced_motion=False, cursor_blending=True, theme="light"))
        self.app.cursor_blending_check.set_active(False)
        pump()
        self.assertFalse(self.panel.cursor_blending)
        self.assertTrue(self.panel._input_locked)
        self.app.save_appearance()
        saved = json.loads((self.path / "config.json").read_text())
        self.assertFalse(saved["desktop"]["appearance"]["cursor_blending"])
        self.assertEqual(saved["desktop"]["appearance"]["opacity"], 0.72)
        self.assertEqual(saved["desktop"]["appearance"]["font_size"], 20)

    def test_comparison_table_and_provider_reported_usage(self):
        self.seed()
        self.panel.set_answer(
            "Question: Type vs interface?\nAnswer: Both describe object shapes.\n\n"
            "| Aspect | type | interface |\n| --- | --- | --- |\n"
            "| Union | Supported | Not a union alias |\n")
        pump(200)
        buffer = self.panel.answer.get_buffer()
        rendered = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        self.assertIn("│", rendered)
        self.assertIn("Union", rendered)
        self.assertNotIn("| --- |", rendered)
        for name in ("table_header", "table_row"):
            self.assertEqual(buffer.get_tag_table().lookup(name).get_property("wrap-mode"),
                             Gtk.WrapMode.NONE)
        self.assertEqual(self.panel.token_usage_label.get_text(), "Cache usage not reported")
        self.send("token_usage", "one", text="Tokens · input 1500 · cached 1024 · output 80")
        pump()
        self.assertIn("cached 1024", self.panel.token_usage_label.get_text())

    def test_audio_options_source_roles_are_explicit_not_voice_identity(self):
        findings = []

        def inspect_dialog():
            dialogs = [window for window in Gtk.Window.list_toplevels()
                       if window.get_title() == "Audio listening settings"]
            if not dialogs:
                return True
            dialog = dialogs[0]

            def widgets(widget):
                yield widget
                if isinstance(widget, Gtk.Container):
                    for child in widget.get_children():
                        yield from widgets(child)

            try:
                combos = [widget for widget in widgets(dialog) if isinstance(widget, Gtk.ComboBoxText)]
                role = next(widget for widget in combos if widget.get_active_id() == "interviewer")
                source = next(widget for widget in combos if widget.get_active_id() == "system")
                findings.append(role.get_active_id())
                source.set_active_id("microphone")
                findings.append(role.get_active_id())
                source.set_active_id("system")
                findings.append(role.get_active_id())
                role.set_active_id("unknown")
                findings.append(role.get_active_id())
            finally:
                dialog.response(Gtk.ResponseType.CANCEL)
            return False

        GLib.timeout_add(50, inspect_dialog)
        self.app.audio_options(None)
        self.assertEqual(findings, ["interviewer", "practice", "interviewer", "unknown"])
        self.assertEqual(self.app.audio_source, "system")
        self.assertIsNone(self.app.proc, "changing audio options must not open any audio source")

    def test_question_window_chooser_requires_explicit_choice_and_does_not_start(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        target = '[":1.99","/window/1"]'
        completed = []

        def choose():
            dialogs = [window for window in Gtk.Window.list_toplevels()
                       if window.get_title() == "Choose question window"]
            if not dialogs:
                return True
            dialog = dialogs[0]
            choices = next(widget for widget in dialog.get_content_area().get_children()
                           if isinstance(widget, Gtk.ComboBoxText))
            self.assertEqual(choices.get_active_id(), "automatic")
            choices.set_active_id("0")
            completed.append(True)
            dialog.response(Gtk.ResponseType.OK)
            return False

        with patch.object(controller.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps([{"id": target, "title": "Practice fixture"}]))):
            GLib.timeout_add(50, choose)
            self.app.choose_question_window()
            pump(500)
        self.assertEqual(completed, [True])
        self.assertEqual(self.app.question_window_target, target)
        self.assertIn("Practice fixture", self.app.question_window_hint.get_text())
        self.assertIsNone(self.app.proc)
        self.app.question_window_target = None
        self.app.question_window_title = ""

    def test_one_start_source_checkbox_and_empty_selection_gate(self):
        self.app.audio_check.set_active(True)
        self.assertTrue(self.app.start_button.get_sensitive())
        self.app.audio_check.set_active(False)
        self.app.screen_check.set_active(False)
        self.assertFalse(self.app.start_button.get_sensitive())
        self.app.screen_check.set_active(True)
        self.assertTrue(self.app.start_button.get_sensitive())
        self.app.screen_check.set_active(False)
        self.app.audio_check.set_active(True)
        self.assertTrue(self.app.start_button.get_sensitive())
        self.assertEqual(len([b for b in (self.app.start_button,) if b.get_label() == "Start"]), 1)
        self.assertFalse(hasattr(self.app, "listen_button"))

    def test_start_consent_preflight_and_panel_visibility(self):
        from unittest.mock import patch
        import source_preflight
        self.app.audio_check.set_active(True)
        self.app.screen_check.set_active(False)
        self.app.confirmation = lambda *_: False
        with patch.object(source_preflight, "check_sources") as check:
            self.app.start()
            check.assert_not_called()
            self.assertIsNone(self.app.proc)
        self.app.confirmation = lambda *_: True
        self.panel.hide()
        with patch.object(source_preflight, "check_sources", return_value=([], ["fixture readiness only"])):
            self.app.start()
            self.assertTrue(self.panel.window.get_visible())
            self.assertTrue(wait_for(lambda: self.app.proc is not None))
            original = self.app.proc
            self.app.start()
            self.assertIs(self.app.proc, original)
            self.app.stop()
            self.assertTrue(wait_for(lambda: self.app.proc is None))

    def test_panel_restart_after_stop_preserves_history_on_cancel_and_resets_on_start(self):
        from unittest.mock import patch
        import source_preflight
        self.seed()
        self.app.stop()
        history = self.app.live_state.history()
        self.panel.audio_toggle.set_active(True)
        self.panel.screen_toggle.set_active(False)
        self.assertTrue(self.app.audio_check.get_active())
        self.assertTrue(self.panel.start_button.get_sensitive())
        self.app.confirmation = lambda *_: False
        with patch.object(source_preflight, "check_sources") as check:
            self.panel.start_button.clicked()
            check.assert_not_called()
        self.assertEqual(self.app.live_state.history(), history)
        self.app.confirmation = lambda *_: True
        with patch.object(source_preflight, "check_sources", return_value=([], ["fixture only"])):
            self.panel.start_button.clicked()
            self.assertTrue(wait_for(lambda: self.app.proc is not None))
            self.assertFalse(self.panel.start_button.get_sensitive())
            self.assertFalse(self.panel.profile_select.get_sensitive())
            self.assertTrue(wait_for(lambda: "First synthetic answer" in self.panel.answer_text()))
            self.assertNotIn("two_sum", self.panel.answer_text())
            self.panel.stop_button.clicked()
            self.assertTrue(wait_for(lambda: self.app.proc is None))
        self.assertTrue(self.panel.start_button.get_sensitive())

    def test_panel_saved_provider_selection_and_model_are_persisted(self):
        controller.save_provider_profile("Cloud A", "openai-compatible", {"SOCKET_STREAM_MODEL": "model-a", "SOCKET_STREAM_API_KEY": "fixture-a"})
        controller.save_provider_profile("Codex B", "codex", {"SOCKET_STREAM_CODEX_MODEL": "model-b"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("Cloud A")
        self.assertEqual(self.app.profile_select.get_active_id(), "Cloud A")
        self.assertEqual(self.panel.model_entry.get_text(), "model-a")
        self.panel.model_entry.set_text("model-a2")
        self.panel.model_save_button.clicked()
        self.assertEqual(controller.load_provider_settings()["SOCKET_STREAM_MODEL"], "model-a2")
        self.panel.profile_select.set_active_id("Codex B")
        self.assertEqual(self.app.env["SOCKET_STREAM_API_KEY"], "")
        self.assertEqual(self.panel.model_entry.get_text(), "model-b")
        self.assertEqual(controller.load_provider_profiles()["profiles"]["Cloud A"]["settings"]["SOCKET_STREAM_API_KEY"], "fixture-a")

    def test_start_with_unsaved_model_never_persists_or_requests_capture(self):
        from unittest.mock import patch
        import source_preflight
        controller.save_provider_profile("Cloud", "openai-compatible", {"SOCKET_STREAM_MODEL": "saved-model"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("Cloud")
        before = controller.load_provider_settings()
        self.panel.audio_toggle.set_active(True)
        self.panel.model_entry.set_text("draft-model")
        confirmations = []
        self.app.confirmation = lambda *_: confirmations.append(True) or False
        with patch.object(source_preflight, "check_sources") as preflight:
            self.panel.start_button.clicked()
            preflight.assert_not_called()
        self.assertEqual(confirmations, [])
        self.assertEqual(controller.load_provider_settings(), before)
        self.assertEqual(self.app.env["SOCKET_STREAM_MODEL"], "saved-model")
        self.assertIn("Use model", self.panel.notice.get_text())
        self.assertIsNone(self.app.proc)

    def test_dark_light_themes_update_existing_settings_and_persist(self):
        self.app.reduced_motion.set_active(True)
        self.app.navigate("appearance")
        pump(350)
        for theme in ("dark", "light"):
            self.app.theme_select.set_active_id(theme)
            pump()
            self.assertEqual(self.panel.theme, theme)
            color = self.app.get_style_context().get_color(Gtk.StateFlags.NORMAL)
            self.assertGreater(color.red, 0.7) if theme == "dark" else self.assertLess(color.red, 0.3)
            artifact(self.app, "settings-" + theme)
            artifact(self.panel.window, "answer-" + theme)
        self.app.theme_select.set_active_id("dark")
        self.assertTrue(self.app.save_appearance())
        self.assertEqual(controller.load_appearance()["theme"], "dark")

    def test_model_catalog_late_result_cannot_replace_another_profile(self):
        from unittest.mock import patch
        import provider_catalog
        started, release = threading.Event(), threading.Event()
        controller.save_provider_profile("Cloud", "openai-compatible", {"SOCKET_STREAM_MODEL": "cloud-model"})
        controller.save_provider_profile("Codex", "codex", {"SOCKET_STREAM_CODEX_MODEL": "codex-model"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("Cloud")

        def fetch(*_args):
            started.set()
            release.wait(timeout=2)
            return [{"id": "stale-cloud-model"}]

        with patch.object(provider_catalog, "fetch_models", side_effect=fetch):
            self.panel.models_button.clicked()
            self.assertTrue(started.wait(timeout=1))
            self.panel.profile_select.set_active_id("Codex")
            release.set()
            self.assertTrue(wait_for(lambda: not self.app._panel_catalog_busy))
        self.assertEqual(self.panel.model_entry.get_text(), "codex-model")
        self.assertNotIn("stale-cloud-model", [row[0] for row in self.panel.model_combo.get_model()])

    def test_unsaved_provider_settings_cannot_overwrite_saved_profile_from_panel(self):
        controller.save_provider_profile("Cloud", "openai-compatible", {"SOCKET_STREAM_MODEL": "saved-model"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("Cloud")
        before = controller.load_provider_settings()
        self.app.env["SOCKET_STREAM_MODEL"] = "memory-only-model"
        self.app.sync_provider_label()
        self.assertEqual(self.panel.profile_select.get_active_id(), "")
        self.assertFalse(self.app.panel_model("new-model"))
        self.assertEqual(controller.load_provider_settings(), before)

    def test_provider_validation_failure_keeps_dialog_open_and_runtime_unchanged(self):
        controller.save_provider_profile("Cloud", "openai-compatible", {"SOCKET_STREAM_MODEL": "saved-model", "SOCKET_STREAM_BASE_URL": "http://127.0.0.1/v1"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("Cloud")
        before, saved, steps = dict(self.app.env), controller.load_provider_settings(), []

        def edit():
            dialogs = [d for d in Gtk.Window.list_toplevels() if d.get_title() == "AI provider settings"]
            if not dialogs:
                return True
            dialog = dialogs[0]
            entries, pending = {}, [dialog]
            while pending:
                widget = pending.pop()
                if isinstance(widget, Gtk.Entry):
                    entries[widget.get_accessible().get_name()] = widget
                if isinstance(widget, Gtk.Container):
                    pending.extend(widget.get_children())
            if not steps:
                entries["Cloud model name"].set_text("invalid-model-" + "x" * 140)
                dialog.response(Gtk.ResponseType.OK)
                steps.append("invalid")
                return True
            self.assertEqual(self.app.env, before)
            self.assertEqual(controller.load_provider_settings(), saved)
            dialog.response(Gtk.ResponseType.CANCEL)
            steps.append("cancelled")
            return False

        GLib.timeout_add(60, edit)
        self.app.settings(None)
        self.assertEqual(steps, ["invalid", "cancelled"])
        self.assertEqual(self.app.env, before)

    def test_profile_rename_preserves_unsaved_form_edits_without_switching_primary(self):
        controller.save_provider_profile("A", "openai-compatible", {"SOCKET_STREAM_MODEL": "model-a", "SOCKET_STREAM_API_KEY": "fixture-a"})
        controller.save_provider_profile("B", "codex", {"SOCKET_STREAM_CODEX_MODEL": "model-b"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("B")
        runtime = dict(self.app.env)
        renamed = []

        def edit():
            dialogs = [d for d in Gtk.Window.list_toplevels() if d.get_title() == "AI provider settings"]
            if not dialogs:
                return True
            dialog = dialogs[0]
            controls, pending = {}, [dialog]
            while pending:
                widget = pending.pop()
                if isinstance(widget, (Gtk.Entry, Gtk.ComboBoxText, Gtk.Button)):
                    controls[widget.get_accessible().get_name()] = widget
                if isinstance(widget, Gtk.Container):
                    pending.extend(widget.get_children())
            controls["Saved provider profiles"].set_active_id("A")
            controls["Profile name"].set_text("Renamed A")
            controls["API key"].set_text("unsaved-draft")
            controls["Rename"].clicked()
            self.assertEqual(controls["API key"].get_text(), "unsaved-draft")
            self.assertEqual(controls["Saved provider profiles"].get_active_id(), "Renamed A")
            renamed.append(True)
            dialog.response(Gtk.ResponseType.CANCEL)
            return False

        GLib.timeout_add(70, edit)
        self.app.settings(None)
        book = controller.load_provider_profiles()
        self.assertEqual(renamed, [True])
        self.assertEqual(book["active_profile"], "B")
        self.assertEqual(book["profiles"]["Renamed A"]["settings"]["SOCKET_STREAM_API_KEY"], "fixture-a")
        self.assertEqual(self.app.env, runtime)

    def test_use_and_test_commits_valid_profile_before_requesting_inference_consent(self):
        tested = []
        self.app.provider_test = lambda *_: tested.append(self.app.selected_provider())

        def edit():
            dialogs = [d for d in Gtk.Window.list_toplevels() if d.get_title() == "AI provider settings"]
            if not dialogs:
                return True
            dialog = dialogs[0]
            controls, pending = {}, [dialog]
            while pending:
                widget = pending.pop()
                if isinstance(widget, (Gtk.Entry, Gtk.ComboBoxText)):
                    controls[widget.get_accessible().get_name()] = widget
                if isinstance(widget, Gtk.Container):
                    pending.extend(widget.get_children())
            controls["Profile name"].set_text("Test Codex")
            controls["Profile provider"].set_active(2)
            controls["Codex preferred model"].set_text("")
            dialog.response(1)
            return False

        GLib.timeout_add(60, edit)
        self.app.settings(None)
        self.assertEqual(tested, ["codex"])
        self.assertEqual(controller.load_provider_profiles()["active_profile"], "Test Codex")
        self.assertIsNone(self.app.proc, "test hook must not capture or invoke a real provider")

    def test_provider_manager_saves_multiple_profiles_without_closing_and_new_draft_has_no_key(self):
        self.app.reduced_motion.set_active(True)
        self.app.theme_select.set_active_id("dark")
        def widgets(dialog):
            result, pending = {}, [dialog]
            while pending:
                widget = pending.pop()
                name = widget.get_accessible().get_name()
                if name not in result or not isinstance(widget, Gtk.Label):
                    result[name] = widget
                if isinstance(widget, Gtk.Container):
                    pending.extend(widget.get_children())
            return result

        steps = []
        def edit():
            dialogs = [d for d in Gtk.Window.list_toplevels() if d.get_title() == "AI provider settings"]
            if not dialogs:
                return True
            dialog = dialogs[0]
            controls = widgets(dialog)
            if not steps:
                artifact(dialog, "providers-dark")
                controls["Profile name"].set_text("Cloud One")
                controls["Profile provider"].set_active(3)
                controls["API base or full chat-completions URL"].set_text("http://127.0.0.1:9000/v1")
                controls["Cloud model name"].set_text("fixture-model")
                controls["API key"].set_text("fixture-secret")
                dialog.response(Gtk.ResponseType.APPLY)
                steps.append("first")
            else:
                controls["New profile"].clicked()
                self.assertEqual(controls["API key"].get_text(), "")
                controls["Profile name"].set_text("Codex Two")
                controls["Profile provider"].set_active(2)
                controls["Codex preferred model"].set_text("")
                dialog.response(Gtk.ResponseType.OK)
                steps.append("second")
                return False
            return True

        GLib.timeout_add(70, edit)
        self.app.settings(None)
        book = controller.load_provider_profiles()
        self.assertEqual(steps, ["first", "second"])
        self.assertEqual(set(book["profiles"]), {"Cloud One", "Codex Two"})
        self.assertEqual(book["profiles"]["Cloud One"]["settings"]["SOCKET_STREAM_API_KEY"], "fixture-secret")
        self.assertEqual(book["profiles"]["Codex Two"]["settings"]["SOCKET_STREAM_API_KEY"], "")
        self.assertIsNone(self.app.proc)

    def test_progress_and_details_show_http_failure_without_prompt(self):
        self.send("session_started")
        self.send("question_detected", "one", text="private fixture question")
        self.send("api_response", "one", status=503)
        self.send("error", "one", message="AI request rejected (HTTP 503)")
        self.assertIn("HTTP 503", self.panel.answer_label.get_tooltip_text())
        seen = []

        def close_details():
            for window in Gtk.Window.list_toplevels():
                if isinstance(window, Gtk.MessageDialog):
                    text = window.get_property("secondary-text")
                    seen.append(text)
                    window.response(Gtk.ResponseType.CLOSE)
                    return False
            return True

        GLib.timeout_add(50, close_details)
        self.panel.activity_button.clicked()
        self.assertEqual(len(seen), 1)
        self.assertIn("provider unavailable", seen[0])
        self.assertNotIn("private fixture question", seen[0])

    def test_live_flow_and_explicit_codex_selection(self):
        self.app.use_codex_button.clicked()
        self.assertEqual(self.app.selected_provider(), "codex")
        self.send("session_started")
        self.send("transcript_updated", text="Explain binary search")
        self.send("speech_status", text="Not sent · My answers mode")
        self.assertIn("Explain binary search", self.panel.flow_label.get_tooltip_text())
        self.assertNotIn("Explain binary search", self.panel.flow_label.get_text())
        self.assertIn("Not sent", self.panel.flow_label.get_text())
        self.send("question_detected", "one", text="Explain binary search")
        self.send("ai_input", "one", text="Binary search with current screen context")
        self.send("answer_started", "one")
        self.assertIn("AI input: Binary search with current screen context", self.panel.flow_label.get_tooltip_text())
        self.assertNotIn("Binary search with current screen context", self.panel.flow_label.get_text())
        self.assertIn("Waiting for AI", self.panel.flow_label.get_text())

    def test_answer_pause_continue_and_next_question_controls(self):
        self.send("session_started")
        self.send("question_detected", "one", text="First question")
        self.send("answer_delta", "one", text="First words")
        self.panel.answer_pause_button.clicked()
        self.assertEqual(self.panel.answer_pause_button.get_label(), "Continue answer")
        self.send("answer_delta", "one", text=" plus more")
        self.assertEqual(self.panel.answer_text(), "First words")
        self.assertIn("Display paused", self.panel.flow_label.get_text())
        self.panel.answer_pause_button.clicked()
        self.assertEqual(self.panel.answer_text(), "First words plus more")
        sent = []
        self.panel._on_next_question = lambda: sent.append("next-question") or True
        self.panel.answer_pause_button.clicked()
        self.panel.next_question_button.clicked()
        self.assertEqual(sent, ["next-question"])
        self.assertIsNone(self.panel._frozen_display)
        self.assertFalse(self.panel.next_question_button.get_sensitive())
        self.send("answer_cancelled", "one")
        self.send("answer_delta", "one", text="stale")
        self.assertNotIn("stale", self.panel.answer_text())
        self.send("question_detected", "two", text="Next question")
        self.send("answer_delta", "two", text="Next answer")
        self.assertEqual(self.panel.answer_text(), "Next answer")

    def test_named_profile_picker_restores_credentials_models_and_codex_choice(self):
        controller.save_provider_profile("Cloud A", "openai-compatible", {"SOCKET_STREAM_API_KEY": "fixture-A", "SOCKET_STREAM_MODEL": "model-A"})
        controller.save_provider_profile("Cloud B", "openai-compatible", {"SOCKET_STREAM_API_KEY": "fixture-B", "SOCKET_STREAM_MODEL": "model-B"}, "Cloud A")
        self.app.provider_book = controller.load_provider_profiles()
        self.app.fallback_profile = "Cloud A"
        self.app.refresh_profile_choices()
        self.app.profile_select.set_active_id("Cloud A")
        self.assertEqual(self.app.env["SOCKET_STREAM_API_KEY"], "fixture-A")
        self.assertEqual(self.app.env["SOCKET_STREAM_MODEL"], "model-A")
        self.assertEqual(self.app.fallback_profile, "")
        self.app.env["SOCKET_STREAM_CODEX_MODEL"] = "preferred-codex"
        self.app.use_codex()
        self.assertEqual(controller.load_provider_settings()["SOCKET_STREAM_CODEX_MODEL"], "preferred-codex")
        self.assertEqual(controller.load_provider_settings()["SOCKET_STREAM_PROVIDER"], "codex")
        self.assertEqual(len(controller.load_provider_profiles()["profiles"]), 3)

    def test_configure_saves_named_codex_model_and_opt_in_fallback(self):
        controller.save_provider_profile("Backup", "openai-compatible", {"SOCKET_STREAM_MODEL": "backup-model"})
        self.app.provider_book = controller.load_provider_profiles()

        def apply_settings():
            for dialog in Gtk.Window.list_toplevels():
                if isinstance(dialog, Gtk.Dialog) and dialog.get_title() == "AI provider settings":
                    widgets = {}
                    pending = [dialog]
                    while pending:
                        widget = pending.pop()
                        widgets[widget.get_accessible().get_name()] = widget
                        if isinstance(widget, Gtk.Container):
                            pending.extend(widget.get_children())
                    widgets["Profile name"].set_text("Saved Codex")
                    widgets["Profile provider"].set_active(2)
                    widgets["Codex preferred model"].set_text("chosen-model")
                    widgets["Enable fallback profile"].set_active(True)
                    widgets["Fallback profile"].set_active_id("Backup")
                    dialog.response(Gtk.ResponseType.OK)
                    return False
            return True

        GLib.timeout_add(50, apply_settings)
        self.app.settings(None)
        book = controller.load_provider_profiles()
        self.assertEqual(book["active_profile"], "Saved Codex")
        self.assertEqual(book["fallback_profile"], "Backup")
        self.assertEqual(book["profiles"]["Saved Codex"]["settings"]["SOCKET_STREAM_CODEX_MODEL"], "chosen-model")
        self.assertEqual(self.app.selected_provider(), "codex")

    def test_answer_remains_interactive_and_scroll_shortcuts_move_reader(self):
        self.send("session_started")
        self.send("question_detected", "one", text="Long answer")
        self.send("answer_delta", "one", text="\n".join(f"Answer line {i}" for i in range(300)))
        self.send("answer_completed", "one")
        self.panel.show()
        self.panel.set_cursor_blending(True)
        pump()
        self.assertIn(self.panel.answer_stack, self.panel._input_widget_list())
        adjustment = self.panel.answer_scroll.get_vadjustment()
        adjustment.set_value(0)
        self.assertTrue(Gtk.accel_groups_activate(self.panel.window, Gdk.KEY_Down,
                                                 Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK))
        self.assertGreater(adjustment.get_value(), 0)
        self.app._run_shortcut("scroll_answer_up")
        self.assertEqual(adjustment.get_value(), 0)
        self.panel.scroll_answer(10000)
        self.assertAlmostEqual(adjustment.get_value(), adjustment.get_upper() - adjustment.get_page_size())
        self.panel.scroll_answer(-10000)
        self.assertEqual(adjustment.get_value(), 0)

    def _long_scroll_answer(self):
        """Seed a long generated conversation and settle its GTK layout."""
        self.send("session_started")
        self.send("question_detected", "one", text="Long generated question")
        self.send("answer_delta", "one", text="\n".join(
            f"Answer line {i} " + "detail " * 8 for i in range(300)))
        self.send("answer_completed", "one")
        self.panel.show()
        pump(240)
        adjustment = self.panel.answer_scroll.get_vadjustment()
        for _ in range(20):
            upper = adjustment.get_upper()
            pump(60)
            if adjustment.get_upper() == upper and adjustment.get_page_size() > 0:
                break
        self.assertGreater(adjustment.get_upper(), adjustment.get_page_size() * 4,
                           "generated answer must overflow the visible page")
        return adjustment

    def test_scroll_shortcuts_both_directions_boundaries_and_focus(self):
        adjustment = self._long_scroll_answer()
        modifiers = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
        for action, display in (
            ("scroll_answer_up", "Ctrl+Alt+PageUp"),
            ("scroll_answer_down", "Ctrl+Alt+PageDown"),
            ("scroll_answer_top", "Ctrl+Alt+Home"),
            ("scroll_answer_bottom", "Ctrl+Alt+End"),
        ):
            self.assertEqual(self.app.shortcuts.accelerator_for(action).display(), display)

        def press(window, key):
            return Gtk.accel_groups_activate(window, key, modifiers)

        def bottom():
            return max(adjustment.get_lower(), adjustment.get_upper() - adjustment.get_page_size())

        # Unmodified Home/End/Page keys are never registered, so ordinary text
        # editing keeps them.
        for key in (Gdk.KEY_Home, Gdk.KEY_End, Gdk.KEY_Page_Up, Gdk.KEY_Page_Down):
            self.assertFalse(Gtk.accel_groups_activate(self.panel.window, key, Gdk.ModifierType(0)))
            self.assertFalse(Gtk.accel_groups_activate(self.app, key, Gdk.ModifierType(0)))

        # The panel is non-activating by default; it accepts keyboard focus
        # only after an explicit click on the prompt or selectable answer.
        self.assertFalse(self.panel.window.get_accept_focus())
        self.panel.permit_prompt_focus()
        self.assertTrue(self.panel.window.get_accept_focus())
        self.panel.restore_nonactivating()
        self.assertFalse(self.panel.window.get_accept_focus())

        # Top boundary: Page Up is consumed but never moves above the start.
        adjustment.set_value(0)
        pump()
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Up))
        self.assertEqual(adjustment.get_value(), 0)
        self.assertTrue(press(self.app, Gdk.KEY_Page_Up))
        self.assertEqual(adjustment.get_value(), 0)

        # Page Down from the top moves one readable page (80% of the viewport).
        page = adjustment.get_page_size()
        step = max(40.0, page * 0.8)
        self.assertGreater(page, 100)
        before = adjustment.get_value()
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Down))
        after = adjustment.get_value()
        self.assertAlmostEqual(after, step, delta=1)
        print(f"Ctrl+Alt+PageDown: {before:.1f} -> {after:.1f} (page {page:.1f}, step {step:.1f})")
        self.assertEqual(self.panel._model.state.display_snapshot()["request_id"], "one",
                         "scrolling must not change the selected answer")
        self.assertFalse(self.panel._model.state.display_snapshot()["pinned"])

        # Home and End jump to the real scroll bounds, not an approximation.
        self.assertTrue(press(self.panel.window, Gdk.KEY_End))
        self.assertAlmostEqual(adjustment.get_value(), bottom(), delta=1)
        self.assertTrue(press(self.panel.window, Gdk.KEY_End))
        self.assertAlmostEqual(adjustment.get_value(), bottom(), delta=1)
        self.assertTrue(press(self.panel.window, Gdk.KEY_Home))
        self.assertEqual(adjustment.get_value(), adjustment.get_lower())
        self.assertTrue(press(self.panel.window, Gdk.KEY_Home))
        self.assertEqual(adjustment.get_value(), adjustment.get_lower())

        # Bottom boundary: the last page stops exactly at upper - page_size and
        # further Page Down presses are consumed without overscrolling.
        presses = 0
        while adjustment.get_value() < bottom() - 0.5 and presses < 500:
            self.assertTrue(press(self.app if presses % 2 else self.panel.window, Gdk.KEY_Page_Down))
            presses += 1
        self.assertAlmostEqual(adjustment.get_value(), bottom(), delta=1)
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Down))
        self.assertAlmostEqual(adjustment.get_value(), bottom(), delta=1)

        # Page Up from the bottom moves back one page and reaches the top
        # exactly: report both directions with real adjustment values.
        top = adjustment.get_value()
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Up))
        moved = adjustment.get_value()
        self.assertAlmostEqual(moved, max(0, bottom() - step), delta=1)
        print(f"Ctrl+Alt+PageUp: {top:.1f} -> {moved:.1f}")
        presses = 0
        while adjustment.get_value() > 0.5 and presses < 500:
            self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Up))
            presses += 1
        self.assertEqual(adjustment.get_value(), 0)
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Up))
        self.assertEqual(adjustment.get_value(), 0)

        # Focus inside the answer view or the prompt entry still scrolls the
        # reader, and typed prompt text is not disturbed. Explicit focus is
        # permitted first because the overlay is non-activating by default.
        self.panel.permit_focus()
        self.assertTrue(wait_for(lambda: self.panel.window.is_active(), timeout=1200))
        self.panel.answer.grab_focus()
        self.assertTrue(wait_for(self.panel.answer.has_focus, timeout=1200))
        adjustment.set_value(0)
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Down))
        self.assertGreater(adjustment.get_value(), 0)
        self.panel.prompt_entry.set_text("draft question")
        self.panel.prompt_entry.grab_focus()
        self.assertTrue(wait_for(self.panel.prompt_entry.has_focus, timeout=1200))
        adjustment.set_value(0)
        self.assertTrue(press(self.panel.window, Gdk.KEY_Page_Down))
        self.assertGreater(adjustment.get_value(), 0)
        self.assertEqual(self.panel.prompt_entry.get_text(), "draft question")

        # Disabling shortcuts removes both windows' accelerators.
        self.app._install_shortcuts(controller.parse_bindings({}), False)
        self.assertFalse(press(self.panel.window, Gdk.KEY_Page_Down))
        self.assertFalse(press(self.app, Gdk.KEY_Page_Down))

        # Rebinding applies immediately and retires the old page keys.
        self.app._install_shortcuts(controller.parse_bindings({
            "scroll_answer_up": "ctrl+alt+f7",
            "scroll_answer_down": "ctrl+alt+f8",
        }), True)
        adjustment.set_value(0)
        self.assertFalse(press(self.panel.window, Gdk.KEY_Page_Down))
        self.assertTrue(Gtk.accel_groups_activate(self.panel.window, Gdk.KEY_F8, modifiers))
        self.assertGreater(adjustment.get_value(), 0)
        moved = adjustment.get_value()
        self.assertTrue(Gtk.accel_groups_activate(self.app, Gdk.KEY_F7, modifiers))
        self.assertLess(adjustment.get_value(), moved)
        self.app._install_shortcuts(controller.parse_bindings({}), True)

    def test_capture_shortcut_equals_button_and_home_never_captures(self):
        """Ctrl+Alt+C runs the existing Capture action exactly once; Home does not."""
        adjustment = self._long_scroll_answer()
        modifiers = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
        self.assertEqual(self.app.shortcuts.accelerator_for("capture_screen").display(),
                         "Ctrl+Alt+C")
        self.assertEqual(self.app.shortcuts.accelerator_for("copy_answer").display(),
                         "Ctrl+Alt+Shift+C")
        self.assertEqual(self.app.floating.capture_button.get_label(), "Capture")
        self.assertIn("Ctrl+Alt+C", self.panel.capture_button.get_tooltip_text())
        self.assertIsNone(self.app.proc, "capture shortcut must not start a session")

        # Standalone capture uses the same consent prompt and one-shot CLI as
        # the button; nothing is launched without confirmation.
        asks = []
        self.app.confirmation = lambda *_: True
        self.app.run_cli = lambda args: asks.append(list(args)) or True
        self.sequence = 0
        self.assertFalse(self.app._stdin_live)
        self.assertTrue(Gtk.accel_groups_activate(self.panel.window, Gdk.KEY_c, modifiers))
        self.assertEqual(len(asks), 1, f"Ctrl+Alt+C capture count {len(asks)}")
        self.assertEqual(asks[0][0], "ask")
        self.assertIn("--read-screen", asks[0])
        self.assertIn("--authorized", asks[0])

        # The button performs the same single action.
        self.panel.capture_button.clicked()
        self.assertEqual(len(asks), 2)
        self.assertEqual(asks[1][0], "ask")
        self.assertIn("--read-screen", asks[1])

        # Home scrolls to the top and never captures (the older Home=Capture
        # proposal is gone).
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        pump()
        self.assertTrue(Gtk.accel_groups_activate(self.panel.window, Gdk.KEY_Home, modifiers))
        self.assertEqual(adjustment.get_value(), adjustment.get_lower())
        self.assertEqual(len(asks), 2, "Ctrl+Alt+Home must not capture")
        self.assertTrue(Gtk.accel_groups_activate(self.panel.window, Gdk.KEY_End, modifiers))
        self.assertAlmostEqual(
            adjustment.get_value(),
            adjustment.get_upper() - adjustment.get_page_size(), delta=1)
        self.assertEqual(len(asks), 2, "Ctrl+Alt+End must not capture")

        # Declining consent still performs no capture.
        self.app.confirmation = lambda *_: False
        self.assertTrue(Gtk.accel_groups_activate(self.panel.window, Gdk.KEY_c, modifiers))
        self.assertEqual(len(asks), 2, "declined capture must not launch the CLI")

        # Inside a live session the same action writes one read-screen control
        # line and still starts nothing.
        lines = []

        class _Stdin:
            def write(self, text):
                lines.append(text)

            def flush(self):
                pass

        class _Live:
            stdin = _Stdin()

            @staticmethod
            def poll():
                return None

        self.app.proc = _Live()
        self.app._stdin_live = True
        try:
            self.assertTrue(Gtk.accel_groups_activate(self.app, Gdk.KEY_c, modifiers))
            self.assertEqual(lines, ["read-screen\n"])
            self.assertEqual(len(asks), 2)
        finally:
            self.app.proc = None
            self.app._stdin_live = False
        self.app._install_shortcuts(controller.parse_bindings({}), True)
        self.assertEqual(self.app.shortcuts.accelerator_for("capture_screen").display(),
                         "Ctrl+Alt+C")

    def test_pending_stream_restore_never_undoes_keyboard_scroll(self):
        adjustment = self._long_scroll_answer()
        adjustment.set_value(max(adjustment.get_lower(),
                                 adjustment.get_upper() - adjustment.get_page_size()))
        pump()
        self.panel._flush_answer()
        self.panel.scroll_answer(-1)
        moved = adjustment.get_value()
        self.assertLess(moved, adjustment.get_upper() - adjustment.get_page_size())
        pump()
        self.assertAlmostEqual(adjustment.get_value(), moved, delta=1,
                               msg="a pending stream restore must not undo Ctrl+Alt+Up")
        # The wheel path uses the same reader-moved marker.
        epoch = self.panel._scroll_epoch
        self.panel._on_answer_scroll(self.panel.answer_scroll, None)
        self.assertEqual(self.panel._scroll_epoch, epoch + 1)
        self.panel._flush_answer()
        self.panel._on_answer_scroll(self.panel.answer_scroll, None)
        adjustment.set_value(max(adjustment.get_lower(), moved - 40))
        expected = adjustment.get_value()
        pump()
        self.assertAlmostEqual(adjustment.get_value(), expected, delta=1)

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_KEY_CHECKS") == "1",
                         "opt-in synthetic X11 key checks")
    def test_scroll_shortcuts_receive_real_key_events(self):
        """The five answer chords arrive as real X11 key events.

        Ctrl+Alt+PageUp/PageDown scroll one page, Ctrl+Alt+Home/End jump to the
        real bounds and Ctrl+Alt+C runs the existing Capture action. The plain
        Home/Page keys stay with ordinary text editing.
        """
        if os.environ.get("SOCKET_STREAM_GTK_UINPUT_FD"):
            self.skipTest("XTest focus path; uinput needs a compositor click")
        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11
        from gtk_input import DesktopInput

        adjustment = self._long_scroll_answer()
        asks = []
        self.app.confirmation = lambda *_: True
        self.app.run_cli = lambda args: asks.append(list(args)) or True
        screen = self.app.get_screen()
        device = DesktopInput(screen.get_width(), screen.get_height())
        try:
            def chord(key):
                for name, pressed in (("ctrl", True), ("alt", True), (key, True),
                                      (key, False), ("alt", False), ("ctrl", False)):
                    device.key(name, pressed)
                    pump(40)
                pump(120)

            def focus(window, toplevel):
                server_time = GdkX11.x11_get_server_time(window.get_window())
                window.get_window().focus(server_time)
                pump()
                self.assertTrue(wait_for(toplevel.has_toplevel_focus, timeout=1200),
                                "test window did not receive X11 focus")

            def bottom():
                return max(adjustment.get_lower(),
                           adjustment.get_upper() - adjustment.get_page_size())

            # The panel is non-activating until an explicit user gesture.
            self.panel.permit_focus()
            focus(self.panel.window, self.panel.window)
            adjustment.set_value(0)
            starts = []
            chord("pagedown")
            first = adjustment.get_value()
            self.assertGreater(first, 0, "Ctrl+Alt+PageDown did not scroll the focused panel")
            chord("pagedown")
            second = adjustment.get_value()
            self.assertGreater(second, first, "second Ctrl+Alt+PageDown did not advance")
            chord("pageup")
            back = adjustment.get_value()
            self.assertAlmostEqual(back, first, delta=2,
                                   msg="Ctrl+Alt+PageUp did not restore the focused panel position")
            print(f"real keys page down: 0 -> {first:.1f} -> {second:.1f}; "
                  f"page up -> {back:.1f}", flush=True)

            chord("end")
            self.assertAlmostEqual(adjustment.get_value(), bottom(), delta=1,
                                   msg="Ctrl+Alt+End did not reach the real bottom")
            chord("home")
            self.assertEqual(adjustment.get_value(), adjustment.get_lower(),
                             "Ctrl+Alt+Home did not reach the real top")
            self.assertEqual(asks, [], "Home/End/Page keys must never capture")
            print(f"real keys End -> {bottom():.1f}; Home -> {adjustment.get_value():.1f}", flush=True)

            chord("c")
            self.assertEqual(len(asks), 1, f"Ctrl+Alt+C capture count {len(asks)}")
            self.assertIn("--read-screen", asks[0])
            print(f"real keys Ctrl+Alt+C: {len(asks)} capture request", flush=True)
            self.panel.restore_nonactivating()

            # The control window carries the same five accelerators.
            server_time = GdkX11.x11_get_server_time(self.app.get_window())
            self.app.present_with_time(server_time)
            focus(self.app, self.app)
            adjustment.set_value(0)
            chord("pagedown")
            self.assertGreater(adjustment.get_value(), 0,
                               "Ctrl+Alt+PageDown did not scroll from the control window")
            chord("pageup")
            self.assertEqual(adjustment.get_value(), 0)
            chord("end")
            self.assertAlmostEqual(adjustment.get_value(), bottom(), delta=1)
            chord("home")
            self.assertEqual(adjustment.get_value(), 0)
            chord("c")
            self.assertEqual(len(asks), 2, "second capture shortcut must run one action")
            self.assertEqual(starts, [])
        finally:
            device.close()

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_KEY_CHECKS") == "1",
                         "opt-in synthetic X11 key checks")
    def test_x11_forwarded_scroll_action_while_browser_is_foreground(self):
        """The `hotkeys print` scroll command works with another app focused.

        Mirrors the generated sxhkd command: activate the control window, send
        the resolved scroll key, then optionally restore the previous window.
        Skips unless an EWMH window manager and xdotool are available.
        """
        if os.environ.get("SOCKET_STREAM_GTK_UINPUT_FD"):
            self.skipTest("XTest/EWMH path only")
        if not shutil.which("xdotool"):
            self.skipTest("xdotool is required")
        if subprocess.run(["xdotool", "getactivewindow"], capture_output=True).returncode != 0:
            self.skipTest("needs an EWMH window manager")

        adjustment = self._long_scroll_answer()
        chrome = Gtk.Window(title="Google Chrome")
        chrome.set_default_size(700, 500)
        chrome.show_all()
        pump()
        chrome_id = str(chrome.get_window().get_xid())

        def run(*args):
            return subprocess.run(["xdotool", *args], check=True, capture_output=True,
                                  text=True, timeout=10).stdout.strip()

        def active():
            return run("getactivewindow")

        try:
            run("windowactivate", "--sync", chrome_id)
            pump(150)
            self.assertEqual(active(), chrome_id)
            adjustment.set_value(0)
            # Exact command shape emitted by `socket_stream hotkeys print`.
            run("search", "--limit", "1", "--name",
                "^SocketStream — [A-Za-z][A-Za-z]*$",
                "windowactivate", "--sync", "key", "--clearmodifiers", "ctrl+alt+Down")
            pump(250)
            down = adjustment.get_value()
            self.assertGreater(down, 0, "forwarded Ctrl+Alt+Down did not scroll the answer")
            self.assertNotEqual(active(), chrome_id,
                                "the forwarded key path activates the control window")
            run("windowactivate", "--sync", chrome_id)
            pump(150)
            self.assertEqual(active(), chrome_id, "previous window could be restored")
            self.assertAlmostEqual(adjustment.get_value(), down, delta=1,
                                   msg="restoring the browser must not undo the scroll")
        finally:
            chrome.destroy()

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_WHEEL_CHECKS") == "1", "opt-in X11 wheel injection")
    def test_mouse_wheel_reaches_answer_with_cursor_blending(self):
        if not shutil.which("xdotool"):
            self.skipTest("xdotool is required")
        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11
        self.send("session_started")
        self.send("question_detected", "one", text="Scrollable answer")
        self.send("answer_delta", "one", text="\n".join(f"Line {i}" for i in range(300)))
        self.send("answer_completed", "one")
        self.panel.show()
        self.panel.set_cursor_blending(True)
        pump()
        adjustment = self.panel.answer_scroll.get_vadjustment()
        adjustment.set_value(0)
        x, y = self.panel.answer_scroll.translate_coordinates(self.panel.window, 30, 30)
        xid = GdkX11.X11Window.get_xid(self.panel.window.get_window())
        subprocess.run(["xdotool", "mousemove", "--window", str(xid), str(x), str(y),
                        "click", "--repeat", "3", "--delay", "60", "5"], check=True)
        pump()
        self.assertGreater(adjustment.get_value(), 0, "mouse wheel must reach the answer, not the underlying app")

    def test_cursor_blending_applied_xshape_region(self):
        """Read back ShapeInput (coverage is X11 region, not compositor clicks)."""
        if not self.panel.input_shape_supported:
            self.skipTest("cursor blending requires X11/XWayland input shapes")
        gi.require_version("GdkX11", "3.0")
        from gi.repository import GdkX11
        self.seed()
        pump(250)
        self.assertIsInstance(self.panel.window.get_window(), GdkX11.X11Window)
        x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
        xext = ctypes.CDLL(ctypes.util.find_library("Xext"))
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.restype = ctypes.c_int
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        xext.XShapeGetRectangles.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                              ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                                              ctypes.POINTER(ctypes.c_int)]
        display = x11.XOpenDisplay(None)
        self.assertTrue(display)
        xid = self.panel.window.get_window().get_xid()
        try:
            class XRectangle(ctypes.Structure):
                _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                            ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]
            xext.XShapeGetRectangles.restype = ctypes.POINTER(XRectangle)
            def region():
                x11.XSync(display, 0)
                count, ordering = ctypes.c_int(), ctypes.c_int()
                ptr = xext.XShapeGetRectangles(display, xid, 2, ctypes.byref(count), ctypes.byref(ordering))
                try:
                    rects = ctypes.cast(ptr, ctypes.POINTER(XRectangle))
                    return [(r.x, r.y, r.width, r.height) for r in rects[:count.value]]
                finally:
                    if ptr:
                        x11.XFree(ptr)

            def contains(rects, point):
                x, y = point
                return any(rx <= x < rx + w and ry <= y < ry + h for rx, ry, w, h in rects)

            def center(widget):
                x, y = widget.translate_coordinates(self.panel.window, 0, 0)
                alloc = widget.get_allocation()
                return (x + alloc.width // 2, y + alloc.height // 2)

            controls = [self.panel.hide_button, self.panel.pin_button,
                        self.panel.resize_handle, self.panel.passthrough_button]
            points = [center(widget) for widget in controls]
            answer_background = center(self.panel.answer_scroll)
            self.panel.window.get_window().get_display().sync()
            initial = region()
            self.assertTrue(initial, "initial mapped ShapeInput region missing")
            self.assertFalse(contains(initial, background := (1, 1)),
                             "initial ON mode includes panel corner")
            self.assertTrue(contains(initial, answer_background),
                            "initial ON mode must accept answer scrolling")
            for point in points:
                self.assertTrue(contains(initial, point), f"initial ON mode excluded control point {point}")
            # Force both signal transitions so the X server has received the
            # shape request after realization (the default may already be ON).
            self.panel.passthrough_button.set_active(False)
            pump(120)
            self.panel.passthrough_button.set_active(True)
            pump(120)
            self.panel.window.get_window().get_display().sync()
            on = region()
            self.assertTrue(on, "ShapeInput region was not applied in ON mode")
            self.assertFalse(contains(on, background), "ON mode includes panel corner")
            self.assertTrue(contains(on, answer_background), "ON mode excludes answer scrolling")
            for point in points:
                self.assertTrue(contains(on, point), f"ON mode excluded control point {point}")
            self.panel.passthrough_button.set_active(False)
            pump(120)
            self.panel.window.get_window().get_display().sync()
            off = region()
            self.assertTrue(contains(off, background), "OFF mode excludes panel background")
            self.assertTrue(contains(off, answer_background), "OFF mode excludes answer selection area")
            for point in points:
                self.assertTrue(contains(off, point), f"OFF mode excluded control point {point}")
            print(f"XShape ShapeInput readback: ON={len(on)} rectangles, OFF={len(off)} rectangles", flush=True)
        finally:
            x11.XCloseDisplay(display)

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_POINTER_CHECKS") == "1", "opt-in physical input checks")
    def test_real_physical_prompt_typing_and_activate(self):
        """Verify prompt focus and entry activation through the uinput device."""
        from gtk_input import DesktopInput
        received = []
        self.app.on_ask = received.append
        self.panel._on_ask = received.append
        pump()
        self.assertTrue(self.panel.cursor_blending, "default ON must keep the prompt usable")
        x, y = self.panel.prompt_entry.translate_coordinates(self.panel.window, 0, 0)
        alloc = self.panel.prompt_entry.get_allocation()
        origin = self.panel.window.get_window().get_origin()[1:]
        device = DesktopInput(self.app.get_screen().get_width(), self.app.get_screen().get_height())
        try:
            device.move(origin[0] + x + alloc.width // 2, origin[1] + y + alloc.height // 2)
            pump(100)
            device.button(True)
            pump(80)
            device.button(False)
            self.assertTrue(wait_for(lambda: self.panel.window.is_active(), timeout=1200),
                            "prompt click did not activate the panel toplevel")
            self.assertTrue(self.panel.prompt_entry.has_focus(), "prompt did not receive physical click focus")
            for _ in range(2):
                device.key("a", True)
                device.key("a", False)
                pump(40)
            device.key("enter", True)
            device.key("enter", False)
            self.assertTrue(wait_for(lambda: received == ["aa"], timeout=1200),
                            f"physical prompt activation produced {received!r}")
            self.assertEqual(self.panel.prompt_entry.get_text(), "")
        finally:
            device.close()

    def test_long_stream_preserves_reader_scroll_and_code_horizontal_access(self):
        self.seed("A long explanation. " * 600)
        adjustment = self.panel.answer_scroll.get_vadjustment()
        adjustment.set_value(200)
        pump()
        self.panel.append_answer(" More explanation." * 200)
        pump()
        self.assertAlmostEqual(adjustment.get_value(), 200, delta=2)
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        self.panel.append_answer("\n\nOne more paragraph. " * 20)
        pump()
        self.assertAlmostEqual(adjustment.get_value(), adjustment.get_upper() - adjustment.get_page_size(), delta=2)
        self.panel.set_answer("```python\nlong_variable = " + repr("x" * 150) + "\n```")
        pump()
        horizontal = self.panel.answer_scroll.get_hadjustment()
        self.assertGreater(horizontal.get_upper(), horizontal.get_page_size())
        self.assertIn("x" * 150, text_of(self.panel.answer))

    def test_shortcut_recording_conflicts_save_reset_and_dispatch(self):
        self.seed()
        self.app.navigate("shortcuts")
        self.app.record_shortcut("pin_question")
        modifiers = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
        self.assertFalse(Gtk.accel_groups_activate(self.app, Gdk.KEY_q, modifiers))
        self.assertFalse(self.app._exiting, "recording Quit must not execute it")
        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.keyval, event.state, event.hardware_keycode, event.group = Gdk.KEY_q, modifiers, 0, 0
        entry = self.app.shortcut_entries["pin_question"]
        self.assertTrue(self.app.record_shortcut_key(entry, event, "pin_question"))
        self.app.save_shortcuts()
        self.assertFalse((self.path / "config.json").exists(), "duplicate must not be saved")
        self.assertIn("Could not save", self.app.shortcut_message.get_text())
        entry.set_text("Ctrl+Alt+F8")
        self.app.save_shortcuts()
        self.app.navigate("session")
        self.app.set_focus(None)
        self.assertTrue(Gtk.accel_groups_activate(self.app, Gdk.KEY_F8, modifiers))
        self.assertTrue(self.app.live_state.display_snapshot()["pinned"])
        self.app.reset_shortcuts()
        self.assertEqual(self.app.shortcuts.accelerator_for("pin_question").key, "f8")
        self.app.save_shortcuts()
        self.assertEqual(self.app.shortcuts.accelerator_for("pin_question").key, "b")
        self.app.shortcut_enabled.set_active(False)
        self.app.save_shortcuts()
        self.assertFalse(Gtk.accel_groups_activate(self.app, Gdk.KEY_b, modifiers))

    def test_owned_live_process_pause_stop_and_new_state(self):
        self.assertTrue(self.app.run_cli(["observe-live"]))
        self.assertTrue(wait_for(lambda: self.app.live_state.snapshot()["status"] == "ready"))
        old = self.app.live_state
        old_process = self.app.proc
        self.assertIs(old, self.panel._model.state)
        self.panel.pin_question()
        self.app.toggle_pause()
        self.app.toggle_pause()
        self.assertTrue(wait_for(lambda: old.snapshot()["status"] == "paused"))
        self.assertEqual(self.app.control_pause_button.get_label(), "Resume")
        self.app.toggle_pause()
        self.assertTrue(wait_for(lambda: old.snapshot()["request_id"] == "two"))
        self.assertEqual(self.panel.answer_text(), "First synthetic answer")
        self.app.stop()
        self.assertTrue(self.app._events_closed)
        self.assertTrue(wait_for(lambda: self.app.proc is None))
        self.assertTrue(old_process.stdin.closed)
        self.assertTrue(old_process.stdout.closed)
        self.assertEqual(old.display_snapshot()["answer"], "First synthetic answer")
        self.assertNotIn("LATE", old.snapshot()["answer"])
        self.assertTrue(self.app.run_cli(["observe-live"]))
        self.assertIsNot(self.app.live_state, old)
        self.assertIs(self.app.live_state, self.panel._model.state)
        self.assertTrue(wait_for(lambda: self.app.live_state.snapshot()["status"] == "ready"))
        self.assertEqual(len(self.app.live_state.history()), 1)
        self.app.on_exit()
        self.assertTrue(wait_for(lambda: getattr(self.panel, "_destroyed", False)))

    def test_stop_before_startup_and_finished_replay_keep_gate_closed(self):
        self.assertTrue(self.app.run_cli(["observe-live"]))
        state = self.app.live_state
        self.app.stop()
        self.assertEqual(state.snapshot()["status"], "stopped")
        self.assertTrue(wait_for(lambda: self.app.proc is None))
        self.assertEqual(state.history(), [])
        self.assertTrue(self.app.run_cli(["replay-events"]))
        self.assertTrue(wait_for(lambda: self.app.proc is None))
        self.assertEqual(self.app.live_state.display_snapshot()["answer"], "First synthetic answer")
        self.assertEqual(self.app.live_state.display_snapshot()["status"], "ready")
        self.assertEqual(self.app.live_state.snapshot()["status"], "stopped")

    def test_capture_setup_completion_after_exit_does_not_touch_widgets(self):
        started, release = threading.Event(), threading.Event()

        def install():
            started.set()
            if not release.wait(3):
                raise RuntimeError("synthetic setup was not released")
            return SimpleNamespace()

        self.app.capture_exclusion = SimpleNamespace(install=install, note=lambda: "")
        self.app._run_capture_action("install")
        try:
            self.assertTrue(wait_for(started.is_set))
            self.app.on_exit()
            self.assertTrue(wait_for(lambda: getattr(self.panel, "_destroyed", False)))
            self.app.refresh_capture_status = lambda: self.fail("late setup completion touched the closed UI")
        finally:
            release.set()
        self.assertTrue(wait_for(lambda: not self.app.capture_busy))


if __name__ == "__main__":
    print(f"GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()} · {Gdk.Display.get_default().get_name()}", flush=True)
    unittest.main(verbosity=2)
