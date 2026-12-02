#!/usr/bin/env python3
"""Opt-in simultaneous native audio + screen acceptance check (Linux).

Runs ONE `audio-live --read-screen` session that at the same time:
  * reads a real Chrome fixture window through a private AT-SPI bus with a
    pinned unique window identity (text tree only; no OCR, portal or pixels),
  * captures generated spoken questions from an owned PipeWire null-sink
    monitor using real Moonshine transcription (never a microphone, never the
    default sink),
  * answers both the screen question and the spoken questions through a local
    loopback OpenAI-compatible provider only.

The private bus contains only the owned browser window, so no other desktop
content is reachable. Run --self-test for local guards that need no display,
browser, capture or provider.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import native_browser_screen_lab as lab

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = lab.HTML
ORACLE = lab.ORACLE
CLIP_PATTERN = re.compile(r"const audioClips = (\{[^\n]*\});")
SCREEN_MARKERS = ("What is 17 + 8?", "Session code: MARIGOLD-42")
SPEECH_MARKERS = {"audio-only": ("binary", "search"), "audio-and-text": ("apples",)}
FIXTURE_TITLE = "Floaty Generated Screen Lab"
CHROME_FLAGS = [
    "--ozone-platform=wayland", "--force-renderer-accessibility",
    "--user-data-dir={root}/chrome-profile", "--no-first-run", "--no-default-browser-check",
    "--disable-session-crashed-bubble", "--hide-crash-restore-bubble",
    "--disable-background-networking", "--disable-component-update", "--disable-sync",
    "--disable-extensions", "--disable-breakpad", "--disable-crash-reporter",
    "--window-size=1200,1000", "--profile-directory=Default", "--password-store=basic",
]


def load_clips():
    text = FIXTURE.read_text(encoding="utf-8")
    match = CLIP_PATTERN.search(text)
    lab.require(match is not None, "audio_clip_fixture_missing")
    clips = json.loads(match.group(1))
    lab.require(set(clips) == set(SPEECH_MARKERS), "audio_clip_fixture_set_changed")
    decoded = {}
    for name, value in clips.items():
        prefix, encoded = value.split(",", 1)
        lab.require(prefix == "data:audio/ogg;base64", "audio_clip_prefix_invalid")
        payload = base64.b64decode(encoded, validate=True)
        lab.require(payload.startswith(b"OggS") and len(payload) > 4096, "audio_clip_payload_invalid")
        decoded[name] = payload
    return decoded


def descendant_pids(root_pid):
    """All live PIDs descending from root_pid, including root_pid itself."""
    children = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/" + entry + "/stat", encoding="utf-8", errors="replace") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            children.setdefault(int(fields[1]), []).append(int(entry))
        except (OSError, ValueError, IndexError):
            continue
    seen, stack = set(), [root_pid]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(children.get(pid, []))
    return seen


def pulse_source_outputs(pactl, environment):
    """Recording clients as (pid, source-name); pid-less clients are skipped.

    `pactl list short source-outputs` reports the pulse *client index* in its
    second column, not a process id, so the full listing's
    `application.process.id` property is the only reliable PID mapping.
    """
    def run(*command):
        return subprocess.check_output(
            [str(pactl), *command], env=environment, text=True,
            stderr=subprocess.DEVNULL, timeout=6)

    sources = {}
    for line in run("list", "short", "sources").splitlines():
        parts = line.split()
        if len(parts) > 1:
            sources[parts[0]] = parts[1]
    result = []
    for block in re.split(r"(?=Source Output #)", run("list", "source-outputs")):
        if not block.startswith("Source Output #"):
            continue
        pid_match = re.search(r'application\.process\.id = "(\d+)"', block)
        source_match = re.search(r"^\tSource: (\S+)$", block, re.MULTILINE)
        if not pid_match or not source_match:
            continue
        index = source_match.group(1)
        result.append((int(pid_match.group(1)),
                       sources.get(index) if index in sources else index))
    return result


class EventLog:
    """Thread-safe append-only JSON event log with snapshot-based waits."""

    def __init__(self, process):
        self.items = []
        self.condition = threading.Condition()
        self.closed = False
        self.counts = {}
        threading.Thread(target=self._consume, args=(process,), daemon=True).start()

    def _consume(self, process):
        try:
            for line in process.stdout:
                lab.require(len(line) <= 131_072, "native_cli_large_event")
                event = json.loads(line)
                with self.condition:
                    kind = event.get("type", "unknown")
                    self.counts[kind] = min(100_000, self.counts.get(kind, 0) + 1)
                    self.items.append(event)
                    self.condition.notify_all()
        except Exception:
            pass
        finally:
            with self.condition:
                self.closed = True
                self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return list(self.items)

    def wait_until(self, check, timeout):
        deadline = time.monotonic() + timeout
        while True:
            result = check(self.snapshot())
            if result:
                return result
            with self.condition:
                if self.closed:
                    return check(self.snapshot())
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(min(remaining, 0.25))


class PulseSampler:
    """Records default sink and every source-output (recording) every 0.5s."""

    def __init__(self, pactl, environment, own_pid):
        self.pactl = str(pactl)
        self.environment = environment
        self.own_pid = own_pid
        self.samples = []
        self.failures = []
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def pulse(self, *command):
        return subprocess.check_output(
            [self.pactl, *command], env=self.environment, text=True,
            stderr=subprocess.DEVNULL, timeout=6).strip()

    def _run(self):
        while not self.stopped.is_set():
            sample = {"time": time.monotonic()}
            try:
                sample["default_sink"] = self.pulse("get-default-sink")
                ours = descendant_pids(self.own_pid)
                sample["source_outputs"] = [
                    {"pid": pid, "source": name, "ours": pid in ours}
                    for pid, name in pulse_source_outputs(self.pactl, self.environment)]
            except (subprocess.SubprocessError, OSError, ValueError) as exc:
                self.failures.append(type(exc).__name__ + ": " + str(exc)[:120])
            with _SAMPLER_LOCK:
                self.samples.append(sample)
            self.stopped.wait(0.5)

    def join(self, timeout=4):
        self.stopped.set()
        self.thread.join(timeout)

    def snapshot(self):
        with _SAMPLER_LOCK:
            return list(self.samples)


_SAMPLER_LOCK = threading.Lock()


def wait_for_capture(pactl, environment, cli_pid, monitor, present, timeout):
    """Poll until our CLI tree holds (present) or releases (!present) a recording."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ours = [name for pid, name in pulse_source_outputs(pactl, environment)
                if pid in descendant_pids(cli_pid)]
        if present and ours and all(name == monitor for name in ours):
            return True
        if not present and not ours:
            return True
        time.sleep(0.25)
    return False


