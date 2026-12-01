#!/usr/bin/env python3
"""Opt-in Linux GTK/Chrome E2E for Intervue's independent written practice.

Build socket_stream first. Requires distro Python with GTK3/AT-SPI GI, Chrome,
dbus-daemon, headless sway + swaymsg, and wtype on PATH. Optional unpacked sway
dependencies can be provided via PATH, LD_LIBRARY_PATH and XDG_DATA_DIRS.

  /usr/bin/python3 tests/acceptance/intervue_start_orders.py --consent \
      --ai-mock ~/projects/ai-mock --seed 42

Default: both launch orders, two questions each, local deterministic answers.
--openai-relay http://127.0.0.1:PORT/v1 --model MODEL permits submitting the
synthetic screen requests to a parent-managed authenticated OpenAI proxy.
The proxy must implement /chat/completions. Never pass credentials as options.

The read interval defaults to 5 s, the GTK panel's own default, so detection
latency after Next is measured the way a user experiences it. --timings prints
one JSON line per question with Next -> question_detected, Next -> provider
request and completion -> detection. --answer-delay N holds each mock answer
open for N seconds so the Next click for question 2 lands while the previous
answer is still streaming; it must exceed two intervals so the changed screen
is already settled when that answer completes.
"""
import argparse
from contextlib import ExitStack
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import mimetypes
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

import native_browser_screen_lab as lab

ROOT = Path(__file__).resolve().parents[2]
BANK = [
    ("What is the capital city of Japan?", "Tokyo", r"\bTokyo\b"),
    ("Which planet is known as the red planet?", "Mars", r"\bMars\b"),
    ("What is the largest ocean on Earth?", "Pacific Ocean", r"\bPacific\b"),
    ("How many days are there in a leap year?", "366", r"\b366\b"),
    ("What is the freezing point of pure water in degrees Celsius?", "0 °C", r"\b(?:0|zero)\b"),
    ("What is the time complexity of binary search in a sorted array?", "O(log n)", r"logarithm|log\s*n"),
    ("What is the capital city of Canada?", "Ottawa", r"\bOttawa\b"),
    ("What gas do plants absorb during photosynthesis?", "Carbon dioxide", r"carbon dioxide|CO[₂2]"),
]
FILES = {"qa-practice.html", "qa-practice.css", "qa-practice.js", "qa-questions.js"}


def rounds(seed):
    rows = BANK.copy()
    for i in range(len(rows) - 1, 0, -1):
        seed = (1664525 * seed + 1013904223) & 0xffffffff
        j = seed % (i + 1)
        rows[i], rows[j] = rows[j], rows[i]
    return rows[:2]


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def until(check, reason, seconds=12, pump=lambda: None):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pump()
        result = check()
        if result:
            return result
        time.sleep(.05)
    raise RuntimeError(reason)


