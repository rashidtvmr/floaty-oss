"""Automatic observe-live question detection, with synthetic accessibility only.

Real CLI and provider request path; no desktop, screenshot, microphone or
external service is touched. Trees are generated here, never captured.

Two regressions are pinned:

* a window showing only browser chrome must not be sent to the model as a
  question;
* a compact question screen with a ticking countdown must be answered once,
  not once per observation.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[2]
CLOCK = [2, "Time remaining: 04:{seconds:02d}"]


class Provider:
    def __init__(self):
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, status, payload):
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                self.respond(200, {"data": [{"id": "fixture-model"}]})

            def do_POST(self):
                owner.requests.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                self.respond(200, {"choices": [{"message": {
                    "role": "assistant",
                    "content": f"Fixture answer {len(owner.requests)}.",
                }}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def node(ident, parent, role, text=None):
    value = {"id": ident, "parent": parent, "role": role}
    if text is not None:
        value["text"] = text
    return value


def browser_chrome():
    return [
        node(1, None, "frame"),
        node(2, 1, "page tab list", "New Tab"),
        node(3, 1, "tool bar", "Search Google or type a URL"),
        node(4, 3, "static", "Search Google or type a URL"),
        node(5, 3, "entry", "Search Google or type a URL"),
        node(6, 1, "button", "Reload this page"),
        node(7, 1, "button", "Back"),
        node(8, 1, "generic", "Most visited sites"),
        node(9, 8, "link", "YouTube"),
        node(10, 8, "link", "Gmail"),
        node(11, 1, "button", "Customize Chrome"),
        node(12, 1, "label", "Google"),
        node(13, 1, "generic", "Footer links: Privacy Terms Settings Help About"),
    ]


def native_static_question():
    # Canonical Linux AT-SPI role names: prose lives in `static`, options in
    # `table cell`; no paragraph role is present.
    return [
        node(1, None, "frame"),
        node(2, 1, "static",
             "A sorted array of one million integers must be searched for a key value."),
        node(3, 1, "static",
             "Which algorithm has the best worst-case time complexity for this task?"),
        node(4, 1, "table cell", "Binary search"),
        node(5, 1, "table cell", "Linear search"),
    ]


def compact_question(question):
    return [
        node(1, None, "frame"),
        node(2, 1, "label", "Time remaining: 04:59"),
        node(3, 1, "paragraph",
             "A sorted array of one million integers must be searched for a key value."),
        node(4, 1, "paragraph", question),
        node(5, 1, "radio button", "Binary search"),
        node(6, 1, "radio button", "Linear search"),
        node(7, 1, "button", "Submit answer"),
    ]


class QuestionDetectionE2E(unittest.TestCase):
    def setUp(self):
        target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
        self.binary = target / "debug/socket_stream"
        if not self.binary.is_file():
            self.skipTest("cargo build -p socket_stream before running CLI acceptance")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        self.state = self.root / "state.json"
        self.reads = self.root / "reads.txt"
        # Every helper invocation advances the clock, exactly like a visible
        # countdown on a live practice page. A scene may also swap its question
        # after a fixed number of reads to emulate new page content.
        helper = self.root / "scripts/linux-accessibility.py"
        helper.write_text(
            "import json, pathlib\n"
            f"state = json.loads(pathlib.Path({str(self.state)!r}).read_text())\n"
            f"count = pathlib.Path({str(self.reads)!r})\n"
            "seen = int(count.read_text()) if count.exists() else 0\n"
            "count.write_text(str(seen + 1))\n"
            "clock = state.get('clock')\n"
            "if clock:\n"
            "    ident, template = clock\n"
            "    for item in state['nodes']:\n"
            "        if item.get('id') == ident:\n"
            "            item['text'] = template.format(seconds=59 - (seen % 50))\n"
            "switch = state.get('switch')\n"
            "if switch and seen >= switch['after']:\n"
            "    for item in state['nodes']:\n"
            "        if item.get('id') == switch['node']:\n"
            "            item['text'] = switch['text']\n"
            "print(json.dumps({'schema': 1, 'source': 'atspi', 'app': 'Fixture',\n"
            "                  'pid': 42, 'truncated': False, 'nodes': state['nodes']}))\n")
        self.provider = Provider()
        self.addCleanup(self.provider.close)

    def scene(self, nodes, *, clock=True, switch=None):
        self.state.write_text(json.dumps(
            {"nodes": nodes, "clock": CLOCK if clock else None, "switch": switch}))

    def observe(self, captures=3, interval=2):
        env = dict(os.environ, SOCKET_STREAM_HOME=str(self.root),
                   SOCKET_STREAM_CONFIG=str(self.root / "absent.json"),
                   SOCKET_STREAM_BASE_URL=f"http://127.0.0.1:{self.provider.server.server_port}/v1",
                   SOCKET_STREAM_MODEL="fixture-model", SOCKET_STREAM_API_KEY="",
                   XDG_SESSION_TYPE="wayland", WAYLAND_DISPLAY="fixture-only")
        env.pop("SOCKET_STREAM_ATSPI_TARGET", None)
        env.pop("SOCKET_STREAM_MACOS_A11Y_EXECUTABLE", None)
        args = [str(self.binary), "observe-live", "--authorized",
                "--provider", "openai-compatible",
                "--interval", str(interval), "--max-captures", str(captures)]
        completed = subprocess.run(
            args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=40)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]

    def detected(self, events):
        return [event for event in events if event["type"] == "question_detected"]

    def prompts(self):
        return [request["messages"][-1]["content"] for request in self.provider.requests]

    def test_browser_chrome_alone_is_never_sent_as_a_question(self):
        self.scene(browser_chrome(), clock=False)
        events = self.observe()
        self.assertEqual(self.detected(events), [])
        self.assertEqual(self.provider.requests, [])
        self.assertTrue(
            any(event["type"] == "error" for event in events),
            "an unreadable screen should be reported, not guessed")

    def test_native_static_and_table_cell_text_is_recognized(self):
        self.scene(native_static_question(), clock=False)
        events = self.observe(captures=2)
        self.assertEqual(len(self.detected(events)), 1, self.detected(events))
        self.assertEqual(len(self.provider.requests), 1)
        prompt = self.prompts()[0]
        self.assertIn("best worst-case time complexity", prompt)
        self.assertIn("Binary search", prompt)

    def test_compact_question_with_a_countdown_is_answered_once(self):
        self.scene(compact_question(
            "Which algorithm has the best worst-case time complexity for this task?"))
        events = self.observe(captures=5)
        self.assertEqual(int(self.reads.read_text()), 5)
        self.assertEqual(len(self.detected(events)), 1, self.detected(events))
        self.assertEqual(len(self.provider.requests), 1)
        prompt = self.prompts()[0]
        self.assertIn("best worst-case time complexity", prompt)
        self.assertNotIn("Reload this page", prompt)

    def test_new_question_is_answered_once_and_the_old_one_is_not_repeated(self):
        self.scene(compact_question(
            "Which algorithm has the best worst-case time complexity for this task?"),
            switch={"after": 3, "node": 4,
                    "text": "Explain why a hash map gives constant expected lookup time."})
        events = self.observe(captures=8)
        detected = self.detected(events)
        self.assertEqual(len(detected), 2, detected)
        self.assertEqual(len(self.provider.requests), 2)
        first, second = self.prompts()
        self.assertIn("best worst-case time complexity", first)
        self.assertIn("constant expected lookup time", second)
        self.assertNotIn("constant expected lookup time", first)


if __name__ == "__main__":
    unittest.main()
