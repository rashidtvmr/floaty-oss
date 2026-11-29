"""Latest intent must survive slow writes, shutdown and UI callback delays."""
import importlib.util
from pathlib import Path
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("preference_writer", ROOT / "apps/socket_stream_desktop/ui/preference_writer.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
PreferenceWriter = MODULE.PreferenceWriter


class PreferenceWriterTests(unittest.TestCase):
    def fixture(self, write=None, **kwargs):
        self.work, self.ui, self.writes, self.saved = [], [], [], []
        return PreferenceWriter(write or self.writes.append,
                                lambda value, error: self.saved.append((value, error)),
                                kwargs.pop("dispatch", self.ui.append),
                                start=kwargs.pop("start", self.work.append), **kwargs)

    def drain(self):
        while self.work:
            self.work.pop(0)()
        while self.ui:
            self.assertFalse(self.ui.pop(0)())

    def test_snapshot_ownership_and_pending_coalescing(self):
        writer = self.fixture()
        value = {"enabled": True, "nested": [1]}
        self.assertTrue(writer.request(value))
        value["nested"].append(2)
        self.drain()
        self.assertEqual(self.writes, [{"enabled": True, "nested": [1]}])
        for index in range(20):
            writer.request({"latest": index})
        self.assertEqual(len(self.work), 1)
        self.drain()
        self.assertEqual(self.writes[-1], {"latest": 19})
        self.assertEqual(self.saved[-1], ({"latest": 19}, None))

    def test_write_mutation_and_return_value_do_not_change_feedback(self):
        def mutate(value):
            self.writes.append(dict(value))
            value["enabled"] = "mutated"
            return "/private/path"
        writer = self.fixture(mutate)
        writer.request({"enabled": False})
        self.drain()
        self.assertEqual(self.saved, [({"enabled": False}, None)])

    def test_paused_first_save_opposite_intent_close_drains_without_ui(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        writes, scheduled, feedback = [], [], []

        def write(value):
            writes.append(value)
            if value:
                entered.set()
                if not release.wait(2):
                    raise RuntimeError("test release missing")
            else:
                finished.set()

        writer = PreferenceWriter(write, lambda value, error: feedback.append((value, error)), scheduled.append)
        try:
            writer.request(True)
            self.assertTrue(entered.wait(2))
            writer.request(False)
            writer.close()
            self.assertEqual(writer.close_state(), "draining")
            self.assertFalse(writer.request(True))
        finally:
            release.set()
        self.assertTrue(finished.wait(2))
        # A separate completion event proves the worker returned, not just that
        # the second write began. Synchronize on a short bounded poll.
        for _ in range(200):
            if writer.close_state() == "drained":
                break
            threading.Event().wait(0.005)
        self.assertEqual(writer.close_state(), "drained")
        self.assertEqual(writes, [True, False])
        self.assertEqual(len(scheduled), 1)
        scheduled.pop()()
        self.assertEqual(feedback, [(False, None)])

    def test_close_before_worker_starts_keeps_final_pending_value(self):
        writer = self.fixture()
        writer.request(True)
        writer.request(False)
        writer.close()
        self.assertEqual(writer.close_state(), "draining")
        self.drain()
        self.assertEqual(self.writes, [False])
        self.assertEqual(writer.close_state(), "drained")

    def test_requests_during_write_are_serialized_and_coalesced(self):
        def write(value):
            self.writes.append(value)
            if value == 1:
                writer.request(2)
                writer.request(3)
        writer = self.fixture(write)
        writer.request(1)
        self.drain()
        self.assertEqual(self.writes, [1, 3])
        self.assertEqual(self.saved, [(3, None)])

    def test_delayed_ui_uses_one_callback_with_latest_completion(self):
        writer = self.fixture()
        for index in range(100):
            writer.request(index)
            self.work.pop()()
        self.assertEqual(len(self.ui), 1)
        self.drain()
        self.assertEqual(self.saved, [(99, None)])

    def test_queued_stale_completion_does_not_report_a_new_intent_saved(self):
        writer = self.fixture()
        writer.request(True)
        self.work.pop()()
        writer.request(False)
        self.ui.pop()()
        self.assertEqual(self.saved, [])
        self.drain()
        self.assertEqual(self.saved, [(False, None)])

    def test_latest_error_is_visible_without_paths_or_values(self):
        def fail(_value):
            raise OSError("/private/config: secret-content")
        writer = self.fixture(fail)
        writer.request(False)
        writer.close()
        self.drain()
        self.assertEqual(writer.close_state(), "failed")
        self.assertEqual(writer.last_error, "Preference write failed: OSError")
        self.assertEqual(self.saved, [(False, writer.last_error)])

    def test_earlier_failure_does_not_drop_later_opt_out(self):
        def write(value):
            self.writes.append(value)
            if value:
                writer.request(False)
                writer.close()
                raise OSError("previous write failed")
        writer = self.fixture(write)
        writer.request(True)
        self.drain()
        self.assertEqual(self.writes, [True, False])
        self.assertEqual(self.saved, [(False, None)])
        self.assertEqual(writer.close_state(), "drained")
        self.assertIsNone(writer.last_error)

    def test_deadline_is_bounded_and_repeated_close_does_not_extend_it(self):
        now = [10.0]
        writer = self.fixture(clock=lambda: now[0])
        writer.request(False)
        self.assertEqual(writer.close_state(), "open")
        writer.close(timeout=1)
        now[0] = 11
        writer.close(timeout=30)
        self.assertEqual(writer.close_state(), "timeout")
        self.assertIn("deadline", writer.last_error)
        self.drain()
        self.assertEqual(writer.close_state(), "drained")

    def test_idle_close_is_immediate_and_rejects_nonserializable_future_input(self):
        writer = self.fixture()
        writer.close()
        self.assertEqual(writer.close_state(), "drained")
        self.assertFalse(writer.request(object()))
        self.assertIsNone(writer.last_error)

    def test_callback_dispatch_failure_is_visible_and_never_calls_ui_on_worker(self):
        def dispatch(_callback):
            raise RuntimeError("private path")
        writer = self.fixture(dispatch=dispatch)
        writer.request(False)
        writer.close()
        self.drain()
        self.assertEqual(self.writes, [False])
        self.assertEqual(self.saved, [])
        self.assertEqual(writer.close_state(), "failed")
        self.assertEqual(writer.last_error, "Could not schedule save feedback: RuntimeError")

    def test_worker_start_failure_reports_latest_intent_and_can_retry(self):
        count = [0]
        def start(work):
            count[0] += 1
            if count[0] == 1:
                writer.request(False)
                raise RuntimeError("thread unavailable")
            self.work.append(work)
        writer = self.fixture(start=start)
        self.assertFalse(writer.request(True))
        self.ui.pop()()
        self.assertEqual(self.saved, [(False, "Could not start preference writer: RuntimeError")])
        self.assertTrue(writer.request(False))
        self.drain()
        self.assertEqual(self.writes, [False])
        self.assertIsNone(writer.last_error)

    def test_completion_can_request_another_write_without_deadlock(self):
        writer = self.fixture()
        def saved(value, error):
            self.saved.append((value, error))
            if value:
                writer.request(False)
        writer._on_saved = saved
        writer.request(True)
        self.drain()
        self.drain()
        self.assertEqual(self.writes, [True, False])

    def test_invalid_snapshots_and_deadlines_do_not_mutate_pending_intent(self):
        writer = self.fixture()
        writer.request(False)
        for value in (float("nan"), object(), "x" * MODULE.MAX_SNAPSHOT_BYTES):
            with self.subTest(value=type(value).__name__):
                with self.assertRaises((TypeError, ValueError)):
                    writer.request(value)
        for timeout in (True, "1", -1, 31, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                writer.close(timeout)
        self.drain()
        self.assertEqual(self.writes, [False])

    def test_closed_race_during_snapshot_serialization_refuses_write(self):
        writer = self.fixture()
        class CloseOnItems(dict):
            def items(self):
                writer.close()
                return super().items()
        self.assertFalse(writer.request(CloseOnItems(enabled=True)))
        self.assertEqual(self.work, [])
        self.assertEqual(writer.close_state(), "drained")


if __name__ == "__main__":
    unittest.main()