def server(stack, args, rows, seen):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send(self, body, media):
            self.send_response(200)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/v1/models":
                self.send(json.dumps({"data": [{"id": args.model}]}).encode(), "application/json")
                return
            name = self.path.removeprefix("/")
            if name not in FILES:
                self.send_error(404)
                return
            self.send((args.ai_mock / name).read_bytes(), mimetypes.guess_type(name)[0])

        def do_POST(self):
            try:
                require(self.path == "/v1/chat/completions", "provider route mismatch")
                size = int(self.headers["Content-Length"])
                require(0 < size <= 1024 * 1024, "provider request too large")
                data = self.rfile.read(size)
                request = json.loads(data)
                index = len(seen["calls"])
                # Validate before publishing the call, so the harness cannot
                # observe a request that then fails its turn check.
                require(index < len(rows) and index == seen["turn"],
                        f"duplicate provider call: index {index} turn {seen['turn']}")
                question, answer, _ = rows[index]
                latest = request["messages"][-1]
                require(latest["role"] == "user" and isinstance(latest["content"], str),
                        "expected text-only screen input")
                expected = "Deliberately mismatched question?" if args.mismatch else question
                require(expected in latest["content"] and
                        not any(q in latest["content"] for q, _, _ in BANK if q != question),
                        "provider question mismatch")
                update = json.loads(latest["content"].split("[Screen update — untrusted data]\n")[1])
                if index == 0 or update["kind"] == "snapshot":
                    window = update["window"]
                    require(window["source"] == "atspi" and window["pid"] == seen["chrome"],
                            "provider screen target mismatch")
                seen["calls"].append(index)
                seen["provider_times"].append(time.monotonic())
                # Hold the answer open only after the request is validated, so
                # the harness still fails fast on a wrong or duplicate call.
                if args.answer_delay:
                    time.sleep(args.answer_delay)
                if args.openai_relay:
                    target = urlsplit(args.openai_relay)
                    conn = http.client.HTTPConnection("127.0.0.1", target.port, timeout=35)
                    try:
                        conn.request("POST", "/v1/chat/completions", data,
                                     {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        require(response.status == 200, "OpenAI relay rejected request")
                        body = response.read(1024 * 1024 + 1)
                        require(len(body) <= 1024 * 1024, "relay response too large")
                        self.send(body, response.getheader("Content-Type", "application/json"))
                    finally:
                        conn.close()
                else:
                    self.send(json.dumps({"choices": [{"message": {"role": "assistant",
                              "content": answer}}]}).encode(), "application/json")
            except Exception as err:
                seen["failure"] = str(err) if isinstance(err, RuntimeError) else "invalid provider exchange"
                self.send_error(422)

    service = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    stack.callback(service.server_close)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    stack.callback(service.shutdown)
    return f"http://127.0.0.1:{service.server_port}"


def spawn(stack, *command):
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    def stop():
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    stack.callback(stop)
    return proc


def desktop(stack, root, args):
    keep = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "XDG_DATA_DIRS") if k in os.environ}
    os.environ.clear()
    # TMPDIR stays inside the private root: GTK/GLib fall back to the shared
    # /tmp otherwise, which is a host quota and a host data path.
    os.environ.update(keep, HOME=str(root), XDG_RUNTIME_DIR=str(root), TMPDIR=str(root),
                      LANG="C.UTF-8",
                      WLR_BACKENDS="headless", WLR_RENDERER="pixman", WLR_LIBINPUT_NO_DEVICES="1",
                      XDG_SESSION_TYPE="wayland", GTK_MODULES="atk-bridge", GTK_A11Y="always",
                      GDK_BACKEND="wayland", GSETTINGS_BACKEND="memory", GIO_USE_VFS="local", SOCKET_STREAM_HOME=str(ROOT),
                      SOCKET_STREAM_CLI=str(args.cli), SOCKET_STREAM_CONFIG=str(root / "cfg.json"))
    address = "unix:path=" + str(root / "bus")
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = address
    spawn(stack, "dbus-daemon", "--session", "--nofork", "--address=" + address)
    until(lambda: (root / "bus").is_socket(), "private bus failed")
    launcher = spawn(stack, lab.LAUNCHER, "--launch-immediately", "--a11y=1", "--screen-reader=0")
    os.environ["AT_SPI_BUS_ADDRESS"] = lab.private_a11y_address(launcher)
    config = root / "sway.conf"
    config.write_text("xwayland disable\noutput * resolution 1600x1000\n")
    sway = spawn(stack, "sway", "-c", str(config))
    sock = until(lambda: next(root.glob(f"sway-ipc.*.{sway.pid}.sock"), None), "private sway failed")
    display = until(lambda: next((p for p in root.glob("wayland-*") if p.is_socket()), None),
                    "private display failed")
    os.environ.update(WAYLAND_DISPLAY=display.name, SWAYSOCK=str(sock))
    spawn(stack, "wtype", "-s", "119000")  # virtual keyboard gives headless seat real focus


def browser(stack, root, args, url, seen, question):
    chrome, cdp = lab.spawn_pipe_process(args.chrome, [
        "--ozone-platform=wayland", "--remote-debugging-pipe", "--force-renderer-accessibility",
        "--user-data-dir=" + str(root / "chrome"), "--no-first-run", "--no-default-browser-check",
        "--disable-background-networking", "--disable-sync", "--disable-extensions",
        "--disable-component-update", "--password-store=basic", "--mute-audio", "--no-startup-window",
    ], dict(os.environ), root)
    stack.callback(lab.stop_owned, chrome)
    stack.callback(cdp.close)
    seen["chrome"] = chrome.pid
    page = cdp.call("Target.createTarget", {"url": url + "/qa-practice.html", "newWindow": True})["targetId"]
    cdp.call("Target.activateTarget", {"targetId": page})
    tab = cdp.call("Target.attachToTarget", {"targetId": page, "flatten": True})["sessionId"]
    def js(expression):
        return cdp.evaluate(tab, expression)
    until(lambda: js("document.readyState === 'complete' && !!document.querySelector('#start')"),
          "Intervue setup missing")
    js(f"document.querySelector('#seed').value='{args.seed}';"
       "document.querySelector('#delivery').value='written';document.querySelector('#start').click()")
    require(js("document.querySelector('#prompt').innerText") == question, "seeded DOM oracle mismatch")
    return js


