#!/usr/bin/env python3
"""Exercise a packaged CLI and model with generated PCM, never a real device."""
import argparse
import json
import os
from pathlib import Path
import queue
import shlex
import subprocess
import tempfile
import threading
import time


def processes():
    rows = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid=,comm="], text=True)
    return {int(pid): (int(parent), command) for pid, parent, command in
            (line.split(None, 2) for line in rows.splitlines() if line.strip())}


def read_events(pipe, events):
    try:
        for line in pipe:
            events.put(json.loads(line))
    finally:
        events.put(None)


def check(app, hex_pid):
    resources = app / "Contents/Resources/target/native-helpers"
    worker = resources / "socket_stream_transcribe"
    cli = app / "Contents/MacOS/socket_stream"
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True, timeout=25)
    hex_process = processes().get(hex_pid) if hex_pid else None
    if hex_pid:
        assert hex_process and "/Hex.app/Contents/MacOS/" in hex_process[1], "Hex must already be running"
    with tempfile.TemporaryDirectory(prefix="socketstream-stt-bundle-") as temp:
        root = Path(temp)
        home = root / "home"
        home.mkdir()
        helpers = root / "target/native-helpers"
        helpers.mkdir(parents=True)
        for name in (worker.name, "transcribe-model.gguf"):
            (helpers / name).symlink_to(resources / name)
        aiff = root / "fixture.aiff"
        pcm = root / "fixture.pcm"
        subprocess.run(["say", "-o", str(aiff), "How does binary search find an item in a sorted array?"], check=True, timeout=20)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(aiff), "-ar", "16000", "-ac", "1", "-f", "s16le", str(pcm)], check=True, timeout=20)
        capture = helpers / "socket_stream_audio_stream"
        capture.write_text(f"#!/bin/sh\ncat {shlex.quote(str(pcm))}\ndd if=/dev/zero bs=32000 count=2 2>/dev/null\nexec sleep 45\n")
        capture.chmod(0o700)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "SOCKET_STREAM_HOME": str(root),
               "SOCKET_STREAM_CONFIG": str(root / "no-config.json")}
        sessions = []
        try:
            for _ in range(2):
                p = subprocess.Popen([str(cli), "audio-live", "--authorized", "--stt", "embedded", "--export-transcript", "--provider", "mock"],
                                     env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                events = queue.Queue()
                sessions.append((p, events))
                threading.Thread(target=read_events, args=(p.stdout, events), daemon=True).start()
            workers = []
            for p, events in sessions:
                deadline = time.monotonic() + 35
                transcript = answer = False
                while not (transcript and answer):
                    event = events.get(timeout=max(0.01, deadline - time.monotonic()))
                    assert event and event["type"] != "error", event
                    transcript |= event["type"] == "transcript_final" and "binary search" in event.get("text", "").lower()
                    answer |= event["type"] == "answer_completed"
                children = [pid for pid, (parent, command) in processes().items()
                            if parent == p.pid and Path(command).name == worker.name]
                assert len(children) == 1, children
                workers.extend(children)
            for index, (p, _) in enumerate(sessions):
                p.stdin.write("stop\n")
                p.stdin.flush()
                assert p.wait(timeout=5) == 0
                current = processes()
                assert workers[index] not in current, "owned worker survived Stop"
                if index == 0:
                    assert current.get(workers[1], (None,))[0] == sessions[1][0].pid, "Stop affected another SocketStream session"
                if hex_pid:
                    assert current.get(hex_pid) == hex_process, "Stop affected Hex"
            print(json.dumps({"result": "passed", "packaged_sessions": 2, "input": "generated PCM", "provider": "mock",
                              "hex_coexistence": "passed" if hex_pid else "not_requested", "hardware_capture": "not_tested"}))
        finally:
            for p, _ in sessions:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait(timeout=5)
                p.stdin.close()
                p.stdout.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--hex-pid", type=int)
    args = parser.parse_args()
    check(args.app.resolve(strict=True), args.hex_pid)
