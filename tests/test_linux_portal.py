"""Offline Linux ScreenCast helper tests; no desktop capture is performed."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("portal_capture", ROOT / "scripts/linux-portal-capture.py")
portal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(portal)


class PortalTests(unittest.TestCase):
    def test_request_paths(self):
        self.assertEqual(
            portal.request_path(":1.42", "cl123"),
            "/org/freedesktop/portal/desktop/request/1_42/cl123")
        with self.assertRaises(ValueError):
            portal.request_path(":1.42", "../evil")

    def test_interval_limits(self):
        self.assertEqual(portal.interval_to_fraction(5), "1/5")
        for value in (0, 1, 3601):
            with self.assertRaises(ValueError):
                portal.interval_to_fraction(value)

    def test_atomic_image_overwrites_without_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "current.png"
            portal.atomic_write(path, b"first")
            portal.atomic_write(path, b"second")
            self.assertEqual(path.read_bytes(), b"second")
            self.assertEqual(len(list(Path(folder).iterdir())), 1)

    def test_requires_consent(self):
        with self.assertRaises(SystemExit) as result:
            portal.main(["--output", "/tmp/unused.png"])
        self.assertEqual(result.exception.code, 2)

    def test_pipeline_omits_rate_filter_that_stalls_static_screens(self):
        # Regression: videorate + fixed framerate caps held frame #1 until a
        # second buffer arrived; a static screen never sends frame #2.
        description = portal.pipeline_description(7, 42)
        self.assertNotIn("videorate", description)
        self.assertNotIn("framerate=", description)
        self.assertIn("pipewiresrc fd=7 path=42", description)
        self.assertIn("leaky=downstream", description)
        self.assertIn("pngenc", description)
        # Probe anchor: gate runs on this pad, ahead of videoconvert/pngenc.
        self.assertIn("videoconvert name=convert", description)

    def test_frame_gate_passes_static_first_frame_then_bounds_cadence(self):
        gate = portal.FrameGate(5)
        self.assertTrue(gate.due(100.0))    # static screen: first frame flows
        self.assertFalse(gate.due(104.9))   # within interval: held
        self.assertTrue(gate.due(105.0))    # interval elapsed: next frame
        with self.assertRaises(ValueError):
            portal.FrameGate(1)

    def test_buffer_probe_gates_before_encode_and_on_sample_writes(self):
        class FakeFlowReturn:
            OK = "ok"
            ERROR = "error"

        class FakePadProbeReturn:
            OK = "probe-ok"
            DROP = "probe-drop"

        class FakeGst:
            FlowReturn = FakeFlowReturn
            PadProbeReturn = FakePadProbeReturn

            class MapFlags:
                READ = 1

        class FakeMapping:
            def __init__(self, data):
                self.data = data

        class FakeBuffer:
            def __init__(self, data):
                self._mapping = FakeMapping(data)

            def map(self, _flags):
                return True, self._mapping

            def unmap(self, _mapping):
                pass

        class FakeSample:
            def __init__(self, data):
                self._buffer = FakeBuffer(data)

            def get_buffer(self):
                return self._buffer

        class FakeSink:
            def __init__(self, data):
                self._sample = FakeSample(data)

            def emit(self, _signal):
                return self._sample

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "current.png"
            capture = object.__new__(portal.PortalCapture)
            capture.destination = path
            capture.gate = portal.FrameGate(5)
            capture.Gst = FakeGst
            capture.GLib = None
            # Probe (upstream of videoconvert/pngenc): first buffer passes
            # immediately; a buffer inside the interval is dropped, so no
            # per-frame encode cost on animated sources.
            self.assertEqual(capture.on_buffer_probe(None, None), "probe-ok")
            self.assertEqual(capture.on_buffer_probe(None, None), "probe-drop")
            # Frames that pass the probe are written by on_sample.
            self.assertEqual(capture.on_sample(FakeSink(b"png-frame-1")), "ok")
            self.assertEqual(path.read_bytes(), b"png-frame-1")


if __name__ == "__main__":
    unittest.main()
