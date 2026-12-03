"""Synthetic PCM -> --stt embedded -> bundled worker contract -> CLI.

No microphone, system playback, real model or credentials are used. An isolated
app root supplies a synthetic capture executable, a stand-in worker at the real
`target/native-helpers/socket_stream_transcribe` path and an empty
`transcribe-model.gguf`, so the assertions cover only the routing contract:
worker argv is `--model <root>/target/native-helpers/transcribe-model.gguf`,
PCM reaches the worker, and Hex is never probed.
"""
import json
import os
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLI = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "debug/socket_stream"
WORKER = "socket_stream_transcribe"
MODEL = "transcribe-model.gguf"
TRANSCRIPT = "binary search works"
TOKEN = "hex_" + "0" * 64


def write_tone(path):
    """Generated 440 Hz s16le mono 16 kHz fixture; never real speech."""
    frames = b"".join(
        struct.pack("<h", int(8000 * ((i // 20) % 2 * 2 - 1))) for i in range(8000)
    )
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(frames)


@unittest.skipUnless(sys.platform == "darwin" and CLI.is_file(),
                     "requires macOS (helper capture path) and cargo build")
class EmbeddedTranscribeE2E(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="embedded-stt-", dir=ROOT / "target")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.helpers = self.root / "target/native-helpers"
        self.helpers.mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.marker = self.root / "capture.pid"
        self.worker_argv = self.root / "worker.argv.json"
        self.pcm = self.root / "pcm.bin"
        self.wav = self.root / "synthetic.wav"
        write_tone(self.wav)
        self.env = dict(os.environ, SOCKET_STREAM_HOME=str(self.root), HOME=str(self.home))
        self.events = queue.Queue()
        self.stop_watch = threading.Event()
        self.addCleanup(self.stop_watch.set)

    def install_capture(self):
        capture = self.helpers / "socket_stream_audio_stream"
        capture.write_text(f'''#!{sys.executable}
import os, sys, time, wave
from pathlib import Path
assert sys.argv[1:] == ["--authorized", "--source", "microphone"], sys.argv
Path({str(self.marker)!r}).write_text(str(os.getpid()))
with wave.open({str(self.wav)!r}) as wav:
    while data := wav.readframes(1600):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
        time.sleep(0.05)
time.sleep(600)
''')
        capture.chmod(0o700)

    def install_worker(self):
        """Stand-in honoring the native worker contract: argv, ready, PCM, events."""
        worker = self.helpers / WORKER
        worker.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
Path({str(self.worker_argv)!r}).write_text(json.dumps(sys.argv[1:]))

def send(kind, text=""):
    sys.stdout.write(json.dumps({{"type": kind, "text": text}}) + "\\n")
    sys.stdout.flush()

send("ready")
sent = False
with open({str(self.pcm)!r}, "wb") as out:
    while True:
        chunk = sys.stdin.buffer.read(3200)
        if not chunk:
            break
        out.write(chunk)
        out.flush()
        if not sent:
            send("final", {TRANSCRIPT!r})
            sent = True
''')
        worker.chmod(0o700)

    def trap_hex(self):
        """Reachable Hex discovery document; any probe would connect."""
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        server.settimeout(0.2)
        self.addCleanup(server.close)
        document = self.home / "Library/Application Support/hex/local-api.json"
        document.parent.mkdir(parents=True)
        document.write_text(json.dumps({
            "port": server.getsockname()[1], "token": TOKEN, "apiVersion": "2"}))
        document.chmod(0o600)
        probes = []

        def accept():
            while not self.stop_watch.is_set():
                try:
                    probes.append(server.accept()[0])
                except (socket.timeout, OSError):
                    continue
        threading.Thread(target=accept, daemon=True).start()
        return probes

    def launch(self):
        args = [str(CLI), "audio-live", "--authorized", "--stt", "embedded",
                "--source", "microphone", "--provider", "mock"]
        self.proc = subprocess.Popen(args, env=self.env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.cleanup_process)
        self.events = queue.Queue()

        def read():
            for line in self.proc.stdout:
                self.events.put(json.loads(line))
            self.events.put(None)
        threading.Thread(target=read, daemon=True).start()

    def cleanup_process(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            pipe.close()

    def until(self, kind):
        seen = []
        deadline = time.monotonic() + 45
        while True:
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0, f"overall event deadline exceeded before {kind}")
            event = self.events.get(timeout=remaining)
            self.assertIsNotNone(event, "CLI exited before expected event")
            self.assertNotEqual(event["type"], "error", event.get("message"))
            seen.append(event)
            self.assertLessEqual(len(seen), 2048, "event retention limit exceeded")
            if event["type"] == kind:
                return seen

    def send(self, command):
        self.proc.stdin.write(command + "\n")
        self.proc.stdin.flush()

    def test_embedded_routes_worker_with_model_and_never_probes_hex(self):
        (self.helpers / MODEL).write_bytes(b"")
        self.install_capture()
        self.install_worker()
        probes = self.trap_hex()
        self.launch()
        seen = self.until("transcript_updated")
        self.assertIn("binary", seen[-1]["text"].lower())
        self.assertEqual(json.loads(self.worker_argv.read_text()),
                         ["--model", str(self.helpers / MODEL)])
        with wave.open(str(self.wav)) as audio:
            frames = audio.readframes(1600)
        self.assertTrue(self.pcm.read_bytes().startswith(frames),
                        "synthetic PCM did not reach the worker")
        self.send("stop")
        self.until("session_stopped")
        self.assertEqual(self.proc.wait(timeout=5), 0)
        self.assertEqual(probes, [], "Hex was probed despite --stt embedded")

    def test_missing_worker_fails_before_audio_capture(self):
        self.install_capture()
        # stdin stays open: EOF at startup is a normal Stop, so closing it early
        # would exit 0 before the missing worker is reported.
        process = subprocess.Popen(
            [str(CLI), "audio-live", "--authorized", "--stt", "embedded",
             "--source", "microphone", "--provider", "mock"],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        # Hold stdin open across the failure: closing it early is a normal Stop.
        code = process.wait(timeout=30)
        stdout = process.stdout.read()
        process.stdin.close()
        process.stdout.close()
        self.assertNotEqual(code, 0)
        self.assertFalse(self.marker.exists(), "capture started without a transcription worker")
        events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        errors = [event["message"] for event in events if event["type"] == "error"]
        self.assertTrue(any("Embedded transcription worker is missing" in text for text in errors),
                        errors)


if __name__ == "__main__":
    unittest.main()
