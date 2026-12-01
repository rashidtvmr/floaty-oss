"""Combined audio-live screen reading honours portal and stays text-only.

These tests drive the real Rust CLI with synthetic accessibility, OCR, portal,
speech and capture helpers plus a loopback OpenAI-compatible endpoint. No real
screen, microphone, portal, OCR engine or external network is used.

The regression: audio-live ignored an explicit ``--portal`` on X11 (falling
back to a root-window capture) and retained/attached an OCR screenshot to an
OpenAI-compatible request unless the caller happened to pass ``--no-vision``.
"""
import base64
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import unittest

import test_incremental_screen_e2e as screen_fixture
import test_speech_turns_e2e as speech_fixture

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PNG = ROOT / "tests/fixtures/sample-code.png"
OCR_QUESTION = "Explain why binary search requires a sorted input array."


class CombinedPortalVisionE2E(unittest.TestCase):
    def setUp(self):
        self.fixture = speech_fixture.SpeechTurnsE2E()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.provider = screen_fixture.Provider()
        self.addCleanup(self.provider.close)

        root = self.fixture.root
        self.portal_marker = root / "portal-invoked"
        self.capture_marker = root / "root-capture-invoked"
        self.ocr_marker = root / "ocr-invoked"
        self.portal_output = None

        # Fake X11 capture tools must never run when the portal was selected.
        # ffmpeg also carries the microphone pipe, so only its x11grab mode is
        # a capture attempt; the audio mode stays alive like the fixture's
        # original fake.
        import_tool = self.fixture.fake_bin / "import"
        import_tool.write_text(
            f"#!{sys.executable}\n"
            "from pathlib import Path\n"
            f"Path({str(self.capture_marker)!r}).touch()\n"
            "raise SystemExit(1)\n")
        import_tool.chmod(0o700)
        ffmpeg = self.fixture.fake_bin / "ffmpeg"
        ffmpeg.write_text(
            f"#!{sys.executable}\n"
            "from pathlib import Path\n"
            "import sys, time\n"
            "if 'x11grab' in sys.argv:\n"
            f"    Path({str(self.capture_marker)!r}).touch()\n"
            "    raise SystemExit(1)\n"
            "time.sleep(60)\n")
        ffmpeg.chmod(0o700)
        for tool in ("grim", "gnome-screenshot", "scrot"):
            path = self.fixture.fake_bin / tool
            path.write_text(
                f"#!{sys.executable}\n"
                "from pathlib import Path\n"
                f"Path({str(self.capture_marker)!r}).touch()\n"
                "raise SystemExit(1)\n")
            path.chmod(0o700)

        ocr = self.fixture.fake_bin / "tesseract"
        ocr.write_text(
            f"#!{sys.executable}\n"
            "from pathlib import Path\n"
            f"Path({str(self.ocr_marker)!r}).touch()\n"
            f"print({OCR_QUESTION!r})\n")
        ocr.chmod(0o700)

    def write_portal_helper(self, denied):
        helper = self.fixture.root / "scripts/linux-portal-capture.py"
        if denied:
            body = (
                "import pathlib, sys\n"
                f"pathlib.Path({str(self.portal_marker)!r}).touch()\n"
                "print('ScreenCast denied by fixture', file=sys.stderr)\n"
                "raise SystemExit(3)\n")
        else:
            body = (
                "import pathlib, sys, time\n"
                f"pathlib.Path({str(self.portal_marker)!r}).touch()\n"
                "args = sys.argv\n"
                "out = pathlib.Path(args[args.index('--output') + 1])\n"
                "out.write_bytes(pathlib.Path("
                f"{str(FIXTURE_PNG)!r}).read_bytes())\n"
                "time.sleep(60)\n")
        helper.write_text(f"#!{sys.executable}\n" + body)
        helper.chmod(0o700)

    def launch(self, extra_args):
        env = dict(
            os.environ,
            SOCKET_STREAM_HOME=str(self.fixture.root),
            SOCKET_STREAM_CONFIG=str(self.fixture.root / "missing-config.json"),
            SOCKET_STREAM_BASE_URL=(
                f"http://127.0.0.1:{self.provider.server.server_port}/v1"),
            SOCKET_STREAM_MODEL="fixture-model",
            SOCKET_STREAM_API_KEY="",
            SOCKET_STREAM_TESSERACT=str(self.fixture.fake_bin / "tesseract"),
            PATH=str(self.fixture.fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            DISPLAY=":99",
            XDG_SESSION_TYPE="x11",
            XDG_CURRENT_DESKTOP="XFCE",
        )
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("SOCKET_STREAM_ATSPI_TARGET", None)
        args = [
            str(self.fixture.binary), "audio-live", "--authorized",
            "--source", "microphone", "--stt", "moonshine",
            "--speaker-role", "practice", "--provider", "openai-compatible",
            "--read-screen", "--read-interval", "2",
        ]
        args.extend(extra_args)
        self.proc = subprocess.Popen(
            args, cwd=ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup)
        self.events = queue.Queue()

        def read():
            for line in self.proc.stdout:
                self.events.put(json.loads(line))
            self.events.put(None)

        threading.Thread(target=read, daemon=True).start()
        self.until("session_started")

    def cleanup(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            pipe.close()

    def until(self, kind, *, allow_error=False):
        import time

        seen = []
        deadline = time.monotonic() + 10
        while True:
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0, f"no {kind}; events={seen}")
            event = self.events.get(timeout=remaining)
            self.assertIsNotNone(event, f"CLI exited early; events={seen}")
            if not allow_error:
                self.assertNotEqual(event["type"], "error", event)
            seen.append(event)
            if event["type"] == kind:
                return seen

    def stop(self):
        self.proc.stdin.write("stop\n")
        self.proc.stdin.flush()
        self.until("session_stopped")
        self.assertEqual(self.proc.wait(timeout=5), 0)

    @staticmethod
    def user_content(request):
        return request["messages"][-1]["content"]

    def test_ocr_only_default_sends_text_without_any_image_to_local_provider(self):
        self.write_portal_helper(denied=False)
        self.launch(("--portal", "--force-ocr", "--allow-ocr"))
        self.until("answer_completed")
        self.assertEqual(len(self.provider.requests), 1, self.provider.requests)

        request = self.provider.requests[0]
        content = self.user_content(request)
        self.assertIsInstance(content, str, content)
        self.assertIn(OCR_QUESTION, content)
        self.assertNotIn("data:image", json.dumps(request))
        self.assertNotIn("image_url", json.dumps(request))
        self.assertTrue(self.portal_marker.exists(),
                        "the selected portal chooser must be used")
        self.assertFalse(self.capture_marker.exists(),
                         "portaled OCR must never invoke a root-window capture")
        self.stop()

    def test_no_vision_flag_keeps_the_combined_request_text_only(self):
        self.write_portal_helper(denied=False)
        self.launch(("--portal", "--force-ocr", "--allow-ocr", "--no-vision"))
        self.until("answer_completed")
        request = self.provider.requests[0]
        self.assertIsInstance(self.user_content(request), str)
        self.assertNotIn("data:image", json.dumps(request))
        self.assertFalse(self.capture_marker.exists())
        self.stop()

    def test_explicit_vision_opt_in_attaches_the_approved_frame(self):
        self.write_portal_helper(denied=False)
        self.launch(("--portal", "--force-ocr", "--allow-ocr", "--vision"))
        self.until("answer_completed")
        request = self.provider.requests[0]
        content = self.user_content(request)
        self.assertIsInstance(content, list, content)
        images = [part for part in content if part.get("type") == "image_url"]
        self.assertEqual(len(images), 1, content)
        url = images[0]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"), url[:64])
        self.assertEqual(base64.b64decode(url.split(",", 1)[1]),
                         FIXTURE_PNG.read_bytes())
        self.assertFalse(self.capture_marker.exists())
        self.stop()

    def test_denied_portal_fails_closed_without_root_capture(self):
        self.write_portal_helper(denied=True)
        self.launch(("--portal", "--force-ocr", "--allow-ocr"))
        event = self.until("screen_read")[-1]
        self.assertIn("ScreenCast", event.get("text", ""), event)
        self.assertTrue(self.portal_marker.exists(),
                        "an explicit --portal must select the ScreenCast chooser")
        self.assertFalse(self.capture_marker.exists(),
                         "a denied portal must never fall back to root capture")
        self.assertEqual(self.provider.requests, [])
        self.stop()


if __name__ == "__main__":
    unittest.main()