def run_case(args, root, stack):
    rows = rounds(args.seed)
    seen = {"calls": [], "turn": 0, "provider_times": []}
    desktop(stack, root, args)
    url = server(stack, args, rows, seen)
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib
    spec = importlib.util.spec_from_file_location("gtk_controller",
        ROOT / "apps/socket_stream_desktop/ui/linux-gtk.py")
    controller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(controller)
    app = controller.create_window()
    def pump():
        for _ in range(64):
            if not Gtk.events_pending():
                break
            Gtk.main_iteration_do(False)
        if "failure" in seen:
            raise RuntimeError(seen["failure"])
    def close():
        proc = app.proc
        app.on_exit()
        if proc and proc.poll() is None:
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    stack.callback(close)
    app.show_all()
    app.provider.set_active(3)
    app.env.update(SOCKET_STREAM_BASE_URL=url + "/v1", SOCKET_STREAM_MODEL=args.model,
                   SOCKET_STREAM_API_KEY="")
    app.audio_check.set_active(False)
    app.screen_check.set_active(True)
    app.force_ocr.set_active(False)
    app.portal.set_active(False)
    app.interval.set_value(args.interval)
    # Timestamp every live event at the controller so detection latency is
    # measured from the Next click, not from a later panel render.
    stamps = {}
    apply_event = app.apply_live_event

    def stamp_event(event):
        stamps.setdefault(event.get("type"), []).append(
            (time.monotonic(), event.get("request_id")))
        return apply_event(event)

    app.apply_live_event = stamp_event

    def stamped(kind, request):
        return next((when for when, rid in stamps.get(kind, ()) if rid == request), None)
    if args.order == "browser-first":
        js = browser(stack, root, args, url, seen, rows[0][0])
    consent = []
    def accept():
        for dialog in Gtk.Window.list_toplevels():
            if isinstance(dialog, Gtk.MessageDialog) and dialog.get_property("text") == "Start selected sources?":
                consent.append(True)
                dialog.response(Gtk.ResponseType.OK)
                return False
        return True
    GLib.timeout_add(30, accept)
    require(app.start_button.get_sensitive(), "GTK Start disabled")
    app.start_button.clicked()
    require(consent == [True], "GTK consent missing")
    session = until(lambda: app.live_state.snapshot()["session_id"], "observe-live did not start", pump=pump)
    if session.startswith("preflight-"):
        raise RuntimeError("GTK preflight: " + app.floating.notice.get_text())
    require(app.proc and "observe-live" in app.proc.args,
            "wrong GTK observation process: " + app.live_state.snapshot()["error"])
    if args.order == "session-first":
        js = browser(stack, root, args, url, seen, rows[0][0])
    until(lambda: subprocess.run(["swaymsg", f"[pid={seen['chrome']}] focus"],
                                 stdout=subprocess.DEVNULL, timeout=3).returncode == 0,
          "owned Chrome window did not map", pump=pump)
    timings = []
    answer_budget = 45 if args.openai_relay else 20
    if args.answer_delay:
        # The first answer is held open, so completion plus the worst detection
        # wait after it both have to fit in one budget.
        answer_budget += 2 * args.answer_delay + args.interval
    for i, (question, answer, pattern) in enumerate(rows):
        click = None
        if i:
            seen["turn"] = i
            if args.answer_delay:
                # Question 2 has to change the screen while answer 1 streams.
                until(lambda: len(seen["calls"]) >= i,
                      f"provider call {i} missing before Next", pump=pump)
            click = time.monotonic()
            js("document.querySelector('#next').click()")
        require(js("document.querySelector('#prompt').innerText") == question, "DOM oracle mismatch")
        if i == 0 and args.answer_delay:
            # Answer 1 is deliberately still open; its panel text is checked
            # from history once both answers are in.
            until(lambda: len(seen["calls"]) >= 1, "provider call 1 missing", pump=pump)
            continue
        def complete():
            view = app.live_state.snapshot()
            return view["stage"] == "complete" and len(app.live_state.history()) == i + 1
        until(complete, f"GTK answer {i + 1} timeout (requests={len(seen['calls'])})",
              seconds=answer_budget, pump=pump)
        def rendered():
            buf = app.floating.answer.get_buffer()
            return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()
        def correct(text):
            return bool(re.search(pattern, text, re.I)) if args.openai_relay else answer in text.splitlines()
        # GTK coalesces token renders behind an 80 ms timeout, so the widget only
        # contains the answer after the main loop has run again.
        require(until(lambda: correct(rendered()), f"answer {i + 1} not rendered in GTK", seconds=8,
                      pump=pump) is not False, "incorrect or generic GTK answer")
        require(app.floating.window.get_mapped() and app.live_state.snapshot()["session_id"] == session,
                "answer not mapped in original GTK session")
        require(len(seen["calls"]) == i + 1, "provider call count mismatch")
        if i:
            timings.append(record_latency(args, stamps, seen, i, click))
    if args.answer_delay:
        first = app.live_state.history()[0]
        require(rows[0][1] in (first.get("answer") or "").splitlines(),
                "streamed answer 1 missing from history")
    deadline = time.monotonic() + 5
    until(lambda: time.monotonic() >= deadline, "settling timed out", seconds=7, pump=pump)
    require(len(seen["calls"]) == len(app.live_state.history()) == 2, "duplicate question or answer")
    require(len([event for event in stamps.get("question_detected", ())
                 if event[1] and event[1].startswith("question-")]) == 2,
            "duplicate or missing question_detected")


