"""Real CLI structured-conversation pipeline with synthetic STT and a loopback provider.

Exercises the actual ``audio-live --conversation`` backend (structured grouping)
against a scripted loopback OpenAI-compatible endpoint. No microphone, no
playback, no remote AI and no real credentials are used: an isolated
SOCKET_STREAM_HOME supplies a synthetic speech worker and a synthetic capture
tool, and the provider is a local HTTP server that returns scripted JSON.

The test asserts the real event contract the UI consumes:
``conversation_processing`` -> ``conversation_batch`` / ``conversation_failed``,
with ``conversation_cancelled`` on Pause/Next. It also proves that structured
mode never falls back to the legacy ``question_detected``/``answer_delta`` path
and that a failed or malformed response is never replayed automatically.
"""
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# A stable fragment of the versioned conversation-v1 system prompt.
CONVERSATION_MARKER = "conversation protocol v1"


def batch(kind="question", questions=None, memory="", keep_listening=False, version=1):
    """Build one model batch envelope as the provider would return it."""
    return json.dumps({
        "version": version,
        "kind": kind,
        "keep_listening": keep_listening,
        "memory": memory,
        "questions": questions or [],
    })


def completion(content):
    """Wrap inert model text in an OpenAI-compatible chat-completions body."""
    return json.dumps({"choices": [{"message": {"content": content}}]})


