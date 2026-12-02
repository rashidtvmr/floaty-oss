"""Regression: security-lab demo panel drives the production event API.

``demo_answer_panel.py`` once called ``FloatingOverlay.set_question``, which no
longer exists, so the demo crashed at startup. Feed its synthetic events through
the real ``LiveState`` state machine and run ``feed_demo_content`` against a
stub that exposes only the production surface.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "apps" / "socket_stream_desktop" / "ui"
sys.path.insert(0, str(UI))
sys.path.insert(0, str(ROOT / "security-lab"))

import demo_answer_panel as demo  # noqa: E402
from live_state import LiveState  # noqa: E402


class ProductionEventPipelineTests(unittest.TestCase):
    def test_demo_events_reach_ready_state_with_question_and_answer(self):
        state = LiveState()
        for event in demo.demo_events():
            self.assertTrue(state.apply(event), event["type"])
        view = state.snapshot()
        self.assertEqual(view["status"], "ready")
        self.assertEqual(view["question"], demo.QUESTION)
        self.assertIn("hash map", view["answer"])

    def test_feed_demo_content_uses_only_existing_panel_methods(self):
        class StubPanel:
            """Only methods that exist on FloatingOverlay today."""

            def __init__(self):
                self.events = []
                self.status = None

            def feed_event(self, event):
                self.events.append(event)
                return True

            def set_status(self, text):
                self.status = text

        stub = StubPanel()
        demo.feed_demo_content(stub)
        self.assertEqual(len(stub.events), len(demo.demo_events()))
        self.assertEqual(
            [event["type"] for event in stub.events],
            ["session_started", "question_detected", "answer_started"]
            + ["answer_delta"] * (len(demo.demo_events()) - 4)
            + ["answer_completed"],
        )
        self.assertIn("DEMO", stub.status)

    def test_demo_source_never_calls_removed_set_question(self):
        source = (ROOT / "security-lab" / "demo_answer_panel.py").read_text()
        self.assertNotIn("set_question", source)


if __name__ == "__main__":
    unittest.main()