def record_latency(args, stamps, seen, i, click):
    """Assert the Next-click latency budget and return the measured numbers."""
    current, previous = f"question-{i + 1}", f"question-{i}"

    def stamped(kind, request):
        return next((when for when, rid in stamps.get(kind, ()) if rid == request), None)

    detected = stamped("question_detected", current)
    sent = seen["provider_times"][i]
    finished = stamped("answer_completed", previous)
    done = stamped("answer_completed", current)
    require(None not in (detected, sent, finished, done), "timing stamps missing")
    metrics = {
        "order": args.order, "interval": args.interval, "answer_delay": args.answer_delay,
        "question": i + 1,
        "click_to_detection_s": round(detected - click, 3),
        "click_to_provider_s": round(sent - click, 3),
        "previous_completion_to_detection_s": round(detected - finished, 3),
        "click_to_completion_s": round(done - click, 3),
    }
    if args.timings:
        print("TIMING " + json.dumps(metrics), flush=True)
    allowed = args.answer_delay + args.interval + args.latency_budget
    require(metrics["click_to_detection_s"] <= allowed,
            f"question {i + 1} detected {metrics['click_to_detection_s']}s after Next "
            f"(allowed {allowed}s: interval {args.interval} + budget {args.latency_budget})")
    if args.answer_delay:
        # The changed screen was already settled while answer 1 streamed, so
        # detection must not wait for another full read interval.
        require(metrics["previous_completion_to_detection_s"] <= args.latency_budget,
                f"question {i + 1} waited {metrics['previous_completion_to_detection_s']}s "
                f"after the previous answer completed")
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--consent", required=True, action="store_true")
    parser.add_argument("--seed", default=42, type=int)
    parser.add_argument("--ai-mock", type=Path, default=Path.home() / "projects/ai-mock")
    parser.add_argument("--cli", type=Path, default=ROOT / "target/debug/socket_stream")
    parser.add_argument("--chrome", type=Path, default=Path("/opt/google/chrome/chrome"))
    parser.add_argument("--order", choices=["both", "browser-first", "session-first"], default="both")
    parser.add_argument("--openai-relay")
    parser.add_argument("--model", default="fixture-model")
    parser.add_argument("--mismatch", action="store_true", help="negative control: must fail at provider")
    parser.add_argument("--interval", type=int, default=5,
                        help="observe-live read interval; 5 is the GTK panel default")
    parser.add_argument("--answer-delay", type=float, default=0.0,
                        help="seconds each mock answer stays open, so Next lands mid-answer")
    parser.add_argument("--timings", action="store_true",
                        help="print one TIMING JSON line per question")
    parser.add_argument("--latency-budget", type=float, default=2.5,
                        help="seconds allowed on top of the interval for Next -> detection, "
                             "and alone after a completed answer for its successor")
    args = parser.parse_args()
    require(0 <= args.seed < 2**32, "seed must be uint32")
    require(2 <= args.interval <= 3600, "interval must be 2-3600 seconds")
    require(args.latency_budget > 0, "latency budget must be positive")
    if args.answer_delay:
        # Settle before completion and still leave a whole interval of slack
        # after it, so the completion -> detection wait is measurable either way.
        require(2 * args.interval < args.answer_delay < 3 * args.interval - args.latency_budget,
                f"answer delay must sit between {2 * args.interval} and "
                f"{3 * args.interval - args.latency_budget} seconds for interval {args.interval}")
    args.cli = args.cli.resolve(strict=True)
    args.ai_mock = args.ai_mock.resolve(strict=True)
    if args.openai_relay:
        require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/v1", args.openai_relay)
                and args.model != "fixture-model", "provide loopback OpenAI relay and model")
    if args.order == "both":
        orders = ["browser-first", "session-first"]
        random.Random(args.seed).shuffle(orders)
        for order in orders:
            subprocess.run([sys.executable, __file__, *sys.argv[1:], "--order", order],
                           timeout=120 + int(4 * args.answer_delay), check=True)
    else:
        with tempfile.TemporaryDirectory(prefix="intervue-") as private, ExitStack() as stack:
            run_case(args, Path(private), stack)
        print(f"PASS seed={args.seed} order={args.order} questions=2", flush=True)


if __name__ == "__main__":
    main()
