#!/usr/bin/env python3
"""Opt-in native conversation review check with synthetic events only.

The visible GTK panel runs without capture, concealment, microphone, provider
calls or desktop screenshots. Optional artifacts draw only the owned widget.
"""
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/socket_stream_desktop/ui"))

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk
from floating_overlay import FloatingOverlay


def pump(milliseconds=200):
    loop = GLib.MainLoop()
    GLib.timeout_add(milliseconds, lambda: (loop.quit(), False)[1])
    loop.run()


class ConversationReview(unittest.TestCase):
    def setUp(self):
        self.errors = []
        self.old_hook = sys.excepthook
        sys.excepthook = lambda kind, error, trace: self.errors.append(kind.__name__ + ": " + str(error))
        self.warnings = []
        self.handler = GLib.log_set_handler(
            "Gtk", GLib.LogLevelFlags.LEVEL_WARNING | GLib.LogLevelFlags.LEVEL_CRITICAL,
            lambda _domain, _level, message, _data: self.warnings.append(message), None)
        self.copied = []
        self.panel = FloatingOverlay(stealth=False, cursor_blending=False,
                                     reduced_motion=True, on_copy=self.copied.append)
        self.panel.window.show_all()
        self.sequence = 0
        self.sid = "generated-review-1"
        pump()

    def tearDown(self):
        self.panel.destroy()
        pump(50)
        sys.excepthook = self.old_hook
        GLib.log_remove_handler("Gtk", self.handler)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.warnings, [])

    def event(self, kind, rid=None, **fields):
        self.sequence += 1
        fields.setdefault("source", "manual")
        event = dict(schema=1, session_id=self.sid, sequence=self.sequence, type=kind,
                     **fields)
        if rid is not None:
            event["request_id"] = rid
        self.assertTrue(self.panel.feed_event(event), kind)

    def text(self):
        buffer = self.panel.answer.get_buffer()
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)

    def test_visible_conversation_inline_pins_and_session_reset(self):
        self.event("session_started")
        self.event("question_detected", "one", text="What is a binary tree?")
        self.event("answer_delta", "one", text="Question: What is a binary tree?\nAnswer: A node has at most two children.")
        self.event("answer_completed", "one")
        pump()
        self.assertEqual(set(self.panel._pin_buttons), {"one"})
        first = self.panel._pin_buttons["one"]
        first.clicked()
        self.event("question_detected", "two", text="What is a breadth-first traversal?")
        self.event("answer_delta", "two", text="Visit each level ")
        pump()
        self.assertIs(self.panel._pin_buttons["one"], first, "completed turn should not rebuild during streaming")
        self.event("answer_delta", "two", text="before the next level.")
        self.event("answer_completed", "two")
        pump()
        text = self.text()
        for expected in ("What is a binary tree?", "A node has at most two children.",
                         "What is a breadth-first traversal?", "Visit each level before the next level."):
            self.assertEqual(text.count(expected), 1, expected)
            self.assertNotIn(expected, self.panel.flow_label.get_text())
        self.assertLess(text.index("two children"), text.index("breadth-first"))
        self.assertTrue(first.get_active())
        self.assertFalse(self.panel._pin_buttons["two"].get_active())
        self.assertEqual(self.panel.copy_button.get_sensitive(), True)
        self.panel.copy_button.clicked()
        self.assertEqual(self.copied[-1], "A node has at most two children.")
        self.assertIsNone(self.panel.history_stack.get_child_by_name("questions"))
        self.assertFalse(hasattr(self.panel, "full_question"))
        self.panel._pin_buttons["two"].clicked()
        pump()
        self.assertFalse(first.get_active())
        self.assertTrue(self.panel._pin_buttons["two"].get_active())
        self.panel.copy_button.clicked()
        self.assertEqual(self.copied[-1], "Visit each level before the next level.")
        self.panel._pin_buttons["two"].clicked()
        pump()
        self.assertEqual(self.text(), text)
        self.assertFalse(self.panel._model.state.display_snapshot()["pinned"])
        directory = os.environ.get("SOCKET_STREAM_GTK_ARTIFACT_DIR")
        if directory:
            import cairo
            output = Path(directory)
            output.mkdir(parents=True, exist_ok=True)
            widget = self.panel.window
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, widget.get_allocated_width(),
                                        widget.get_allocated_height())
            widget.draw(cairo.Context(surface))
            surface.write_to_png(str(output / "conversation-review.png"))
        self.event("session_stopped")
        self.sid = "generated-review-2"
        self.event("session_started")
        self.event("question_detected", "three", text="New practice question")
        self.event("answer_delta", "three", text="New answer")
        self.event("answer_completed", "three")
        pump()
        self.assertEqual(set(self.panel._pin_buttons), {"three"})
        self.assertNotIn("binary tree", self.text())
        self.assertIn("New answer", self.text())


    def test_long_conversation_keeps_reader_position_and_latest_copy(self):
        self.event("session_started")
        self.event("question_detected", "long", text="Explain a generated practice topic.")
        self.event("answer_delta", "long", text="An example of a practice explanation. " * 350)
        pump()
        adjustment = self.panel.answer_scroll.get_vadjustment()
        self.assertGreater(adjustment.get_upper(), adjustment.get_page_size() + 200)
        adjustment.set_value(120)
        pump()
        self.event("answer_delta", "long", text="Another practice paragraph. " * 100)
        pump()
        self.assertAlmostEqual(adjustment.get_value(), 120, delta=3)
        self.event("answer_completed", "long")
        self.panel._pin_buttons["long"].clicked()
        self.event("question_detected", "last", text="A follow-up question?")
        self.event("answer_delta", "last", text="A concise follow-up answer.")
        self.event("answer_completed", "last")
        pump()
        self.assertIn("A follow-up question?", self.text())
        self.assertIn("A concise follow-up answer.", self.text())
        self.assertTrue(self.panel._pin_buttons["long"].get_active())
        self.panel.follow_latest()
        pump()
        self.panel.copy_button.clicked()
        self.assertEqual(self.copied[-1], "A concise follow-up answer.")


    def test_combined_screen_and_spoken_session_renders_both_sources(self):
        """One live session carries a pinned screen turn and a spoken turn."""
        self.event("session_started")
        self.event("screen_read", source="accessibility", status="ok",
                   text="What is 17 + 8?\nSession code: MARIGOLD-42")
        self.event("question_detected", "manual-1", source="accessibility",
                   text="What is 17 + 8?\nSession code: MARIGOLD-42")
        self.event("answer_started", "manual-1", source="accessibility")
        self.event("answer_delta", "manual-1", source="accessibility",
                   text="25; MARIGOLD-42")
        self.event("answer_completed", "manual-1", source="accessibility")
        pump()
        self.assertIn("25; MARIGOLD-42", self.text())
        self.assertEqual(self.panel.source_label.get_text(), "Accessibility")
        screen = self.panel.screen_view.get_buffer()
        self.assertIn("MARIGOLD-42",
                      screen.get_text(screen.get_start_iter(), screen.get_end_iter(), True))
        self.event("transcript_updated", source="playback",
                   text="Explain how binary search works.")
        self.event("question_detected", "spoken-1", source="playback",
                   text="Explain how binary search works.")
        self.event("answer_started", "spoken-1", source="playback")
        self.event("answer_delta", "spoken-1", source="playback",
                   text="Binary search halves a sorted array per step.")
        self.event("answer_completed", "spoken-1", source="playback")
        pump()
        text = self.text()
        self.assertIn("25; MARIGOLD-42", text)
        self.assertIn("Binary search halves a sorted array per step.", text)
        self.assertEqual(self.panel.source_label.get_text(), "System audio")
        heard = self.panel.transcript.get_buffer()
        self.assertIn("binary search",
                      heard.get_text(heard.get_start_iter(), heard.get_end_iter(), True).lower())
        self.assertEqual(self.panel.pause_button.get_label(), "Pause")
        self.event("session_paused")
        pump()
        self.assertEqual(self.panel.pause_button.get_label(), "Resume")
        self.event("session_resumed")
        pump()
        self.assertEqual(self.panel.pause_button.get_label(), "Pause")
        self.event("session_stopped")
        pump()
        self.assertIn("Binary search halves a sorted array per step.", self.text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