class ScriptedProvider:
    """Loopback OpenAI-compatible endpoint that returns scripted JSON bodies."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            if self.responses:
                return self.responses.pop(0)
            # Never hang the CLI: an unscripted request gets an inert batch.
            return {"body": completion(batch("incomplete"))}

    def handler(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                payload = b'{"data":[{"id":"fixture"}]}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                with state.lock:
                    state.requests.append(body)
                response = state.take()
                if response.get("delay"):
                    time.sleep(response["delay"])
                payload = response.get("body", "").encode()
                self.send_response(response.get("status", 200))
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        return Handler


class ConversationE2E(unittest.TestCase):
    def setUp(self):
        target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
        self.binary = next(
            (p for p in (target / "debug/socket_stream", ROOT / "bin/socket_stream")
             if p.is_file()), None)
        if self.binary is None:
            self.skipTest("build the CLI first")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scripts").mkdir()
        self.commands = self.root / "speech.jsonl"
        self.commands.write_text("")
        self.fake_bin = self.root / "bin"
        self.fake_bin.mkdir()
        helpers = self.root / "target/native-helpers"
        worker = helpers / "moonshine/socket_stream_moonshine/socket_stream_moonshine"
        worker.parent.mkdir(parents=True)
        # The synthetic worker echoes test-controlled final transcripts. It never
        # opens a device and never runs a model.
        worker.write_text(f'''#!{sys.executable}
import json, pathlib, time
commands = pathlib.Path({str(self.commands)!r})
print(json.dumps({{"type": "ready", "text": ""}}), flush=True)
seen = 0
while True:
    lines = commands.read_text().splitlines()
    for line in lines[seen:]:
        print(line, flush=True)
    seen = len(lines)
    time.sleep(0.02)
''')
        worker.chmod(0o700)
        # Never open a real capture device: the platform capture entry points are
        # replaced with inert sleepers under the isolated root.
        for capture in (helpers / "socket_stream_audio_stream", self.fake_bin / "ffmpeg"):
            capture.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
            capture.chmod(0o700)

    def start_provider(self, responses):
        provider = ScriptedProvider(responses)
        server = ThreadingHTTPServer(("127.0.0.1", 0), provider.handler())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        return provider, server.server_port

    def launch(self, port, role="practice", extra_env=None, extra_args=()):
        # A fresh session must not replay a previous session's synthetic speech.
        self.commands.write_text("")
        env = dict(
            os.environ,
            SOCKET_STREAM_HOME=str(self.root),
            SOCKET_STREAM_CONFIG=str(self.root / "missing-config.json"),
            PATH=str(self.fake_bin) + os.pathsep + os.environ.get("PATH", ""),
            SOCKET_STREAM_BASE_URL=f"http://127.0.0.1:{port}/v1",
            SOCKET_STREAM_MODEL="fixture",
            SOCKET_STREAM_API_KEY="",
        )
        env.update(extra_env or {})
        args = [str(self.binary), "audio-live", "--authorized", "--source", "microphone",
                "--speaker-role", role, "--provider", "openai-compatible",
                "--conversation", "--conversation-pause-ms", "500"]
        args.extend(extra_args)
        self.proc = subprocess.Popen(
            args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup)
        events = queue.Queue()
        self.events = events

        def read():
            for line in self.proc.stdout:
                events.put(json.loads(line))
            events.put(None)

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

    def command(self, text):
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def speech(self, text):
        with self.commands.open("a") as handle:
            handle.write(json.dumps({"type": "final", "text": text}) + "\n")

    def until(self, kind, timeout=15):
        seen = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0, f"no {kind}")
            event = self.events.get(timeout=remaining)
            self.assertIsNotNone(event, "CLI exited early")
            self.assertNotEqual(event["type"], "error", event.get("message"))
            seen.append(event)
            if event["type"] == kind:
                return seen

    def drain(self, seconds):
        seen = []
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return seen
            try:
                event = self.events.get(timeout=remaining)
            except queue.Empty:
                return seen
            self.assertIsNotNone(event, "CLI exited early")
            seen.append(event)

    def stop(self):
        self.command("stop")
        self.until("session_stopped")
        self.assertEqual(self.proc.wait(timeout=5), 0)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            pipe.close()

    def wait_requests(self, provider, count, timeout=10):
        """Wait until the loopback provider has received `count` requests.

        A spawned conversation task is aborted the moment a cancellation command
        is processed, so a cancellation test must first prove the request was
        actually in flight.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with provider.lock:
                if len(provider.requests) >= count:
                    return
            time.sleep(0.01)
        self.fail(f"provider did not receive {count} request(s)")

    def batch_of(self, event):
        self.assertEqual(event["type"], "conversation_batch")
        return json.loads(event["text"])

    def assert_no_legacy_answer_path(self, events):
        for event in events:
            self.assertNotIn(event["type"],
                             ("question_detected", "answer_started", "answer_delta"), event)

    def test_structured_system_buffered_and_normalizes_multiple_questions(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Explain binary search",
                 "answer": "**Halve** the interval."},
                {"id": "new-2", "question": "Explain merge sort",
                 "answer": "Divide, sort, merge."},
            ], memory="Topics: sorting"))},
        ])
        self.launch(port)
        self.speech("Explain binary search and merge sort.")
        processing = self.until("conversation_processing")[-1]
        events = self.until("conversation_batch")
        done = events[-1]
        self.assertEqual(processing["request_id"], done["request_id"])
        self.assertEqual(processing["request_id"], "batch-1")
        parsed = self.batch_of(done)
        self.assertEqual(parsed["version"], 1)
        self.assertEqual(parsed["kind"], "question")
        self.assertEqual([q["id"] for q in parsed["questions"]],
                         ["conversation-1", "conversation-2"])
        self.assertEqual(parsed["questions"][0]["question"], "Explain binary search")
        self.assertFalse(parsed["keep_listening"])
        self.assert_no_legacy_answer_path([processing] + events)
        # Exactly one buffered request: no automatic replay of a structured turn.
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertEqual(request["messages"][0]["role"], "system")
        self.assertIn(CONVERSATION_MARKER, request["messages"][0]["content"])
        self.assertNotIn("Practice preview", request["messages"][0]["content"])
        self.assertEqual(request["stream"], False)
        self.assertNotIn("prompt_cache_key", request)
        payload = json.loads(request["messages"][1]["content"])
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["explicit_request"], False)
        self.assertEqual(payload["new_utterance"], "Explain binary search and merge sort.")
        self.stop()

    def test_non_question_kinds_emit_no_questions_or_answer_deltas(self):
        kinds = ("chatter", "incomplete", "interviewee_response", "explanation")
        provider, port = self.start_provider([
            {"body": completion(batch(kind, [], memory=f"seen {kind}"))}
            for kind in kinds
        ])
        self.launch(port)
        for index, kind in enumerate(kinds):
            self.speech(f"utterance number {index} about {kind}")
            events = self.until("conversation_batch")
            parsed = self.batch_of(events[-1])
            self.assertEqual(parsed["kind"], kind)
            self.assertEqual(parsed["questions"], [])
            self.assert_no_legacy_answer_path(events)
        self.assertEqual(len(provider.requests), len(kinds))
        self.stop()

    def test_next_utterance_carries_memory_and_previous_questions(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Explain closures", "answer": "Lexical scope."},
            ], memory="We discussed closures."))},
            {"body": completion(batch("incomplete", [], memory="We discussed closures."))},
        ])
        self.launch(port)
        self.speech("Explain closures.")
        first = self.until("conversation_batch")[-1]
        self.assertEqual(self.batch_of(first)["questions"][0]["id"], "conversation-1")
        self.speech("And what about memory leaks?")
        self.until("conversation_batch")
        payload = json.loads(provider.requests[1]["messages"][1]["content"])
        self.assertEqual(payload["utterance"], 2)
        self.assertEqual(payload["conversation_memory"], "We discussed closures.")
        self.assertEqual(payload["new_utterance"], "And what about memory leaks?")
        self.assertIn("Explain closures.", payload["recent_transcript"])
        previous = payload["previous_questions"]
        self.assertEqual(len(previous), 1)
        self.assertEqual(previous[0]["id"], "conversation-1")
        self.assertEqual(previous[0]["question"], "Explain closures")
        self.stop()

    def test_clarification_reuses_stable_id_and_unknown_target_is_rejected(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Explain closures", "answer": "Short."},
            ], memory="M"))},
            {"body": completion(batch("clarification", [
                {"id": "conversation-1", "question": "Explain closures",
                 "answer": "Longer and clearer."},
            ], memory="M"))},
            {"body": completion(batch("clarification", [
                {"id": "conversation-99", "question": "Explain closures", "answer": "Bad."},
            ], memory="M"))},
            {"body": completion(batch("incomplete", [], memory="M"))},
        ])
        self.launch(port)
        self.speech("Explain closures.")
        first = self.until("conversation_batch")[-1]
        self.assertEqual(self.batch_of(first)["questions"][0]["id"], "conversation-1")
        self.speech("Clarify the closures answer.")
        refined = self.batch_of(self.until("conversation_batch")[-1])
        self.assertEqual(refined["kind"], "clarification")
        self.assertEqual(refined["questions"][0]["id"], "conversation-1")
        self.assertEqual(refined["questions"][0]["answer"], "Longer and clearer.")
        self.speech("Clarify something unknown.")
        failed = self.until("conversation_failed")[-1]
        self.assertEqual(failed["request_id"], "batch-3")
        self.assertIn("unknown question", failed["text"].lower())
        # The rejected clarification must not erase the retained answered pair.
        self.speech("What else matters?")
        self.until("conversation_batch")
        payload = json.loads(provider.requests[3]["messages"][1]["content"])
        self.assertEqual([q["id"] for q in payload["previous_questions"]], ["conversation-1"])
        self.stop()

    def test_speech_while_provider_busy_is_queued_then_processed(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "First question", "answer": "A1"},
            ])), "delay": 1.5},
            {"body": completion(batch("incomplete", [], memory="second"))},
        ])
        self.launch(port)
        self.speech("first utterance")
        self.until("conversation_processing")
        self.wait_requests(provider, 1)
        # Arrives while the first structured request is still in flight.
        self.speech("second utterance")
        first = self.until("conversation_batch")[-1]
        self.assertEqual(first["request_id"], "batch-1")
        self.assertEqual(self.batch_of(first)["questions"][0]["question"], "First question")
        second = self.until("conversation_batch")[-1]
        self.assertEqual(second["request_id"], "batch-2")
        self.assertEqual(len(provider.requests), 2)
        payload = json.loads(provider.requests[1]["messages"][1]["content"])
        self.assertEqual(payload["new_utterance"], "second utterance")
        self.assertIn("first utterance", payload["recent_transcript"])
        self.stop()

    def test_malformed_and_http_failure_preserve_context_without_retry(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Q1", "answer": "A1"},
            ], memory="M1"))},
            {"body": completion("this is not json")},
            {"status": 500, "body": "{}"},
            {"body": completion(batch("incomplete", [], memory="M1"))},
        ])
        self.launch(port)
        self.speech("first question")
        self.until("conversation_batch")
        self.speech("second question")
        failed = self.until("conversation_failed")[-1]
        self.assertEqual(failed["request_id"], "batch-2")
        self.assertIn("invalid conversation json", failed["text"].lower())
        self.speech("third question")
        failed = self.until("conversation_failed")[-1]
        self.assertEqual(failed["request_id"], "batch-3")
        self.assertIn("http 500", failed["text"].lower())
        self.speech("fourth question")
        self.until("conversation_batch")
        # No hidden retry: exactly one request per utterance.
        self.assertEqual(len(provider.requests), 4)
        payload = json.loads(provider.requests[3]["messages"][1]["content"])
        self.assertEqual(payload["conversation_memory"], "M1")
        self.assertEqual([q["id"] for q in payload["previous_questions"]], ["conversation-1"])
        self.stop()

    def test_next_question_cancels_correlated_batch_and_ignores_late_output(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Late", "answer": "Late"},
            ])), "delay": 1.0},
            {"body": completion(batch("incomplete", [], memory=""))},
        ])
        self.launch(port)
        self.speech("first utterance")
        processing = self.until("conversation_processing")[-1]
        self.wait_requests(provider, 1)
        self.command("next-question")
        cancelled = self.until("conversation_cancelled")[-1]
        self.assertEqual(cancelled["request_id"], processing["request_id"])
        late = self.drain(1.6)
        self.assertFalse(any(e["type"] == "conversation_batch" for e in late), late)
        self.assert_no_legacy_answer_path(late)
        self.speech("second utterance")
        done = self.until("conversation_batch")[-1]
        self.assertEqual(done["request_id"], "batch-2")
        self.assertEqual(len(provider.requests), 2)
        self.stop()

    def test_pause_cancels_correlated_batch_and_ignores_late_output(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Late", "answer": "Late"},
            ])), "delay": 1.0},
        ])
        self.launch(port)
        self.speech("first utterance")
        processing = self.until("conversation_processing")[-1]
        self.wait_requests(provider, 1)
        self.command("pause")
        events = self.until("session_paused")
        cancelled = [e for e in events if e["type"] == "conversation_cancelled"]
        self.assertEqual(len(cancelled), 1, events)
        self.assertEqual(cancelled[0]["request_id"], processing["request_id"])
        late = self.drain(1.6)
        self.assertFalse(any(e["type"] == "conversation_batch" for e in late), late)
        self.assert_no_legacy_answer_path(late)
        self.stop()

    def test_stop_and_fresh_session_clear_context(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Q1", "answer": "A1"},
            ], memory="M1"))},
            {"body": completion(batch("incomplete", [], memory="M2"))},
        ])
        self.launch(port)
        self.speech("first session question")
        self.until("conversation_batch")
        self.stop()
        self.launch(port)
        self.speech("fresh session question")
        self.until("conversation_batch")
        self.assertEqual(len(provider.requests), 2)
        payload = json.loads(provider.requests[1]["messages"][1]["content"])
        self.assertEqual(payload["conversation_memory"], "")
        self.assertEqual(payload["previous_questions"], [])
        self.assertEqual(payload["utterance"], 1)
        self.stop()

    def test_typed_manual_origin_is_preserved_on_processing_and_batch(self):
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Manual question", "answer": "Manual answer."},
            ]))},
        ])
        self.launch(port)
        self.command("question Why is the manual origin preserved?")
        processing = self.until("conversation_processing")[-1]
        self.assertEqual(processing["source"], "manual")
        done = self.until("conversation_batch")[-1]
        self.assertEqual(done["source"], "manual")
        self.assertEqual(done["request_id"], processing["request_id"])
        self.assertEqual(self.batch_of(done)["questions"][0]["question"], "Manual question")
        self.assertEqual(len(provider.requests), 1)
        self.stop()

    def test_screen_read_origin_is_preserved_on_processing_and_batch(self):
        # A synthetic accessibility tree stands in for a real device; the CLI's
        # own a11y helper entry point is replaced under the isolated root.
        tree_file = self.root / "screen.json"
        tree_file.write_text(json.dumps({"schema": 1, "source": "atspi", "nodes": [
            {"id": 1, "parent": None, "role": "paragraph", "focused": True,
             "text": "Explain the time complexity of binary search on a sorted array."},
        ]}))
        helper = (self.root / "target/native-helpers/socket_stream_a11y"
                  if sys.platform == "darwin" else self.root / "scripts/linux-accessibility.py")
        helper.write_text(
            f"#!{sys.executable}\nimport pathlib\nprint(pathlib.Path({str(tree_file)!r}).read_text())\n")
        helper.chmod(0o700)
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Screen question", "answer": "Screen answer."},
            ]))},
        ])
        self.launch(port, extra_args=("--read-screen", "--read-interval", "2"))
        processing = self.until("conversation_processing")[-1]
        self.assertEqual(processing["source"], "accessibility")
        done = self.until("conversation_batch")[-1]
        self.assertEqual(done["source"], "accessibility")
        self.assertEqual(done["request_id"], processing["request_id"])
        self.assertEqual(len(provider.requests), 1)
        self.stop()

    def test_provider_fallback_keeps_the_conversation_system_prefix(self):
        primary, primary_port = self.start_provider([{"status": 500, "body": "{}"}])
        fallback, fallback_port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "Fallback question", "answer": "From fallback."},
            ]))},
        ])
        self.launch(
            primary_port,
            extra_env={
                "SOCKET_STREAM_OLLAMA_URL": f"http://127.0.0.1:{fallback_port}/v1",
                "SOCKET_STREAM_OLLAMA_MODEL": "fixture",
            },
            extra_args=("--fallback-provider", "ollama"),
        )
        self.speech("fallback question")
        done = self.until("conversation_batch")[-1]
        self.assertEqual(self.batch_of(done)["questions"][0]["question"], "Fallback question")
        self.assertEqual(len(primary.requests), 1)
        self.assertEqual(len(fallback.requests), 1)
        request = fallback.requests[0]
        self.assertEqual(request["messages"][0]["role"], "system")
        self.assertIn(CONVERSATION_MARKER, request["messages"][0]["content"])
        self.assertEqual(request["stream"], False)
        self.assertNotIn("prompt_cache_key", request)
        self.stop()

    def test_unicode_round_trip_and_oversize_response_is_rejected(self):
        unicode_answer = "**二分探索** — halve the interval 🙂 · `O(log n)`"
        provider, port = self.start_provider([
            {"body": completion(batch("question", [
                {"id": "new-1", "question": "二分探索を説明して", "answer": unicode_answer},
            ], memory="日本語の話題"))},
            {"body": completion(batch("question", [
                {"id": "new-2", "question": "Oversized", "answer": "x" * 49000},
            ]))},
        ])
        self.launch(port)
        self.speech("二分探索を説明して")
        parsed = self.batch_of(self.until("conversation_batch")[-1])
        self.assertEqual(parsed["questions"][0]["question"], "二分探索を説明して")
        self.assertEqual(parsed["questions"][0]["answer"], unicode_answer)
        self.speech("now a huge answer")
        failed = self.until("conversation_failed")[-1]
        self.assertEqual(failed["request_id"], "batch-2")
        self.assertIn("size limit", failed["text"].lower())
        self.stop()


if __name__ == "__main__":
    unittest.main()
