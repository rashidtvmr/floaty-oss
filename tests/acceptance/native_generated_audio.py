#!/usr/bin/env python3
"""Opt-in Linux audio QA: generated speech -> owned null sink -> real CLI.

Uses the actual Pulse-compatible PipeWire capture path and bundled Moonshine
model. Only a newly created named null sink/monitor is used; never capture the
default playback device or microphone. The mixed case supplies a synthetic
accessibility tree, not personal desktop content. All answers use Mock.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/screen-reading-lab.html"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--pactl", type=Path, required=True)
    args = parser.parse_args()
    require(args.cli.is_absolute() and args.cli.is_file(), "explicit CLI required")
    require(args.pactl.is_absolute() and args.pactl.is_file(), "explicit pactl required")
    clips = json.loads(re.search(r"const audioClips = (\{[^\n]*\});", FIXTURE.read_text())[1])
    sink = "floaty_qa_" + secrets.token_hex(6)
    report = {"generated_only": True, "real_audio_device_path": True, "mock_provider": True,
              "physical_microphone_used": False, "actual_desktop_screen_read": False,
              "cases": [], "passed": False, "owned_sink_removed": False}
    module = None

    def pulse(*command):
        return subprocess.check_output([str(args.pactl), *command], text=True,
                                       stderr=subprocess.DEVNULL, timeout=6).strip()

    def monitor_index():
        matches = [line.split() for line in pulse("list", "short", "sources").splitlines()]
        return next((parts[0] for parts in matches if len(parts) > 1 and parts[1] == sink + ".monitor"), None)

    def run_case(root, case, mixed):
        clip = root / (case + ".ogg")
        prefix, encoded = clips[case].split(",", 1)
        require(prefix == "data:audio/ogg;base64", "invalid audio fixture")
        clip.write_bytes(base64.b64decode(encoded, validate=True))
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                                                 "PULSE_SERVER", "LD_LIBRARY_PATH") if key in os.environ}
        env.update(HOME=str(root), SOCKET_STREAM_HOME=str(root), SOCKET_STREAM_CONFIG=str(root / "config.json"),
                   XDG_CONFIG_HOME=str(root / "config"), XDG_DATA_HOME=str(root / "data"), XDG_CACHE_HOME=str(root / "cache"))
        cli_args = [str(args.cli), "audio-live", "--authorized", "--source", "system", "--device", sink + ".monitor",
                    "--stt", "moonshine", "--speaker-role", "practice", "--provider", "mock"]
        if mixed:
            target = '[":1.55","/generated"]'
            env["SOCKET_STREAM_ATSPI_TARGET"] = target
            tree = {"schema": 1, "source": "atspi", "window_id": target, "nodes": [
                {"id": 1, "parent": None, "role": "paragraph", "text": "Red apples: 12; Green apples: 8", "focused": True}]}
            (root / "scripts/linux-accessibility.py").write_text("import json\nprint(" + repr(json.dumps(tree)) + ")\n")
            cli_args += ["--read-screen", "--read-interval", "2"]
        process = subprocess.Popen(cli_args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        events = queue.Queue(maxsize=2048)
        seen = []
        playback = None

        def read():
            try:
                for line in process.stdout:
                    events.put(json.loads(line), timeout=2)
            finally:
                try:
                    events.put(None, timeout=1)
                except queue.Full:
                    pass

        threading.Thread(target=read, daemon=True).start()
        try:
            deadline = time.monotonic() + 35
            source_index = monitor_index()
            require(source_index is not None, "owned monitor not present")
            while time.monotonic() < deadline:
                outputs = [line.split() for line in pulse("list", "short", "source-outputs").splitlines()]
                if any(len(parts) > 1 and parts[1] == source_index for parts in outputs):
                    break
                require(process.poll() is None, "CLI exited before capture opened")
                time.sleep(.2)
            else:
                raise RuntimeError("owned monitor capture did not start")
            if mixed:
                # Wait for the actual CLI's screen reader to acknowledge the
                # synthetic data before the separately recorded question.
                until = time.monotonic() + 10
                while time.monotonic() < until:
                    event = events.get(timeout=max(.1, until - time.monotonic()))
                    require(event is not None and event["type"] != "error", "mixed screen unavailable")
                    seen.append(event)
                    if event["type"] == "screen_read" and event.get("status") == "ok":
                        break
                else:
                    raise RuntimeError("mixed screen read timeout")
            playback = subprocess.Popen(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-re", "-i", str(clip),
                                         "-f", "pulse", "-device", sink, "floaty-generated-practice"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 35
            answered = False
            while time.monotonic() < deadline:
                event = events.get(timeout=max(.1, deadline - time.monotonic()))
                require(event is not None and event["type"] != "error", "audio CLI error or early exit")
                seen.append(event)
                if event["type"] == "answer_completed" and str(event.get("request_id", "")).startswith("spoken-"):
                    answered = True
                    break
            require(answered, "spoken answer did not complete")
            require(playback.wait(timeout=12) == 0, "generated playback failed")
            heard = " ".join(str(event.get("text", "")) for event in seen if event["type"] == "transcript_updated").lower()
            ai_input = " ".join(str(event.get("text", "")) for event in seen if event["type"] == "ai_input").lower()
            expected = ("apples",) if mixed else ("binary", "search")
            result = {"case": case, "speech_markers_present": all(word in heard for word in expected),
                      "completed_spoken_answer": answered, "transcript_updates": sum(e["type"] == "transcript_updated" for e in seen),
                      "mixed_screen_data_in_ai_input": all(word in ai_input for word in ("red apples", "green apples", "12", "8")) if mixed else None}
            result["passed"] = result["speech_markers_present"] and answered and (not mixed or result["mixed_screen_data_in_ai_input"])
            return result
        finally:
            if playback is not None and playback.poll() is None:
                playback.terminate()
                playback.wait(timeout=5)
            if process.poll() is None:
                try:
                    process.stdin.write("stop\n")
                    process.stdin.flush()
                    process.wait(timeout=8)
                except (OSError, subprocess.TimeoutExpired):
                    process.terminate()
                    process.wait(timeout=8)
            process.stdin.close()
            process.stdout.close()

    try:
        default_before = pulse("get-default-sink")
        module = pulse("load-module", "module-null-sink", "sink_name=" + sink, "rate=48000", "channels=2")
        require(module.isdecimal(), "invalid owned module ID")
        if pulse("get-default-sink") == sink:
            pulse("set-default-sink", default_before)
        require(pulse("get-default-sink") == default_before, "default playback changed unexpectedly")
        with tempfile.TemporaryDirectory(prefix="floaty-audio-qa-") as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "Cargo.toml").write_text("[workspace]\n")
            helpers = root / "target/native-helpers"
            helpers.mkdir(parents=True)
            (helpers / "moonshine").symlink_to(ROOT / "target/native-helpers/moonshine", target_is_directory=True)
            for case, mixed in (("audio-only", False), ("audio-and-text", True)):
                report["cases"].append(run_case(root, case, mixed))
        report["passed"] = all(case["passed"] for case in report["cases"])
    except (RuntimeError, subprocess.SubprocessError, OSError, queue.Empty, ValueError) as exc:
        report["failure"] = type(exc).__name__ + ": " + str(exc)[:160]
    finally:
        if module is not None and module.isdecimal():
            try:
                pulse("unload-module", module)
                report["owned_sink_removed"] = monitor_index() is None
            except (subprocess.SubprocessError, OSError):
                report["passed"] = False
        if not report["owned_sink_removed"]:
            report["passed"] = False
        print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
