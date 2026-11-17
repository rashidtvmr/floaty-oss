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
from gi.repository import Gdk, GLib, Gtk, Pango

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


def feed_widgets(reader, kind):
    """Every descendant of the native conversation feed of a given GTK type."""
    found, pending = [], [reader.content]
    while pending:
        widget = pending.pop()
        if isinstance(widget, kind):
            found.append(widget)
        if isinstance(widget, Gtk.Container):
            pending.extend(widget.get_children())
    return found


def feed_text(reader):
    """All readable text the feed currently shows, concatenated.

    Prose and code live in TextViews; pills, question labels and eyebrows are
    selectable Labels, so both kinds are gathered to represent the whole feed.
    """
    chunks = []
    for view in reader._text_views():
        buffer = view.get_buffer()
        chunks.append(buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True))
    for label in feed_widgets(reader, Gtk.Label):
        if label.get_selectable():
            chunks.append(label.get_text())
    return "\n".join(chunks)


def ancestor_of(widget, kind):
    """The nearest ancestor of ``widget`` of a given GTK type, if any."""
    parent = widget.get_parent()
    while parent is not None and not isinstance(parent, kind):
        parent = parent.get_parent()
    return parent


def feed_card_ids(reader):
    return list(reader.cards)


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

    def test_shared_pinned_pair_rendering_history_and_copy(self):
        self.seed()
        self.assertIs(self.app.live_state, self.panel._model.state)
        self.panel.pin_button.clicked()
        self.send("question_detected", "two", text="What is binary search?")
        self.send("answer_delta", "two", text="Second answer")
        self.send("transcript_updated", text="New speech while the first answer stays pinned")
        pump()
        # The feed retains every pair: the pinned Two Sum answer and the new
        # one are both visible, so pinning never hides earlier work.
        feed = feed_text(self.panel.conversation)
        self.assertIn("two_sum", feed)
        self.assertIn("Second answer", feed)
        self.assertNotIn("```", feed)
        self.assertNotIn("Question:", feed)
        self.assertEqual(self.panel.conversation.card_count(), 2)
        self.assertEqual(self.panel.question.get_text(), "How can you solve Two Sum in O(n) time?")
        self.assertEqual(self.panel.latest_button.get_label(), "1 new · Latest")
        self.assertEqual(len(self.app.session_questions.get_children()), 2)
        self.assertEqual(len(self.panel.history_list.get_children()), 2)
        self.assertEqual(self.app.live_state.snapshot()["answer"], "Second answer")
        self.assertIn("New speech", text_of(self.panel.transcript))
        artifact(self.panel.window, "answer-pinned-new-question")
        self.panel.history_button.set_active(True)
        pump()
        artifact(self.panel.window, "answer-history")
        self.panel.history_stack.set_visible_child_name("transcript")
        pump()
        artifact(self.panel.window, "answer-transcript")
        self.panel.history_button.set_active(False)
        copied = []
        self.panel._on_copy = copied.append
        self.panel.copy_button.clicked()
        self.assertIn("```python", copied[0])
        self.assertNotIn("Question:", copied[0])
        self.panel.latest_button.clicked()
        pump()
        # Following latest keeps the full timeline, not only the newest answer.
        self.assertIn("two_sum", feed_text(self.panel.conversation))
        self.assertIn("Second answer", feed_text(self.panel.conversation))
        self.panel.history_list.emit("row-activated", self.panel.history_list.get_row_at_index(1))
        pump()
        self.assertIn("two_sum", feed_text(self.panel.conversation))
        self.assertTrue(self.app.live_state.display_snapshot()["pinned"])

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
        self.send("session_started")
        self.send("question_detected", "one", text="Type vs interface?")
        self.send("answer_delta", "one", text=(
            "Both describe object shapes.\n\n"
            "| Aspect | type | interface |\n| --- | --- | --- |\n"
            "| Union | Supported | Not a union alias |\n"))
        self.send("answer_completed", "one")
        pump(200)
        # The table is a native grid of inert text views, never a raw pipe row.
        grids = feed_widgets(self.panel.conversation, Gtk.Grid)
        self.assertTrue(grids, "a Markdown table must become a native grid")
        grid = grids[0]
        self.assertIsNotNone(grid.get_child_at(0, 0))
        self.assertIsNotNone(grid.get_child_at(2, 1))
        rendered = feed_text(self.panel.conversation)
        self.assertIn("Aspect", rendered)
        self.assertIn("Union", rendered)
        self.assertIn("Supported", rendered)
        self.assertNotIn("| --- |", rendered)
        # Wide tables get their own horizontal pane instead of clipping. A
        # ScrolledWindow auto-inserts a Viewport around a non-scrollable child,
        # so the pane is the nearest ScrolledWindow ancestor.
        pane = ancestor_of(grid, Gtk.ScrolledWindow)
        self.assertIsInstance(pane, Gtk.ScrolledWindow)
        self.assertEqual(pane.get_policy()[0], Gtk.PolicyType.AUTOMATIC)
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

    def test_direct_start_gate_preflight_and_panel_visibility(self):
        """An explicit Start is the consent; no second confirmation dialog.

        The empty-source gate blocks capture and preserves retained history,
        and an explicit Start on a selected source runs the real preflight
        without ever showing a confirmation prompt.
        """
        from unittest.mock import patch
        import source_preflight
        self.seed()
        history = self.app.live_state.history()
        self.app.audio_check.set_active(False)
        self.app.screen_check.set_active(False)
        with patch.object(source_preflight, "check_sources") as check:
            self.app.start()
            check.assert_not_called()
            self.assertIsNone(self.app.proc)
        self.assertEqual(self.app.live_state.history(), history)
        self.app.audio_check.set_active(True)
        self.app.screen_check.set_active(False)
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

    def test_panel_restart_after_stop_preserves_history_until_explicit_start(self):
        """History survives stop and an inert Start; an explicit Start resets it."""
        from unittest.mock import patch
        import source_preflight
        self.seed()
        self.app.stop()
        history = self.app.live_state.history()
        # No source selected: the panel's Start is inert, so the retained feed
        # survives and no capture or preflight is requested.
        self.panel.audio_toggle.set_active(False)
        self.panel.screen_toggle.set_active(False)
        self.assertFalse(self.panel.start_button.get_sensitive())
        with patch.object(source_preflight, "check_sources") as check:
            self.panel.start_button.clicked()
            check.assert_not_called()
        self.assertEqual(self.app.live_state.history(), history)
        # Selecting a source and pressing Start is the explicit consent: a
        # fresh session begins and the previous feed is cleared.
        self.panel.audio_toggle.set_active(True)
        self.panel.screen_toggle.set_active(False)
        self.assertTrue(self.app.audio_check.get_active())
        self.assertTrue(self.panel.start_button.get_sensitive())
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

    def test_manual_recognized_send_uses_active_session_without_new_capture(self):
        import io
        pipe = io.StringIO()
        self.app.proc = SimpleNamespace(poll=lambda: None, stdin=pipe)
        self.app._stdin_live = True
        try:
            self.send("session_started")
            self.send("recognized_question", text="Explain binary search on sorted data.")
            self.assertTrue(self.panel.send_recognized_button.get_sensitive())
            self.panel.send_recognized_button.clicked()
            self.assertEqual(pipe.getvalue(), "recognized-question Explain binary search on sorted data.\n")
            self.assertFalse(self.panel.send_recognized_button.get_sensitive())
            self.assertFalse(self.app._starting)
        finally:
            self.app.proc = None
            self.app._stdin_live = False

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_NATIVE_E2E") == "1", "opt-in real CLI/GTK loopback integration")
    def test_real_cli_manual_send_buffered_context_stop_and_fresh_session(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest.mock import patch
        import source_preflight
        real_cli = self.old_cli
        self.assertTrue(real_cli.is_file(), "stage the current native CLI before running this integration")
        fixture = self.path / "native-live-fixture"
        worker = fixture / "target/native-helpers/moonshine/socket_stream_moonshine/socket_stream_moonshine"
        worker.parent.mkdir(parents=True)
        commands = fixture / "speech.jsonl"
        commands.write_text("")
        worker.write_text(f'''#!/usr/bin/python3
import json,pathlib,time
commands=pathlib.Path({str(commands)!r})
print(json.dumps({{"type":"ready","text":""}}),flush=True)
seen=0
while True:
    lines=commands.read_text().splitlines()
    for line in lines[seen:]:print(line,flush=True)
    seen=len(lines)
    time.sleep(0.02)
''')
        worker.chmod(0o700)
        fake_bin = fixture / "bin"
        fake_bin.mkdir()
        ffmpeg = fake_bin / "ffmpeg"
        ffmpeg.write_text("#!/usr/bin/python3\nimport time\ntime.sleep(120)\n")
        ffmpeg.chmod(0o700)
        posts = []
        replies = ("Binary search halves a sorted interval.", "Sorted input lets each comparison eliminate half.", "Fresh session fixture answer.")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, value):
                payload = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self.respond({"data": [{"id": "fixture-model"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                posts.append(body)
                self.respond({"choices": [{"message": {"content": replies[min(len(posts)-1, 2)]}}]})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original_root, original_cli, original_path = controller.ROOT, controller.CLI, os.environ.get("PATH", "")
        try:
            controller.ROOT, controller.CLI = fixture, real_cli
            os.environ["PATH"] = str(fake_bin) + os.pathsep + original_path
            controller.save_provider_profile("Native E2E", "openai-compatible", {
                "SOCKET_STREAM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "SOCKET_STREAM_MODEL": "fixture-model", "SOCKET_STREAM_BUFFERED_ANSWERS": "1"})
            self.app.provider_book = controller.load_provider_profiles()
            self.app.refresh_profile_choices()
            self.panel.profile_select.set_active_id("Native E2E")
            self.app.audio_source, self.app.audio_device, self.app.speaker_role = "system", "fixture.monitor", "unknown"
            self.app.audio_check.set_active(True)
            self.app.screen_check.set_active(False)
            # This loopback returns legacy Markdown, not structured batches, so
            # the explicit grouping opt-in must be off for the legacy pipeline.
            self.app.conversation_check.set_active(False)
            with patch.object(source_preflight, "check_sources", return_value=([], ["isolated native fixture"])):
                self.panel.start_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is not None and self.app.live_state.snapshot()["status"] == "observing", timeout=6000))
                commands.write_text(json.dumps({"type": "final", "text": "Explain binary search on a sorted array."}) + "\n")
                self.assertTrue(wait_for(lambda: self.panel.send_recognized_button.get_sensitive(), timeout=6000))
                pump(1200)
                self.assertEqual(posts, [], "mixed/manual mode must not invoke AI before manual Send")
                self.panel.send_recognized_button.clicked()
                self.assertTrue(wait_for(lambda: replies[0] in self.panel.answer_text() and self.app.live_state.snapshot()["status"] == "ready", timeout=10000))
                self.panel.prompt_entry.set_text("Why does it require sorted input?")
                self.panel.ask_button.clicked()
                self.assertTrue(wait_for(lambda: replies[1] in self.panel.answer_text() and self.app.live_state.snapshot()["status"] == "ready", timeout=10000))
                self.assertEqual(len(posts), 2)
                prompt = posts[1]["messages"][-1]["content"]
                self.assertIn("Earlier question: Explain binary search", prompt)
                self.assertIn("Earlier answer: " + replies[0], prompt)
                self.assertIn("Why does it require sorted input?", prompt)
                self.assertTrue(all(body["stream"] is False for body in posts))
                self.panel.stop_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is None, timeout=6000))
                commands.write_text("")
                self.panel.start_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is not None and self.app.live_state.snapshot()["status"] == "observing", timeout=6000))
                self.assertFalse(self.app.live_state.snapshot()["recognized_question"])
                commands.write_text(json.dumps({"type": "final", "text": "Explain merge sort for this new session."}) + "\n")
                self.assertTrue(wait_for(lambda: self.panel.send_recognized_button.get_sensitive(), timeout=6000))
                self.panel.send_recognized_button.clicked()
                self.assertTrue(wait_for(lambda: replies[2] in self.panel.answer_text(), timeout=10000))
                self.assertEqual(len(posts), 3)
                fresh = posts[2]["messages"][-1]["content"]
                self.assertNotIn("Earlier completed turns", fresh)
                self.assertNotIn(replies[0], fresh)
                self.assertIn("merge sort", fresh)
                self.panel.stop_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is None, timeout=6000))
        finally:
            if self.app.proc is not None:
                self.app.stop()
                wait_for(lambda: self.app.proc is None, timeout=6000)
            controller.ROOT, controller.CLI = original_root, original_cli
            os.environ["PATH"] = original_path
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_NATIVE_E2E") == "1", "opt-in real CLI/GTK structured conversation integration")
    def test_real_cli_structured_multiquestion_timeline_accumulates_and_refines(self):
        """One real CLI + GTK loopback drives the whole conversation chain.

        The native CLI is launched through the real Gtk Start button (an
        explicit Start is the consent; no second dialog). Moonshine and ffmpeg
        are inert local fixtures; the only remote is a loopback HTTP server that
        returns scripted *structured* conversation batches (never real AI).
        Nothing here uses production config, real devices or a real capture.
        """
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest.mock import patch
        import source_preflight

        real_cli = self.old_cli
        self.assertTrue(real_cli.is_file(), "stage the current native CLI before running this integration")
        fixture = self.path / "native-conversation-fixture"
        worker = fixture / "target/native-helpers/moonshine/socket_stream_moonshine/socket_stream_moonshine"
        worker.parent.mkdir(parents=True)
        commands = fixture / "speech.jsonl"
        commands.write_text("")
        # Inert synthetic speech source: prints ready once, then tails the file
        # of scripted finals. No model, microphone or audio hardware is touched.
        worker.write_text(f'''#!/usr/bin/python3
import json,pathlib,time
commands=pathlib.Path({str(commands)!r})
print(json.dumps({{"type":"ready","text":""}}),flush=True)
seen=0
while True:
    lines=commands.read_text().splitlines()
    for line in lines[seen:]:print(line,flush=True)
    seen=len(lines)
    time.sleep(0.02)
''')
        worker.chmod(0o700)
        fake_bin = fixture / "bin"
        fake_bin.mkdir()
        # A sleeping capture keeps the CLI's audio pipe open without recording.
        ffmpeg = fake_bin / "ffmpeg"
        ffmpeg.write_text("#!/usr/bin/python3\nimport time\ntime.sleep(120)\n")
        ffmpeg.chmod(0o700)

        memory = "Fixture memory: binary search needs sorted input."
        batches = [
            # 1. Incomplete/no questions, but memory is stored by the organizer.
            {"version": 1, "kind": "incomplete", "keep_listening": True,
             "memory": memory, "questions": []},
            # 2. One complete batch with two questions: fenced code, a numbered
            #    list and a Markdown table so the native renderer is exercised.
            {"version": 1, "kind": "question", "keep_listening": False,
             "memory": memory, "questions": [
                 {"id": "new-1", "question": "What is binary search?",
                  "answer": "Binary search halves a sorted interval.\n\n"
                            "```python\ndef bsearch(a, x):\n    lo, hi = 0, len(a)\n"
                            "    while lo < hi:\n        mid = (lo + hi) // 2\n"
                            "        if a[mid] < x: lo = mid + 1\n        else: hi = mid\n"
                            "    return lo\n```\nTime: O(log n) average."},
                 {"id": "new-2", "question": "Why must the input be sorted?",
                  "answer": "Sorted input lets each comparison eliminate half.\n\n"
                            "1. Compare with the middle\n2. Discard one half\n3. Repeat\n\n"
                            "| Step | Cost |\n| --- | --- |\n| Compare | O(1) |\n| Halve | O(log n) |"},
             ]},
            # 3. Interviewee chatter: empty questions must preserve both cards.
            {"version": 1, "kind": "interviewee_response", "keep_listening": True,
             "memory": memory, "questions": []},
            # 4. Clarification reusing normalized conversation-1: refine its
            #    answer in place, never add a third card.
            {"version": 1, "kind": "clarification", "keep_listening": False,
             "memory": memory, "questions": [
                 {"id": "conversation-1", "question": "What is binary search?",
                  "answer": "Refined: binary search repeatedly halves a sorted "
                            "interval, including an empty-array guard.\n\n"
                            "1. Check bounds\n2. Compare middle\n3. Narrow the range"},
             ]},
            # 5. After Stop + Start fresh: new organizer, normalized from scratch.
            {"version": 1, "kind": "question", "keep_listening": False,
             "memory": "Fresh session memory.", "questions": [
                 {"id": "new-1", "question": "Explain merge sort for this new session.",
                  "answer": "Fresh session fixture answer: merge sort divides, sorts and combines."},
             ]},
        ]
        # Strict schema: the real backend rejects unknown/extra fields, so the
        # scripted responses must carry exactly the protocol fields.
        for batch in batches:
            self.assertEqual(set(batch), {"version", "kind", "keep_listening", "memory", "questions"})
            for question in batch["questions"]:
                self.assertEqual(set(question), {"id", "question", "answer"})
        utterances = [
            "Start with binary search on sorted data.",
            "What is binary search and why is sorted input needed?",
            "Right, I would try the middle element first.",
            "Also assume the array may be empty.",
            "Explain merge sort for this new session.",
        ]
        self.assertEqual(len(batches), len(utterances))

        posts = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, value):
                payload = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self.respond({"data": [{"id": "fixture-model"}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                posts.append(body)
                index = len(posts) - 1
                # One scripted structured batch per real request; no hidden
                # replay or duplicate request can consume an answer silently.
                content = json.dumps(batches[index]) if index < len(batches) else "{}"
                self.respond({"choices": [{"message": {"content": content}}]})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original_root, original_cli, original_path = controller.ROOT, controller.CLI, os.environ.get("PATH", "")
        reader = self.panel.conversation

        def speak(text):
            with commands.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"type": "final", "text": text}) + "\n")

        def payload_at(index):
            body = posts[index]
            self.assertIs(body["stream"], False, "conversation requests must be buffered")
            self.assertEqual(body["messages"][0]["role"], "system")
            self.assertIn("conversation protocol v1", body["messages"][0]["content"])
            self.assertEqual(body["messages"][1]["role"], "user")
            self.assertIsNone(body.get("prompt_cache_key"))
            return json.loads(body["messages"][1]["content"])

        try:
            controller.ROOT, controller.CLI = fixture, real_cli
            os.environ["PATH"] = str(fake_bin) + os.pathsep + original_path
            controller.save_provider_profile("Native Conversation E2E", "openai-compatible", {
                "SOCKET_STREAM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "SOCKET_STREAM_MODEL": "fixture-model", "SOCKET_STREAM_BUFFERED_ANSWERS": "1"})
            self.app.provider_book = controller.load_provider_profiles()
            self.app.refresh_profile_choices()
            self.panel.profile_select.set_active_id("Native Conversation E2E")
            # System playback fixture, solo-practice role, grouping opt-in on.
            self.app.audio_source, self.app.audio_device, self.app.speaker_role = "system", "fixture.monitor", "practice"
            self.app.audio_check.set_active(True)
            self.app.screen_check.set_active(False)
            self.app.conversation_check.set_active(True)
            with patch.object(source_preflight, "check_sources", return_value=([], ["isolated conversation fixture"])) as check_sources, \
                    patch.object(self.app, "confirmation", side_effect=AssertionError("unexpected confirmation dialog")):
                self.panel.start_button.clicked()
                check_sources.assert_called_once()
                self.assertTrue(wait_for(lambda: self.app.proc is not None and self.app.live_state.snapshot()["status"] == "observing", timeout=6000))
                # The real CLI reports its source as playback; the panel renders
                # that origin as "System audio".
                self.assertEqual(self.app.live_state.snapshot()["source"], "playback")
                self.assertEqual(self.panel.source_label.get_text(), "System audio")
                self.assertEqual(reader.card_count(), 0)

                # Step 1: incomplete batch keeps the feed empty but stores memory.
                speak(utterances[0])
                self.assertTrue(wait_for(lambda: len(posts) == 1, timeout=12000))
                pump(300)
                first = payload_at(0)
                self.assertEqual(first["new_utterance"], utterances[0])
                self.assertEqual(first["source_role"], "practice")
                self.assertIs(first["explicit_request"], False)
                self.assertEqual(first["utterance"], 1)
                self.assertEqual(first["conversation_memory"], "")
                self.assertEqual(first["previous_questions"], [])
                self.assertEqual(reader.card_count(), 0)
                self.assertEqual(len(posts), 1, "exactly one request for the first utterance")

                # Step 2: one batch builds two stable, fully rendered cards.
                speak(utterances[1])
                self.assertTrue(wait_for(lambda: len(posts) == 2, timeout=12000))
                self.assertTrue(wait_for(lambda: reader.card_count() == 2, timeout=5000))
                second = payload_at(1)
                self.assertEqual(second["new_utterance"], utterances[1])
                self.assertEqual(second["conversation_memory"], memory, "earlier memory must follow the conversation")
                self.assertEqual(second["utterance"], 2)
                self.assertEqual(set(feed_card_ids(reader)), {"conversation-1", "conversation-2"})
                feed = feed_text(reader)
                self.assertIn("Binary search halves a sorted interval.", feed)
                self.assertIn("Sorted input lets each comparison eliminate half.", feed)
                self.assertIn("Time: O(log n)", feed)
                self.assertIn("Halve", feed)
                labels = [label.get_text() for label in feed_widgets(reader, Gtk.Label)]
                self.assertIn("What is binary search?", labels)
                self.assertIn("Why must the input be sorted?", labels)
                self.assertTrue(feed_widgets(reader, Gtk.Grid), "table must render as a native grid")
                self.assertTrue(feed_widgets(reader, Gtk.FlowBox), "numbered list must render as pills")
                code_views = [view for view in reader._text_views()
                              if "ss-conversation-code" in view.get_style_context().list_classes()]
                self.assertTrue(code_views, "fenced code must render as a native code view")
                self.assertIn("def bsearch", text_of(code_views[0]))
                self.assertEqual(len(posts), 2, "exactly one request for each of two utterances")

                # Step 3: interviewee chatter returns no questions and must not
                # drop or duplicate the two visible cards and their answers.
                speak(utterances[2])
                self.assertTrue(wait_for(lambda: len(posts) == 3, timeout=12000))
                pump(300)
                third = payload_at(2)
                self.assertEqual(third["new_utterance"], utterances[2])
                self.assertEqual(third["conversation_memory"], memory)
                previous = third["previous_questions"]
                self.assertEqual([q["id"] for q in previous], ["conversation-1", "conversation-2"])
                self.assertIn("What is binary search?", [q["question"] for q in previous])
                self.assertIn("Why must the input be sorted?", [q["question"] for q in previous])
                self.assertIn("Binary search halves a sorted interval.", previous[0]["answer"])
                self.assertEqual(third["utterance"], 3)
                self.assertEqual(len(self.app.live_state.history()), 2)
                self.assertEqual(reader.card_count(), 2)
                self.assertIn("Binary search halves a sorted interval.", feed_text(reader))
                self.assertIn("Sorted input lets each comparison eliminate half.", feed_text(reader))
                self.assertEqual(len(posts), 3)

                # Step 4: a clarification refines conversation-1 in place — no
                # third card, stable id, replaced answer in the real feed.
                speak(utterances[3])
                self.assertTrue(wait_for(lambda: len(posts) == 4, timeout=12000))
                self.assertTrue(wait_for(lambda: "Refined:" in feed_text(reader), timeout=5000))
                fourth = payload_at(3)
                self.assertEqual(fourth["new_utterance"], utterances[3])
                self.assertEqual([q["id"] for q in fourth["previous_questions"]],
                                 ["conversation-1", "conversation-2"])
                self.assertEqual(set(feed_card_ids(reader)), {"conversation-1", "conversation-2"})
                self.assertEqual(reader.card_count(), 2)
                self.assertEqual(len(self.app.live_state.history()), 2)
                refined_feed = feed_text(reader)
                self.assertIn("Refined: binary search repeatedly halves", refined_feed)
                self.assertNotIn("Binary search halves a sorted interval.", refined_feed)
                self.assertIn("Sorted input lets each comparison eliminate half.", refined_feed)
                self.assertEqual(len(posts), 4, "no hidden replay before the fresh session")

                # Stop, then an explicit fresh Start: new organizer, empty feed.
                self.panel.stop_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is None, timeout=6000))
                commands.write_text("")
                self.panel.start_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is not None and self.app.live_state.snapshot()["status"] == "observing", timeout=6000))
                self.assertEqual(self.app.live_state.snapshot()["source"], "playback")
                self.assertEqual(self.panel.source_label.get_text(), "System audio")
                self.assertEqual(reader.card_count(), 0)
                self.assertEqual(self.app.live_state.history(), [])
                speak(utterances[4])
                self.assertTrue(wait_for(lambda: len(posts) == 5, timeout=12000))
                self.assertTrue(wait_for(lambda: reader.card_count() == 1, timeout=5000))
                fresh = payload_at(4)
                self.assertEqual(fresh["new_utterance"], utterances[4])
                self.assertEqual(fresh["utterance"], 1, "a fresh session restarts the organizer")
                self.assertEqual(fresh["conversation_memory"], "", "fresh session must not replay memory")
                self.assertEqual(fresh["previous_questions"], [], "fresh session must not replay questions")
                self.assertEqual(feed_card_ids(reader), ["conversation-1"])
                fresh_feed = feed_text(reader)
                self.assertIn("Fresh session fixture answer", fresh_feed)
                self.assertNotIn("Refined:", fresh_feed)
                self.assertNotIn("What is binary search?", fresh_feed)
                # Every request was one real buffered system-protocol call, in
                # exact utterance order, with no hidden duplicate/replay.
                self.assertEqual(len(posts), len(utterances))
                self.assertEqual([json.loads(p["messages"][1]["content"])["new_utterance"] for p in posts], utterances)
                self.assertTrue(all(p["stream"] is False for p in posts))
                self.panel.stop_button.clicked()
                self.assertTrue(wait_for(lambda: self.app.proc is None, timeout=6000))
        finally:
            if self.app.proc is not None:
                self.app.stop()
                wait_for(lambda: self.app.proc is None, timeout=6000)
            controller.ROOT, controller.CLI = original_root, original_cli
            os.environ["PATH"] = original_path
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_buffered_compatibility_checkbox_saves_with_profile(self):
        def edit():
            dialogs = [d for d in Gtk.Window.list_toplevels() if d.get_title() == "AI provider settings"]
            if not dialogs:
                return True
            dialog = dialogs[0]
            controls, pending = {}, [dialog]
            while pending:
                widget = pending.pop()
                if isinstance(widget, (Gtk.Entry, Gtk.ComboBoxText, Gtk.CheckButton)):
                    controls[widget.get_accessible().get_name()] = widget
                if isinstance(widget, Gtk.Container):
                    pending.extend(widget.get_children())
            controls["Profile name"].set_text("Reliable buffered")
            controls["Profile provider"].set_active(3)
            controls["API base or full chat-completions URL"].set_text("http://127.0.0.1:9000/v1")
            controls["Cloud model name"].set_text("fixture-model")
            controls["Buffered compatible answers"].set_active(True)
            dialog.response(Gtk.ResponseType.OK)
            return False

        GLib.timeout_add(60, edit)
        self.app.settings(None)
        self.assertEqual(controller.load_provider_settings()["SOCKET_STREAM_BUFFERED_ANSWERS"], "1")
        self.assertIn("buffered answers", self.app.provider_hint.get_text())
        self.assertIsNone(self.app.proc)

    def test_shell_buffered_preference_is_visible_with_legacy_profile(self):
        from unittest.mock import patch
        import provider_settings
        controller.save_provider_profile("Legacy", "openai-compatible", {"SOCKET_STREAM_MODEL": "legacy-model"})
        path = provider_settings.provider_settings_path()
        data = json.loads(path.read_text())
        data.pop("SOCKET_STREAM_BUFFERED_ANSWERS", None)
        data["profiles"]["Legacy"]["settings"].pop("SOCKET_STREAM_BUFFERED_ANSWERS", None)
        path.write_text(json.dumps(data))  # Temporary synthetic legacy fixture only.
        with patch.dict(os.environ, {"SOCKET_STREAM_BUFFERED_ANSWERS": "1"}):
            other = controller.create_window()
            try:
                self.assertEqual(other.env["SOCKET_STREAM_BUFFERED_ANSWERS"], "1")
                self.assertIn("buffered answers", other.provider_hint.get_text())
                self.assertIsNone(other.proc)
            finally:
                other.on_exit()
                self.assertTrue(wait_for(lambda: getattr(other.floating, "_destroyed", False)))

    @unittest.skipUnless(os.environ.get("SOCKET_STREAM_GTK_NATIVE_E2E") == "1", "opt-in isolated launcher integration")
    def test_duplicate_launcher_restores_existing_gui_without_starting_another(self):
        from single_instance import acquire
        runtime = self.path / "isolated-launcher-runtime"
        runtime.mkdir(mode=0o700)
        script = UI / "linux-gtk.py"
        env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime),
                   XDG_CONFIG_HOME=str(self.path / "isolated-launcher-config"),
                   SOCKET_STREAM_CLI=str(self.old_cli))
        env.pop("SOCKET_STREAM_PREVIEW_DEMO", None)
        command = [sys.executable, str(script)]
        first = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            lock = runtime / "socket-stream-desktop/gtk.lock"
            self.assertTrue(wait_for(lambda: first.poll() is None and lock.exists()
                                     and lock.read_text().strip() == str(first.pid), timeout=12000),
                            "first GUI did not publish readiness")
            second = subprocess.run(command, env=env, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=8)
            self.assertEqual(second.returncode, 0)
            self.assertIsNone(first.poll(), "duplicate launch must not terminate the existing GUI")
            self.assertEqual(lock.read_text().strip(), str(first.pid))
        finally:
            if first.poll() is None:
                first.terminate()
                try:
                    first.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    first.kill()
                    first.wait(timeout=3)
        restarted = acquire(script, runtime=runtime)
        self.assertIsNotNone(restarted, "the OS must release the lock when the GUI exits")
        restarted.close()

    def test_start_with_unsaved_model_never_persists_or_requests_capture(self):
        """An unapplied model blocks Start before any capture or preflight.

        No confirmation dialog is involved: the panel refuses to start with a
        draft model, keeps the retained history and the saved setting intact.
        """
        from unittest.mock import patch
        import source_preflight
        self.seed()
        history = self.app.live_state.history()
        controller.save_provider_profile("Cloud", "openai-compatible", {"SOCKET_STREAM_MODEL": "saved-model"})
        self.app.provider_book = controller.load_provider_profiles()
        self.app.refresh_profile_choices()
        self.panel.profile_select.set_active_id("Cloud")
        before = controller.load_provider_settings()
        self.panel.audio_toggle.set_active(True)
        self.panel.model_entry.set_text("draft-model")
        with patch.object(source_preflight, "check_sources") as preflight:
            self.panel.start_button.clicked()
            preflight.assert_not_called()
        self.assertEqual(controller.load_provider_settings(), before)
        self.assertEqual(self.app.env["SOCKET_STREAM_MODEL"], "saved-model")
        self.assertIn("Use model", self.panel.notice.get_text())
        self.assertIsNone(self.app.proc)
        self.assertEqual(self.app.live_state.history(), history)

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
        self.assertIn("Explain binary search", self.panel.flow_label.get_text())
        self.assertIn("Not sent", self.panel.flow_label.get_text())
        self.send("question_detected", "one", text="Explain binary search")
        self.send("ai_input", "one", text="Binary search with current screen context")
        self.send("answer_started", "one")
        self.assertIn("AI input: Binary search with current screen context", self.panel.flow_label.get_text())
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
        pump()
        adjustment.set_value(200)
        pump()
        # A new turn must not reset the reader to the top or the bottom.
        self.send("question_detected", "two", text="Another question")
        self.send("answer_delta", "two", text="More explanation. " * 200)
        self.send("answer_completed", "two")
        pump()
        self.assertAlmostEqual(adjustment.get_value(), 200, delta=2)
        # While the reader is at the bottom, a new turn keeps it pinned there.
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        pump()
        self.send("question_detected", "three", text="Third question")
        self.send("answer_delta", "three", text="One more paragraph. " * 20)
        self.send("answer_completed", "three")
        pump()
        self.assertAlmostEqual(adjustment.get_value(),
                               adjustment.get_upper() - adjustment.get_page_size(), delta=2)
        # A wide code block gets its own horizontal pane instead of clipping.
        self.send("question_detected", "four", text="Show code")
        self.send("answer_delta", "four", text="```python\nlong_variable = " + repr("x" * 150) + "\n```")
        self.send("answer_completed", "four")
        pump()
        code_views = [view for view in self.panel.conversation._text_views()
                      if "ss-conversation-code" in view.get_style_context().list_classes()]
        self.assertTrue(code_views, "a fenced block must render as a code view")
        pane = ancestor_of(code_views[-1], Gtk.ScrolledWindow)
        self.assertIsInstance(pane, Gtk.ScrolledWindow)
        horizontal = pane.get_hadjustment()
        self.assertGreater(horizontal.get_upper(), horizontal.get_page_size())
        self.assertIn("x" * 150, feed_text(self.panel.conversation))

    def test_conversation_feed_shows_every_retained_pair(self):
        """The timeline keeps all pairs: answers left, questions right."""
        self.send("session_started")
        pairs = [("First question?", "First answer"), ("Second question?", "Second answer"),
                 ("Third question?", "Third answer")]
        for index, (question, answer) in enumerate(pairs, 1):
            rid = f"q{index}"
            self.send("question_detected", rid, text=question)
            self.send("answer_delta", rid, text=answer)
            self.send("answer_completed", rid)
        pump()
        reader = self.panel.conversation
        self.assertEqual(reader.card_count(), 3)
        feed = feed_text(reader)
        labels = [label.get_text() for label in feed_widgets(reader, Gtk.Label)]
        for question, answer in pairs:
            self.assertIn(answer, feed)
            self.assertIn(question, labels)
        # Every row places the answer card first (left) and the question last
        # (right); the feed is a real two-sided conversation, not a log.
        for card in reader.cards.values():
            children = card["row"].get_children()
            self.assertIn("ss-answer-card", children[0].get_style_context().list_classes())
            self.assertIn("ss-question-card", children[-1].get_style_context().list_classes())

    def test_conversation_feed_renders_numbered_pills(self):
        self.send("session_started")
        self.send("question_detected", "one", text="How do you solve it?")
        self.send("answer_delta", "one", text=(
            "Steps to solve:\n1. Read the input\n2. Compute the complement\n3. Return the indices\n"))
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        self.assertTrue(feed_widgets(reader, Gtk.FlowBox), "a numbered list must render as pills")
        labels = [label.get_text() for label in feed_widgets(reader, Gtk.Label)]
        for number in ("1", "2", "3"):
            self.assertIn(number, labels)
        feed = feed_text(reader)
        for step in ("Read the input", "Compute the complement", "Return the indices"):
            self.assertIn(step, feed)

    def test_conversation_feed_code_copy_button_and_horizontal_pane(self):
        self.send("session_started")
        self.send("question_detected", "one", text="Show the function")
        self.send("answer_delta", "one", text="```python\ndef f(x):\n    return x + 1\n```\n")
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        code_views = [view for view in reader._text_views()
                      if "ss-conversation-code" in view.get_style_context().list_classes()]
        self.assertTrue(code_views)
        self.assertIn("return x + 1", text_of(code_views[0]))
        copy_buttons = [button for button in feed_widgets(reader, Gtk.Button)
                        if button.get_label() == "Copy code"]
        self.assertTrue(copy_buttons, "a code card must offer a Copy code button")
        copied = []
        reader.copy = copied.append
        copy_buttons[0].clicked()
        self.assertEqual(copied, ["def f(x):\n    return x + 1\n"])

    def test_pinned_header_jumps_to_its_answer_and_respects_reduced_motion(self):
        self.send("session_started")
        for index in range(1, 5):
            rid = f"q{index}"
            self.send("question_detected", rid, text=f"Question {index}")
            self.send("answer_delta", rid, text=f"Answer {index}. " * 90)
            self.send("answer_completed", rid)
        pump()
        reader = self.panel.conversation
        adjustment = self.panel.answer_scroll.get_vadjustment()
        self.panel.pin_question("q2")
        pump()
        self.assertTrue(self.panel.pinned_header.get_visible())
        self.assertIn("Question 2", self.panel.pinned_header_label.get_text())
        self.assertTrue(self.panel.pinned_header.get_accessible().get_name(),
                        "the pinned header must expose an accessible name")
        card = reader.cards["q2"]
        coords = card["widget"].translate_coordinates(reader.content, 0, 0)
        expected = min(max(0, coords[1]),
                       max(0, adjustment.get_upper() - adjustment.get_page_size()))
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        pump()
        # Reduced motion: the click jumps immediately.
        self.panel._motion_enabled = False
        self.panel.pinned_header.clicked()
        pump()
        self.assertAlmostEqual(adjustment.get_value(), expected, delta=2)
        # Motion on: the click animates and settles on the same target.
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        pump()
        self.panel._motion_enabled = True
        self.panel.pinned_header.clicked()
        self.assertTrue(wait_for(lambda: abs(adjustment.get_value() - expected) <= 2, timeout=2000))

    def test_freeze_batch_continue_and_retained_answers(self):
        self.send("session_started")
        self.send("question_detected", "one", text="First question")
        self.send("answer_delta", "one", text="First answer")
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        self.assertIn("First answer", feed_text(reader))
        # Pause freezes the whole presentation while the engine keeps working.
        self.panel.answer_pause_button.clicked()
        self.assertEqual(self.panel.answer_pause_button.get_label(), "Continue answer")
        self.send("question_detected", "two", text="Second question")
        self.send("answer_delta", "two", text="Second answer")
        self.send("answer_completed", "two")
        pump()
        self.assertEqual(reader.card_count(), 1)
        self.assertNotIn("Second answer", feed_text(reader))
        # Continue catches up to everything produced while paused.
        self.panel.answer_pause_button.clicked()
        pump()
        self.assertEqual(reader.card_count(), 2)
        self.assertIn("Second answer", feed_text(reader))

    def test_retained_answers_survive_structured_processing_and_failed_batch(self):
        self.send("session_started")
        self.send("question_detected", "one", text="First question")
        self.send("answer_delta", "one", text="First answer")
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        # A grouping batch in flight keeps the earlier answer visible.
        self.send("conversation_processing", "conversation-1", text="")
        pump()
        self.assertIn("First answer", feed_text(reader))
        # A malformed batch is refused and never replays a stale answer.
        self.send("conversation_batch", "conversation-1", text="{not json")
        pump()
        self.assertIn("First answer", feed_text(reader))
        self.assertIn("earlier answers retained", self.panel.notice.get_text())
        # An empty batch keeps the retained answer and returns to listening.
        good = {"version": 1, "kind": "incomplete", "keep_listening": True, "memory": "",
                "questions": []}
        self.send("conversation_batch", "conversation-1", text=json.dumps(good))
        pump()
        self.assertIn("First answer", feed_text(reader))
        self.assertEqual(reader.card_count(), 1)

    def test_structured_conversation_batch_builds_timeline(self):
        self.send("session_started")
        self.send("conversation_processing", "conversation-1", text="")
        pump()
        batch = {
            "version": 1, "kind": "question", "keep_listening": True, "memory": "",
            "questions": [
                {"id": "conversation-10", "question": "What is a hash map?",
                 "answer": "A **hash map** maps keys to values.\n\n1. Hash the key\n2. Store the value\n"},
                {"id": "conversation-11", "question": "Why is it fast?",
                 "answer": "Average **O(1)** lookups.\n\n| Cost | Average | Worst |\n| --- | --- | --- |\n| Lookup | O(1) | O(n) |\n"},
            ],
        }
        self.send("conversation_batch", "conversation-1", text=json.dumps(batch))
        pump()
        reader = self.panel.conversation
        self.assertEqual(reader.card_count(), 2)
        feed = feed_text(reader)
        self.assertIn("A hash map maps keys to values.", feed)
        self.assertIn("Average O(1) lookups.", feed)
        self.assertIn("Lookup", feed)
        labels = [label.get_text() for label in feed_widgets(reader, Gtk.Label)]
        self.assertIn("What is a hash map?", labels)
        self.assertIn("Why is it fast?", labels)
        self.assertTrue(feed_widgets(reader, Gtk.FlowBox), "numbered list must render as pills")
        self.assertTrue(feed_widgets(reader, Gtk.Grid), "table must render as a grid")
        self.assertNotIn("No question detected.", feed)

    def test_new_session_resets_feed_and_scroll(self):
        self.seed()
        reader = self.panel.conversation
        self.assertEqual(reader.card_count(), 1)
        self.assertIn("two_sum", feed_text(reader))
        adjustment = self.panel.answer_scroll.get_vadjustment()
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        pump()
        # A genuinely new session replaces the feed and returns the reader to top.
        self.assertTrue(self.app.run_cli(["observe-live"]))
        self.assertTrue(wait_for(lambda: self.app.live_state.snapshot()["status"] == "ready"))
        pump()
        self.assertEqual(reader.card_count(), 1)
        self.assertNotIn("two_sum", feed_text(reader))
        self.assertIn("First synthetic answer", feed_text(reader))
        self.assertEqual(adjustment.get_value(), 0)

    def test_reader_text_views_relax_focus_for_selection(self):
        """A click on feed text relaxes the nonactivating overlay for copy."""
        self.seed()
        pump()
        reader = self.panel.conversation
        views = reader._text_views()
        self.assertTrue(views, "the feed must contain selectable text views")
        self.panel.window.set_accept_focus(False)
        self.assertFalse(self.panel.window.get_accept_focus())
        event = Gdk.Event.new(Gdk.EventType.BUTTON_PRESS)
        event.time = 4242
        views[0].emit("button-press-event", event)
        self.assertTrue(self.panel.window.get_accept_focus(),
                        "selecting feed text must permit keyboard focus")

    def test_set_answer_without_history_renders_a_local_preview_and_copy(self):
        """The public set_answer/set_question API still renders without a session."""
        panel = self.panel
        panel.set_question("How do you reverse a list?")
        panel.set_answer("Use **slicing**: `items[::-1]`.")
        pump()
        reader = panel.conversation
        self.assertEqual(reader.card_count(), 1)
        self.assertIn("items[::-1]", feed_text(reader))
        labels = [label.get_text() for label in feed_widgets(reader, Gtk.Label)]
        self.assertIn("How do you reverse a list?", labels)
        # Copy uses the raw answer, exactly as the demo and STEALTH-OVERLAY expect.
        copied = []
        panel._on_copy = copied.append
        panel.copy_answer()
        self.assertEqual(copied, ["Use **slicing**: `items[::-1]`."])
        # append_answer keeps growing the same single preview.
        panel.append_answer("\n\nWorks for tuples too.")
        pump()
        self.assertEqual(reader.card_count(), 1)
        self.assertIn("Works for tuples too.", feed_text(reader))
        # set_answer("") clears the preview back to the empty state.
        panel.set_answer("")
        pump()
        self.assertEqual(reader.card_count(), 0)
        self.assertEqual(panel.answer_stack.get_visible_child_name(), "empty")

    def test_empty_table_header_renders_without_literal_asterisks(self):
        self.send("session_started")
        self.send("question_detected", "one", text="Compare")
        self.send("answer_delta", "one", text=(
            "|  | type | interface |\n| --- | --- | --- |\n| Union | yes | no |\n"))
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        rendered = feed_text(reader)
        self.assertNotIn("****", rendered)
        self.assertIn("Union", rendered)
        grids = feed_widgets(reader, Gtk.Grid)
        self.assertTrue(grids, "a Markdown table must become a native grid")
        grid = grids[0]
        header = grid.get_child_at(0, 0)
        self.assertIsNotNone(header)
        # The empty header cell is a real native bold cell, not a literal ``****``.
        self.assertEqual(text_of(header), "")
        tag = header.get_buffer().get_tag_table().lookup("strong")
        self.assertIsNotNone(tag)
        self.assertEqual(tag.props.weight, Pango.Weight.BOLD)
        # Distinct, positional accessible names instead of "Answer text".
        self.assertEqual(header.get_accessible().get_name(), "Header, column 1: empty")
        self.assertEqual(grid.get_child_at(1, 0).get_accessible().get_name(),
                         "Header, column 2: type")
        self.assertEqual(grid.get_child_at(0, 1).get_accessible().get_name(),
                         "Row 1, column 1: Union")

    def test_streaming_preserves_selection_and_code_horizontal_scroll(self):
        self.send("session_started")
        self.send("question_detected", "one", text="Explain")
        self.send("answer_delta", "one", text="First paragraph with a selectable sentence. ")
        pump()
        reader = self.panel.conversation
        card = reader.cards["one"]
        prose_entry = next(entry for entry in card["answer_blocks"] if entry["kind"] == "prose")
        view = prose_entry["widget"]
        buffer = view.get_buffer()
        buffer.select_range(buffer.get_start_iter(), buffer.get_iter_at_offset(5))
        self.assertTrue(buffer.get_has_selection())
        self.send("answer_delta", "one", text="More text arrives while streaming. ")
        pump()
        # The same prose widget grows in place; the selection is not destroyed.
        self.assertIs(reader.cards["one"]["answer_blocks"][0]["widget"], view)
        self.assertTrue(buffer.get_has_selection(),
                        "a stream flush destroyed the user's selection")
        self.assertIn("More text arrives", text_of(view))

    def test_code_horizontal_scroll_survives_streaming_append(self):
        self.send("session_started")
        self.send("question_detected", "one", text="Show code")
        self.send("answer_delta", "one", text="```python\nvalue = " + repr("x" * 120) + "\n")
        pump()
        reader = self.panel.conversation
        entry = next(e for e in reader.cards["one"]["answer_blocks"] if e["kind"] == "code")
        pane = ancestor_of(entry["text_view"], Gtk.ScrolledWindow)
        self.assertIsInstance(pane, Gtk.ScrolledWindow)
        horizontal = pane.get_hadjustment()
        self.assertGreater(horizontal.get_upper(), horizontal.get_page_size())
        horizontal.set_value(max(0.0, horizontal.get_upper() - horizontal.get_page_size()))
        before = horizontal.get_value()
        self.assertGreater(before, 0)
        self.send("answer_delta", "one", text="+ 'more'\n```")
        pump()
        entry2 = next(e for e in reader.cards["one"]["answer_blocks"] if e["kind"] == "code")
        # Same code view and same pane: the horizontal scroll position survives.
        self.assertIs(entry2["text_view"], entry["text_view"])
        self.assertIs(ancestor_of(entry2["text_view"], Gtk.ScrolledWindow), pane)
        self.assertIn("more", text_of(entry2["text_view"]))
        self.assertAlmostEqual(horizontal.get_value(), before, delta=2)

    def test_unchanged_cards_keep_widget_identity_when_a_new_pair_arrives(self):
        self.send("session_started")
        self.send("question_detected", "one", text="First")
        self.send("answer_delta", "one", text="First answer")
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        first_widget = reader.cards["one"]["widget"]
        first_blocks = list(reader.cards["one"]["answer_blocks"])
        self.send("question_detected", "two", text="Second")
        self.send("answer_delta", "two", text="Second answer")
        self.send("answer_completed", "two")
        pump()
        # An unchanged card is neither rebuilt nor re-shown.
        self.assertIs(reader.cards["one"]["widget"], first_widget)
        self.assertEqual(reader.cards["one"]["answer_blocks"], first_blocks)

    def test_pause_freezes_history_list_and_count(self):
        self.send("session_started")
        self.send("question_detected", "one", text="First")
        self.send("answer_delta", "one", text="First answer")
        self.send("answer_completed", "one")
        pump()
        self.assertEqual(self.panel.history_button.get_label(), "Questions  1")
        self.panel.answer_pause_button.clicked()
        self.send("question_detected", "two", text="Second")
        self.send("answer_delta", "two", text="Second answer")
        self.send("answer_completed", "two")
        pump()
        # The whole presentation, including the Questions list, stays frozen.
        self.assertEqual(self.panel.history_button.get_label(), "Questions  1")
        self.assertEqual(len(self.panel.history_list.get_children()), 1)
        # Continue catches the retained history up.
        self.panel.answer_pause_button.clicked()
        pump()
        self.assertEqual(self.panel.history_button.get_label(), "Questions  2")

    def test_pathological_table_falls_back_to_plain_text_without_dropping_content(self):
        self.send("session_started")
        self.send("question_detected", "one", text="Big table")
        header = "| " + " | ".join(f"H{i}" for i in range(8)) + " |"
        separator = "| " + " | ".join("---" for _ in range(8)) + " |"
        rows = ["| " + " | ".join(f"r{r}c{c}" for c in range(8)) + " |" for r in range(40)]
        self.send("answer_delta", "one", text="\n".join([header, separator] + rows) + "\n")
        self.send("answer_completed", "one")
        pump()
        reader = self.panel.conversation
        # 40 rows x 8 columns exceeds the rich budget, so no rich grid is built.
        self.assertFalse(feed_widgets(reader, Gtk.Grid))
        rendered = feed_text(reader)
        self.assertIn("r39c7", rendered, "the fallback must not drop content")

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