def play_clip(environment, clip_path, sink):
    return subprocess.Popen(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-re",
         "-i", str(clip_path), "-f", "pulse", "-device", sink,
         "floaty-combined-practice"],
        env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def self_test(report):
    clips = load_clips()
    report["clips"] = {name: len(payload) for name, payload in sorted(clips.items())}
    lab.require(all(payload.startswith(b"OggS") for payload in clips.values()), "clip_ogg_invalid")
    oracle = json.loads(ORACLE.read_text(encoding="utf-8"))
    baseline = next(case for case in oracle["cases"] if case["id"] == "baseline")
    readable = " ".join(baseline["initial"]["readable_markers"])
    lab.require(all(marker in readable for marker in SCREEN_MARKERS), "oracle_markers_moved")
    lab.require(FIXTURE.read_text(encoding="utf-8").count("const audioClips") == 1,
                "audio_clip_declaration_changed")
    lab.require(os.getpid() in descendant_pids(os.getpid()), "descendant_pids_incomplete")
    lab.require(1 not in descendant_pids(os.getpid()) or 1 == os.getpid(),
                "descendant_pids_ancestor_leak")
    report["self_test_checks"] = 6
    report["success"] = True


def worker(args, report):
    root = Path(args.private_root)
    lab.require(root.name.startswith("floaty-combined-audio-") and root.stat().st_uid == os.geteuid()
                and root.stat().st_mode & 0o077 == 0, "private_runtime_invalid")
    lab.require(os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").startswith("unix:")
                and not os.environ.get("DISPLAY")
                and Path(os.environ["XDG_RUNTIME_DIR"]).parent == root,
                "private_worker_environment_invalid")
    lab.require(args.sink_suffix and re.fullmatch(r"[a-z0-9]{4,16}", args.sink_suffix),
                "sink_suffix_invalid")
    environment = dict(os.environ)
    environment["PULSE_SERVER"] = args.pulse_server
    environment.setdefault("PATH", os.defpath)
    clips = load_clips()
    clip_paths = {}
    for name, payload in clips.items():
        path = root / (name + ".ogg")
        path.write_bytes(payload)
        clip_paths[name] = path

    launcher = chrome = process = provider = server = thread = sampler = None
    module = None
    sink = "floaty_combined_" + re.sub(r"[^a-z0-9]", "", args.sink_suffix.lower())
    events = None
    playback = None
    try:
        report["phase"] = "private_a11y_start"
        launcher = subprocess.Popen(
            [lab.LAUNCHER, "--launch-immediately", "--a11y=1", "--screen-reader=0"],
            env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            start_new_session=True)
        environment["AT_SPI_BUS_ADDRESS"] = lab.private_a11y_address(launcher)
        lab.require(lab.read_helper(environment, "windows") == [], "private_bus_not_empty_before_browser")

        report["phase"] = "fixture_http"
        server, thread, url = lab.serve_fixture()
        url += "?case=baseline"
        report["fixture_http"] = lab.verify_fixture_http(url)

        report["phase"] = "owned_chrome_start"
        flags = [flag.replace("{root}", str(root)) for flag in CHROME_FLAGS]
        chrome = subprocess.Popen(
            [args.chrome, *flags, url], env=environment, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, start_new_session=True)
        lab.OwnedDiagnostics(chrome, root, "chrome")

        report["phase"] = "fixture_window_pin"
        deadline = time.monotonic() + 90
        window = None
        while time.monotonic() < deadline:
            windows = lab.read_helper(environment, "windows")
            matches = [entry for entry in windows
                       if FIXTURE_TITLE in entry.get("title", "")]
            if matches:
                lab.require(len(matches) == 1, "multiple_fixture_windows")
                window = matches[0]
                report["private_bus_windows"] = len(windows)
                report["private_bus_applications"] = sorted(
                    {entry.get("application", "") for entry in windows})
                lab.require(all("chrome" in entry.get("application", "").lower()
                                for entry in windows), "non_browser_window_on_private_bus")
                break
            lab.require(chrome.poll() is None, "chrome_exited_before_fixture_window")
            time.sleep(2)
        lab.require(window is not None, "fixture_window_timeout")
        environment["SOCKET_STREAM_ATSPI_TARGET"] = window["id"]
        report["pinned_window_title"] = window["title"]

        report["phase"] = "fixture_tree_probe"
        tree = lab.read_helper(environment)
        blob = json.dumps(tree, ensure_ascii=False)
        lab.require(all(marker in blob for marker in SCREEN_MARKERS),
                    "fixture_markers_missing_from_atspi_tree")
        report["fixture_tree_markers_verified"] = list(SCREEN_MARKERS)
        report["real_chrome_atspi"] = True

        report["phase"] = "owned_null_sink"
        monitor = sink + ".monitor"
        module = create_null_sink(args.pactl, environment, sink, report)

        report["phase"] = "loopback_provider"
        import test_incremental_screen_e2e as fixtures
        provider = fixtures.Provider()
        cli_env = dict(
            environment,
            SOCKET_STREAM_BASE_URL="http://127.0.0.1:" + str(provider.server.server_port) + "/v1",
            SOCKET_STREAM_MODEL="fixture-model", SOCKET_STREAM_API_KEY="")
        started = time.monotonic()
        process = subprocess.Popen(
            [str(args.cli), "audio-live", "--authorized", "--source", "system",
             "--device", monitor, "--stt", "moonshine", "--speaker-role", "practice",
             "--provider", "openai-compatible", "--read-screen", "--read-interval", "2"],
            env=cli_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=True)
        events = EventLog(process)
        sampler = PulseSampler(args.pactl, environment, process.pid)
        sampler.thread.start()

        def mark(name, since):
            report.setdefault("phases", {})[name] = round(time.monotonic() - since, 2)

        def answered(prefix):
            return any(event.get("type") == "answer_completed"
                       and str(event.get("request_id", "")).startswith(prefix)
                       for event in events.snapshot())

        def heard(marker_words):
            joined = " ".join(str(event.get("text", ""))
                              for event in events.snapshot()
                              if event.get("type") == "transcript_updated").lower()
            return all(word in joined for word in marker_words)

        t0 = time.monotonic()
        lab.require(events.wait_until(
            lambda items: any(e.get("type") == "session_started" for e in items), 30),
            "session_start_timeout")
        mark("session_started", t0)

        t0 = time.monotonic()
        lab.require(wait_for_capture(args.pactl, environment, process.pid, monitor,
                                     True, 40), "capture_did_not_start")
        mark("capture_started", t0)

        t0 = time.monotonic()
        screen_read = events.wait_until(
            lambda items: next((e for e in items if e.get("type") == "screen_read"
                                and e.get("status") == "ok"
                                and all(marker in str(e.get("text", ""))
                                        for marker in SCREEN_MARKERS)), None), 45)
        lab.require(screen_read is not None, "screen_read_markers_timeout")
        lab.require(screen_read.get("source") == "accessibility",
                    "screen_read_source:" + str(screen_read.get("source")))
        mark("screen_read_ok", t0)

        t0 = time.monotonic()
        if not events.wait_until(lambda items: answered("manual-"), 45):
            # The automatic stability trigger is allowed to be conservative:
            # an explicit typed question still carries the pinned screen tree.
            process.stdin.write("question What is 17 + 8?\n")
            process.stdin.flush()
            lab.require(events.wait_until(lambda items: answered("manual-"), 30),
                        "screen_answer_timeout")
            report["screen_turn"] = "manual_fallback"
        else:
            report["screen_turn"] = "automatic"
        mark("screen_answer", t0)

        t0 = time.monotonic()
        playback = play_clip(environment, clip_paths["audio-only"], sink)
        lab.require(playback.wait(timeout=15) == 0, "spoken_playback_failed")
        playback = None
        lab.require(events.wait_until(lambda items: heard(SPEECH_MARKERS["audio-only"]), 40),
                    "spoken_transcript_timeout")
        lab.require(events.wait_until(lambda items: answered("spoken-"), 45),
                    "spoken_answer_timeout")
        mark("spoken_answer", t0)
        report["clip1_played_during_screen_session"] = True

        t0 = time.monotonic()
        process.stdin.write("pause\n")
        process.stdin.flush()
        lab.require(events.wait_until(
            lambda items: any(e.get("type") == "session_paused" for e in items), 10),
            "pause_timeout")
        lab.require(wait_for_capture(args.pactl, environment, process.pid, monitor,
                                     False, 5), "capture_kept_running_while_paused")
        pause_at = time.monotonic()
        quiet_from = len(events.snapshot())
        time.sleep(4)
        lab.require(len(events.snapshot()) == quiet_from, "events_published_while_paused")
        mark("pause_verified", t0)

        t0 = time.monotonic()
        resume_at = time.monotonic()
        process.stdin.write("resume\n")
        process.stdin.flush()
        lab.require(events.wait_until(
            lambda items: any(e.get("type") == "session_resumed" for e in items), 10),
            "resume_timeout")
        lab.require(wait_for_capture(args.pactl, environment, process.pid, monitor,
                                     True, 40), "capture_did_not_restart_after_resume")
        mark("resume_capture_restart", t0)

        t0 = time.monotonic()
        spoken_before = sum(1 for e in events.snapshot()
                            if e.get("type") == "answer_completed"
                            and str(e.get("request_id", "")).startswith("spoken-"))
        lab.require(spoken_before == 1, "unexpected_spoken_count_before_resume")
        playback = play_clip(environment, clip_paths["audio-and-text"], sink)
        lab.require(playback.wait(timeout=15) == 0, "second_playback_failed")
        playback = None
        lab.require(events.wait_until(lambda items: heard(SPEECH_MARKERS["audio-and-text"]), 40),
                    "second_spoken_transcript_timeout")
        lab.require(events.wait_until(
            lambda items: sum(1 for e in items if e.get("type") == "answer_completed"
                              and str(e.get("request_id", "")).startswith("spoken-"))
            > spoken_before, 45), "second_spoken_answer_timeout")
        spoken_ids = sorted({str(e.get("request_id", "")) for e in events.snapshot()
                             if e.get("type") == "answer_completed"
                             and str(e.get("request_id", "")).startswith("spoken-")})
        lab.require(len(spoken_ids) == 2, "spoken_answer_count_after_resume")
        manual_answers = sum(1 for e in events.snapshot()
                             if e.get("type") == "answer_completed"
                             and str(e.get("request_id", "")).startswith("manual-"))
        lab.require(manual_answers == 1, "screen_answer_duplicated_after_resume")
        mark("post_resume_spoken_answer", t0)

        t0 = time.monotonic()
        process.stdin.write("stop\n")
        process.stdin.flush()
        lab.require(events.wait_until(
            lambda items: any(e.get("type") == "session_stopped" for e in items), 10),
            "stop_timeout")
        lab.require(process.wait(timeout=10) == 0, "cli_exit_code_nonzero")
        stopped_at = len(events.snapshot())
        time.sleep(1.5)
        trailing = events.snapshot()[stopped_at:]
        lab.require(not trailing, "events_published_after_session_stopped")
        mark("stopped", t0)
        report["cli_exit_code"] = 0

        report["phase"] = "event_assertions"
        snapshot = events.snapshot()
        errors = [event for event in snapshot if event.get("type") == "error"]
        lab.require(not errors, "cli_reported_error:" + str(
            [e.get("text") or e.get("content") for e in errors[:3]])[:200])
        ok_reads = [event for event in snapshot if event.get("type") == "screen_read"
                    and event.get("status") == "ok"]
        lab.require(ok_reads and all(event.get("source") == "accessibility"
                                     for event in ok_reads),
                    "screen_read_source_not_accessibility:" + str(
                        sorted({str(e.get("source")) for e in ok_reads})))
        forbidden_sources = {"ocr", "portal", "screenshot", "region", "pixel", "vision"}
        lab.require(not any(event.get("source") in forbidden_sources for event in snapshot),
                    "ocr_or_portal_source_event")
        questions = [event for event in snapshot if event.get("type") == "question_detected"]
        screen_questions = [e for e in questions
                            if str(e.get("request_id", "")).startswith("manual-")]
        spoken_questions = [e for e in questions
                            if str(e.get("request_id", "")).startswith("spoken-")]
        lab.require(len(screen_questions) == 1
                    and screen_questions[0].get("source") == "accessibility",
                    "screen_question_event_invalid:" + str(
                        [e.get("source") for e in screen_questions]))
        lab.require(len(spoken_questions) == 2
                    and all(e.get("source") == "playback" for e in spoken_questions),
                    "spoken_question_events_invalid")
        lab.require(sum(1 for e in snapshot if e.get("type") == "ai_input") >= 3,
                    "ai_input_events_missing")
        lab.require(not any(e.get("type") == "answer_cancelled" for e in snapshot),
                    "answer_cancelled_during_session")
        report["cli_event_counts"] = dict(events.counts)
        report["screen_question_count"] = len(screen_questions)
        report["spoken_question_count"] = len(spoken_questions)

        report["phase"] = "provider_assertions"
        requests = provider.requests
        lab.require(len(requests) >= 3, "provider_request_count")
        bodies = [json.dumps(request, ensure_ascii=False) for request in requests]
        lab.require(all(marker in bodies[0] for marker in SCREEN_MARKERS),
                    "screen_request_missing_fixture_markers")
        lab.require(all(marker in bodies[0] for marker in ("17", "8")),
                    "screen_request_missing_question")
        lab.require(all(word in bodies[1].lower() for word in SPEECH_MARKERS["audio-only"]),
                    "spoken_request_missing_transcript")
        lab.require(all(word in bodies[2].lower() for word in SPEECH_MARKERS["audio-and-text"]),
                    "second_spoken_request_missing_transcript")
        lab.require(not any("image_url" in body or "data:image" in body or "base64" in body
                            for body in bodies), "vision_or_image_payload_sent")
        lab.require(all(any(marker in body for marker in
                            ("MARIGOLD-42", "binary search", "apples")) for body in bodies),
                    "provider_request_outside_fixture_scope")
        report["provider_request_count"] = len(requests)

        report["phase"] = "audio_boundary_assertions"
        sampler.join()
        samples = sampler.snapshot()
        lab.require(samples, "pulse_sampler_produced_no_samples")
        lab.require(not sampler.failures, "pulse_sampler_failures:" + str(sampler.failures[:2]))
        lab.require(all(sample.get("default_sink") == report["default_sink_before"]
                        for sample in samples), "default_sink_changed_during_run")
        outputs = [output for sample in samples
                   for output in sample.get("source_outputs", [])]
        physical = sorted({output["source"] for output in outputs
                           if output["source"].startswith("alsa_input")})
        lab.require(not physical, "physical_microphone_used:" + str(physical))
        wrong_ours = sorted({output["source"] for output in outputs
                             if output["ours"] and output["source"] != monitor})
        lab.require(not wrong_ours, "session_read_non_owned_source:" + str(wrong_ours))
        held_ours = [output for sample in samples
                     for output in sample.get("source_outputs", [])
                     if output["ours"] and output["source"] == monitor]
        lab.require(held_ours, "owned_monitor_never_recorded")
        during_pause = [output for sample in samples
                        for output in sample.get("source_outputs", [])
                        if pause_at <= sample["time"] <= resume_at and output["ours"]]
        lab.require(not during_pause, "capture_active_during_pause")
        report["physical_microphone_used"] = False
        report["default_sink_unchanged"] = True
        report["owned_monitor_recorded"] = True
        report["pulse_samples"] = len(samples)
        report["success"] = True
        report["phase"] = "complete"
    finally:
        report.setdefault("cli_event_counts", events.counts if events is not None else {})
        if playback is not None and playback.poll() is None:
            playback.terminate()
            try:
                playback.wait(timeout=5)
            except subprocess.TimeoutExpired:
                playback.kill()
                playback.wait(timeout=3)
        if process is not None and process.poll() is None:
            try:
                process.stdin.write("stop\n")
                process.stdin.flush()
                process.wait(timeout=8)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                lab.stop_owned(process, grace=5)
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
        if sampler is not None:
            sampler.join()
        actions = []
        if chrome is not None:
            actions.append(("chrome_stop", lambda: lab.stop_owned(chrome, grace=8)))
        if launcher is not None:
            actions.append(("atspi_launcher_stop", lambda: lab.stop_owned(launcher, grace=5)))
        if server is not None:
            actions.extend([
                ("fixture_server_shutdown", server.shutdown),
                ("fixture_server_close", server.server_close),
                ("fixture_server_thread", lambda: thread.join(timeout=3))])
        if provider is not None:
            actions.append(("provider_close", provider.close))
        failures = lab.cleanup_owned(actions)
        if module is not None and str(module).isdecimal():
            try:
                pulse = subprocess.run(
                    [str(args.pactl), "unload-module", str(module)], env=environment,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6)
                report["owned_sink_removed"] = pulse.returncode == 0 and not sink_present(
                    args.pactl, environment, sink)
            except (subprocess.SubprocessError, OSError):
                report["owned_sink_removed"] = False
        if not report.get("owned_sink_removed", False):
            report["owned_sink_removed"] = False
            report["success"] = False
        if failures:
            report["cleanup_failures"] = failures
            report["success"] = False


