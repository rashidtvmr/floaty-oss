"""Contract tests for the local OpenCode SocketStream test adapter.

The adapter is synthetic-only. These tests use a fake CLI and a temporary
state directory; they never read the screen, record audio, or call a provider.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/socketstream_test_control.py"
PLUGIN = ROOT / ".opencode/plugins/socketstream-test-tools/index.js"
SPEC = importlib.util.spec_from_file_location("socketstream_test_control", SCRIPT)
CONTROL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONTROL)

FAKE_CLI = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys, time
    if sys.argv[1:2] == ["replay-events"]:
        print(json.dumps({"schema": 1, "type": "session_started"}))
        print(json.dumps({"schema": 1, "type": "answer_completed"}))
        print(os.environ.get("SOCKET_STREAM_API_KEY", "MISSING"))
        print(os.environ.get("OPENAI_API_KEY", "MISSING"))
        print(os.environ.get("SOCKET_STREAM_CONFIG", "MISSING"))
        sys.stdout.flush()
        time.sleep(30)
    elif sys.argv[1:2] == ["ocr"]:
        print("function twoSum(nums, target) {")
    else:
        raise SystemExit(2)
    """
)


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.state = root / "state"
        self.cli = root / "fake-socket-stream"
        self.cli.write_text(FAKE_CLI, encoding="utf-8")
        self.cli.chmod(0o700)
        self.saved = {key: os.environ.get(key) for key in (
            "SOCKET_STREAM_CLI", "SOCKET_STREAM_TEST_STATE_DIR",
            "SOCKET_STREAM_API_KEY", "OPENAI_API_KEY", "SOCKET_STREAM_CONFIG",
        )}
        os.environ["SOCKET_STREAM_CLI"] = str(self.cli)
        os.environ["SOCKET_STREAM_TEST_STATE_DIR"] = str(self.state)
        os.environ["SOCKET_STREAM_API_KEY"] = "must-not-leak"
        os.environ["OPENAI_API_KEY"] = "must-not-leak"
        os.environ["SOCKET_STREAM_CONFIG"] = "/tmp/must-not-leak.json"
        self.started = []

    def tearDown(self):
        for _ in range(2):
            try:
                CONTROL.stop()
            except Exception:
                break
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    def wait_events(self, minimum=4, timeout=5):
        log = next(self.state.glob("*/events.jsonl"))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
            if len(lines) >= minimum:
                return lines
            time.sleep(0.05)
        self.fail("replay fixture did not produce expected events")

    def test_start_status_stop_owned_run(self):
        started = CONTROL.start("replay")
        self.assertTrue(started["running"])
        self.assertEqual(started["capture"], "none")
        self.assertEqual(started["scope"], "synthetic-replay")
        lines = self.wait_events()
        status = CONTROL.status()
        self.assertTrue(status["running"])
        self.assertGreaterEqual(status["events"], 4)
        self.assertEqual(status["run_id"], started["run_id"])
        stopped = CONTROL.stop()
        self.assertTrue(stopped["stopped"])
        self.assertFalse(CONTROL.status()["running"])
        self.assertNotIn("must-not-leak", "\n".join(lines))

    def test_second_start_refused_while_running(self):
        CONTROL.start("replay")
        with self.assertRaisesRegex(CONTROL.ControlError, "already active"):
            CONTROL.start("replay")

    def test_stop_ignores_reused_or_unknown_pid(self):
        state = {
            "schema": 1,
            "run_id": "stale",
            "mode": "replay",
            "pid": os.getpid(),
            "token": "not-the-real-token",
            "started_at": "2026-01-01T00:00:00+00:00",
            "stopped_at": None,
            "exit_code": None,
            "log": None,
            "capture": "none",
        }
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "state.json").write_text(json.dumps(state), encoding="utf-8")
        result = CONTROL.stop()
        self.assertFalse(result["stopped"])
        self.assertTrue(CONTROL._running(os.getpid(), CONTROL._process_token(os.getpid())))

    def test_ocr_fixture_is_fixed_and_checked(self):
        result = CONTROL.ocr_test("sample-code")
        self.assertTrue(result["passed"])
        self.assertEqual(result["fixture"], "sample-code")
        self.assertEqual(result["identifiers_retained"], ["twoSum", "target"])
        self.assertEqual(result["capture"], "none")
        with self.assertRaisesRegex(CONTROL.ControlError, "sample-code"):
            CONTROL.ocr_test("../../etc/passwd")

    def test_entrypoint_outputs_bounded_json(self):
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "status"],
            cwd=str(ROOT),
            env=dict(os.environ),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["running"])


class PluginContractTests(unittest.TestCase):
    def test_plugin_js_syntax(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        source = PLUGIN.read_text(encoding="utf-8")
        completed = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=source,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_tool_names_and_permission_paths_are_documented_in_source(self):
        source = PLUGIN.read_text(encoding="utf-8")
        for name in ("test_start", "test_status", "test_stop", "ocr_test"):
            self.assertIn(f'name: "{name}"', source)
        for action in (
            "socketstream_test_start",
            "socketstream_test_stop",
            "socketstream_ocr_test",
        ):
            self.assertIn(f'"{action}"', source)
        self.assertIn('const NAMESPACE = "socketstream"', source)
        self.assertIn("capture: \"none\"", source)

    def test_adapter_does_not_expose_capture_or_arbitrary_commands(self):
        source = PLUGIN.read_text(encoding="utf-8") + SCRIPT.read_text(encoding="utf-8")
        for forbidden in ("--authorized", "observe-live", "audio-live", "record-audio", "shell: true"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