def sink_present(pactl, environment, sink):
    try:
        rows = subprocess.check_output(
            [str(pactl), "list", "short", "sinks"], env=environment, text=True,
            stderr=subprocess.DEVNULL, timeout=6)
    except (subprocess.SubprocessError, OSError):
        return True
    return any(line.split()[1] == sink for line in rows.splitlines()
               if len(line.split()) > 1)


def create_null_sink(pactl, environment, sink, report):
    """Create the owned null sink; never let it become the default device."""
    def pulse(*command):
        return subprocess.check_output(
            [str(pactl), *command], env=environment, text=True,
            stderr=subprocess.DEVNULL, timeout=6).strip()

    default_before = pulse("get-default-sink")
    report["default_sink_before"] = default_before
    module = pulse("load-module", "module-null-sink", "sink_name=" + sink,
                   "rate=48000", "channels=2")
    lab.require(module.isdecimal(), "invalid_owned_module_id")
    if pulse("get-default-sink") == sink:
        pulse("set-default-sink", default_before)
    lab.require(pulse("get-default-sink") == default_before,
                "default_sink_changed_on_sink_create")
    monitor = sink + ".monitor"
    lab.require(any(line.split()[1] == monitor
                    for line in pulse("list", "short", "sources").splitlines()
                    if len(line.split()) > 1), "owned_monitor_missing")
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--pactl", type=Path)
    parser.add_argument("--display-socket", type=Path)
    parser.add_argument("--output", type=Path, help="optional path for the JSON report")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--private-root", help=argparse.SUPPRESS)
    parser.add_argument("--pulse-server", help=argparse.SUPPRESS)
    parser.add_argument("--sink-suffix", help=argparse.SUPPRESS)
    args = parser.parse_args()
    report = {"schema": 1, "test": "native_combined_audio_screen", "success": False,
              "external_ai": False, "loopback_provider": True, "real_chrome_atspi": False,
              "real_moonshine_stt": True, "owned_null_sink_only": True,
              "physical_microphone_used": None, "ocr_or_portal_used": False,
              "vision_payloads_sent": False, "only_generated_html": True,
              "screenshots_taken": False}
    try:
        lab.require(sys.platform.startswith("linux"), "linux_required")
        if args.self_test:
            self_test(report)
        else:
            lab.require(os.geteuid() != 0, "run_as_logged_in_nonroot_user")
            lab.require(args.chrome and args.chrome.is_absolute() and args.chrome.is_file()
                        and os.access(args.chrome, os.X_OK), "chrome_binary_invalid")
            with args.chrome.open("rb") as source:
                lab.require(source.read(4) == b"\x7fELF", "use_chrome_elf_not_mime_wrapper")
            lab.require(args.cli and args.cli.is_absolute() and args.cli.is_file()
                        and os.access(args.cli, os.X_OK), "cli_binary_invalid")
            lab.require(args.pactl and args.pactl.is_absolute() and args.pactl.is_file(),
                        "pactl_binary_invalid")
            lab.require(args.display_socket and args.display_socket.is_absolute()
                        and stat.S_ISSOCK(args.display_socket.stat().st_mode)
                        and args.display_socket.stat().st_uid == os.geteuid(),
                        "owned_wayland_socket_required")
            report["uid"] = os.geteuid()
            report["fixture_sha256"] = lab.sha256(FIXTURE)
            report["cli_sha256"] = lab.sha256(args.cli)
            if args.worker:
                worker(args, report)
            else:
                runtime = os.environ.get("XDG_RUNTIME_DIR", "")
                pulse_native = Path(runtime) / "pulse" / "native"
                lab.require(pulse_native.exists()
                            and stat.S_ISSOCK(pulse_native.stat().st_mode),
                            "pulse_native_socket_missing")
                lab.require(shutil.which("dbus-run-session") and Path(lab.LAUNCHER).is_file(),
                            "native_dependency_missing")
                lab.require(shutil.which("ffmpeg"), "ffmpeg_missing")
                with tempfile.TemporaryDirectory(prefix="floaty-combined-audio-") as temporary:
                    root = Path(temporary)
                    root.chmod(0o700)
                    for name in ("runtime", "config", "data", "cache", "tmp"):
                        (root / name).mkdir(mode=0o700)
                    environment = lab.isolated_environment(root, args.display_socket)
                    environment["PULSE_SERVER"] = "unix:" + str(pulse_native)
                    arguments = [
                        shutil.which("dbus-run-session"), "--", "/usr/bin/python3",
                        str(Path(__file__).resolve()), "--worker", "--private-root", str(root),
                        "--chrome", str(args.chrome), "--cli", str(args.cli),
                        "--pactl", str(args.pactl), "--display-socket", str(args.display_socket),
                        "--pulse-server", environment["PULSE_SERVER"],
                        "--sink-suffix", os.urandom(4).hex()]
                    process = subprocess.Popen(
                        arguments, env=environment, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, text=True, start_new_session=True)
                    try:
                        output, _ = process.communicate(timeout=420)
                        lab.require(len(output) <= 262_144, "worker_report_too_large")
                        report = json.loads(output)
                    finally:
                        lab.stop_owned(process, grace=20)
    except lab.LabFailure as error:
        report["success"] = False
        code = str(error)
        report["failure_code"] = code if re.fullmatch(r"[\x20-\x7e]{1,300}", code) \
            else "native_check_failed"
    except KeyboardInterrupt:
        report["success"] = False
        report["failure_code"] = "cancelled"
    except Exception as error:
        report["success"] = False
        report["failure_code"] = "native_harness_failed"
        report["failure_type"] = type(error).__name__ + ": " + str(error)[:200]
    text = json.dumps(report, sort_keys=True, indent=2)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report.get("success") else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda _signum, _frame: (_ for _ in ()).throw(KeyboardInterrupt()))
    raise SystemExit(main())
