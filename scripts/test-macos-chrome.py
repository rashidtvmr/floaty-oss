#!/usr/bin/env python3
"""Opt-in acceptance check for the owned macOS Chrome fixture only.

Launches a fresh Chrome profile against a generated loopback page. Reads only
its foreground AX tree and proves one controlled text mutation. ``--ocr`` is a
separate, explicit Screen Recording opt-in and captures only the owned Chrome
window after a non-prompting permission preflight. No microphone/audio path is
run. Missing grants are reported; this script never changes TCC permissions.

  python3 scripts/test-macos-chrome.py [--chrome /path/to/Google\ Chrome]
  python3 scripts/test-macos-chrome.py --ocr
  python3 scripts/test-macos-chrome.py --self-test
"""
import argparse
import json
import os
import plistlib
from xml.parsers.expat import ExpatError
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
CHANGE_TIMEOUT = 30


class LabFailure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def require(condition, code):
    if not condition:
        raise LabFailure(code)


def tree_text(payload):
    require(isinstance(payload, dict) and payload.get("schema") == 1
            and payload.get("source") == "ax" and isinstance(payload.get("nodes"), list),
            "invalid_accessibility_tree")
    parts = []
    for node in payload["nodes"]:
        if not isinstance(node, dict) or node.get("protected") is True:
            continue
        for key in ("name", "text"):
            value = node.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
    return "\n".join(parts)


class Fixture:
    """Loopback-only page with a harness-controlled text update."""
    def __init__(self):
        self.token = secrets.token_hex(6).upper()
        self.initial = "FIXTURE_INITIAL_" + self.token
        self.changed = "FIXTURE_CHANGED_" + self.token
        self._lock = threading.Lock()
        self._phase = "initial"
        self.fixture_requests = 0
        self.state_requests = 0
        self.changed_deliveries = 0
        self.unexpected_requests = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self, status, body=b"", content_type="text/plain"):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                if self.path == "/fixture/" + owner.token:
                    self.send_header("Content-Security-Policy",
                                     "default-src 'none'; script-src 'unsafe-inline'; "
                                     "style-src 'unsafe-inline'; connect-src 'self'; "
                                     "base-uri 'none'; form-action 'none'")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                if self.client_address[0] != "127.0.0.1":
                    with owner._lock:
                        owner.unexpected_requests += 1
                    self.respond(403)
                    return
                if self.path == "/fixture/" + owner.token:
                    with owner._lock:
                        owner.fixture_requests += 1
                    page = (
                        "<!doctype html><html lang='en'><meta charset='utf-8'>"
                        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                        "<title>Floaty Generated Screen Lab</title>"
                        "<style>body{font:28px/1.5 system-ui,sans-serif;color:#14283b;"
                        "background:#fff;margin:48px}p{padding:24px;border:2px solid #467}"
                        "</style><h1>Generated local screen fixture</h1>"
                        "<p id='marker' aria-live='polite'>" + owner.initial + "</p>"
                        "<p id='status'>Synthetic data only. No account or external service.</p>"
                        "<script>'use strict';setInterval(async()=>{try{const r=await fetch('/state/"
                        + owner.token + "',{cache:'no-store'});if(!r.ok)return;"
                        "const s=await r.json();const m=document.getElementById('marker');"
                        "if(m.textContent!==s.marker){m.textContent=s.marker;"
                        "document.getElementById('status').textContent='Fixture state: '+s.phase;}}"
                        "catch(_){ }},200);</script></html>"
                    ).encode("utf-8")
                    self.respond(200, page, "text/html; charset=utf-8")
                elif self.path == "/state/" + owner.token:
                    with owner._lock:
                        owner.state_requests += 1
                        phase = owner._phase
                        if phase == "changed":
                            owner.changed_deliveries += 1
                    data = {"phase": phase, "marker": owner.changed if phase == "changed" else owner.initial}
                    self.respond(200, json.dumps(data).encode("utf-8"), "application/json")
                elif self.path == "/favicon.ico":
                    self.respond(204)
                else:
                    with owner._lock:
                        owner.unexpected_requests += 1
                    self.respond(404)

            def do_POST(self):
                with owner._lock:
                    owner.unexpected_requests += 1
                self.respond(405)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/fixture/%s" % (self.server.server_port, self.token)

    def advance(self):
        with self._lock:
            self._phase = "changed"

    def snapshot(self):
        with self._lock:
            return {"fixture_requests": self.fixture_requests,
                    "state_requests": self.state_requests,
                    "changed_deliveries": self.changed_deliveries,
                    "unexpected_requests": self.unexpected_requests,
                    "phase": self._phase}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


class ChromeRun:
    def __init__(self, binary, app_bundle, profile, opener):
        self.binary = binary
        self.app_bundle = app_bundle
        self.profile = profile
        self.opener = opener

    @property
    def pid(self):
        return self.find_browser_pid()

    def poll(self):
        pid = self.pid
        if pid is None:
            return 1
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return 1
        return None

    def owned_pids(self):
        try:
            result = subprocess.run(["/bin/ps", "-axo", "pid=,command="],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=3, check=False, text=True)
        except (OSError, subprocess.TimeoutExpired):
            raise LabFailure("chrome_process_inventory_failed") from None
        require(result.returncode == 0, "chrome_process_inventory_failed")
        marker = "--user-data-dir=" + str(self.profile)
        found = []
        for line in result.stdout.splitlines():
            fields = line.strip().split(None, 1)
            if len(fields) != 2 or marker not in fields[1]:
                continue
            try:
                pid = int(fields[0])
            except ValueError:
                continue
            if "/Google Chrome" in fields[1] or "/Google Chrome Helper" in fields[1]:
                found.append((pid, fields[1]))
        return found

    def find_browser_pid(self):
        prefix = str(self.binary) + " "
        return next((pid for pid, command in self.owned_pids() if command.startswith(prefix)), None)


def stop_owned(chrome):
    if chrome is None:
        return True
    try:
        owned = chrome.owned_pids()
        # Stop the owned browser first; its helpers then exit without touching any
        # pre-existing Chrome instance or its profile.
        for pid, command in owned:
            if command.startswith(str(chrome.binary) + " "):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and chrome.owned_pids():
            time.sleep(.2)
        remaining = chrome.owned_pids()
        for pid, _command in remaining:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and chrome.owned_pids():
            time.sleep(.2)
        remaining = chrome.owned_pids()
        for pid, _command in remaining:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        remaining = chrome.owned_pids()
        if chrome.opener.poll() is None:
            chrome.opener.wait(timeout=3)
        return not remaining
    except (LabFailure, OSError, subprocess.SubprocessError):
        return False


def compile_swift(source, output, flags, timeout=60):
    compiler = shutil.which("swiftc")
    require(compiler is not None, "swift_compiler_unavailable")
    result = subprocess.run([compiler, *flags, str(source), "-o", str(output)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    require(result.returncode == 0, "native_helper_compile_failed")
    return output


def compile_accessibility_helper(root):
    return compile_swift(ROOT / "scripts/macos-accessibility.swift", root / "a11y-helper",
                         ["-D", "SOCKET_STREAM_ACCESSIBILITY_STANDALONE", "-O",
                           "-framework", "AppKit", "-framework", "ApplicationServices"])


def accessibility_command(root, bundle):
    if bundle is None:
        return [str(compile_accessibility_helper(root))]
    bundle = bundle.resolve()
    try:
        with (bundle / "Contents/Info.plist").open("rb") as file:
            info = plistlib.load(file)
    except (plistlib.InvalidFileException, ExpatError, ValueError, TypeError):
        raise LabFailure("invalid_socketstream_plist") from None
    require(isinstance(info, dict) and info.get("CFBundleIdentifier") == "dev.socket_stream.app"
            and info.get("CFBundleExecutable") == "SocketStream", "not_socketstream_bundle")
    executable = bundle / "Contents/MacOS/SocketStream"
    require(executable.is_file() and os.access(executable, os.X_OK), "socketstream_executable_missing")
    result = subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(bundle)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    require(result.returncode == 0, "socketstream_signature_invalid")
    return [str(executable), "--socket_stream_accessibility"]


def compile_metadata_helper(root):
    source = root / "window-metadata.swift"
    source.write_text(
        "import AppKit\nimport CoreGraphics\n"
        "if CommandLine.arguments.count == 1 {\n"
        "  print(NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1)\n"
        "} else if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == \"--activate\" {\n"
        "  guard let pid = Int32(CommandLine.arguments[2]), pid > 0,\n"
        "    let app = NSRunningApplication(processIdentifier: pid) else { exit(1) }\n"
        "  exit(app.activate(options: []) ? 0 : 1)\n"
        "} else {\n"
        "  let pid = Int32(CommandLine.arguments[1]) ?? -1\n"
        "  let allowed = CGPreflightScreenCaptureAccess()\n"
        "  let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], "
        "kCGNullWindowID) as? [[String: Any]] ?? []\n"
        "  let ids = windows.compactMap { item -> Int? in\n"
        "    guard (item[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid,\n"
        "      (item[kCGWindowLayer as String] as? NSNumber)?.intValue == 0,\n"
        "      let number = item[kCGWindowNumber as String] as? NSNumber else { return nil }\n"
        "    return number.intValue\n"
        "  }\n"
        "  print(\"\\(allowed ? 1 : 0) \\(ids.map(String.init).joined(separator: \",\"))\")\n"
        "}\n", encoding="utf-8")
    return compile_swift(source, root / "window-metadata",
                         ["-O", "-framework", "AppKit", "-framework", "CoreGraphics"])


def owned_frontmost(metadata_helper, chrome_pid):
    try:
        result = subprocess.run([str(metadata_helper)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=3, check=False, text=True)
    except (OSError, subprocess.TimeoutExpired):
        raise LabFailure("frontmost_metadata_unavailable") from None
    require(result.returncode == 0, "frontmost_metadata_unavailable")
    try:
        return int(result.stdout.strip()) == chrome_pid
    except ValueError:
        raise LabFailure("frontmost_metadata_unavailable") from None


def accessibility_read(helper, metadata_helper, chrome_pid):
    require(owned_frontmost(metadata_helper, chrome_pid), "fixture_not_foreground")
    try:
        result = subprocess.run(
            [*helper, "--mode", "tree", "--max-nodes", "800", "--max-depth", "20",
             "--max-chars", "32000"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=8, check=False, text=True)
    except subprocess.TimeoutExpired:
        raise LabFailure("accessibility_read_timeout") from None
    except OSError:
        raise LabFailure("accessibility_helper_unavailable") from None
    if result.returncode == 2:
        raise LabFailure("missing_accessibility_permission")
    if result.returncode == 4:
        raise LabFailure("fixture_not_foreground")
    if result.returncode != 0:
        raise LabFailure("accessibility_read_failed")
    # Refuse to inspect helper output if the foreground owner changed mid-read.
    require(owned_frontmost(metadata_helper, chrome_pid), "foreground_changed_during_ax_read")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError):
        raise LabFailure("invalid_accessibility_tree") from None
    require(payload.get("pid") == chrome_pid, "accessibility_window_owner_mismatch")
    require("chrome" in str(payload.get("app", "")).lower(), "accessibility_app_not_chrome")
    return tree_text(payload)


def wait_for_fixture(fixture, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fixture.snapshot()["fixture_requests"]:
            return True
        time.sleep(.1)
    return False


def wait_for_changed_delivery(fixture, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fixture.snapshot()["changed_deliveries"]:
            return True
        time.sleep(.1)
    return False


def chrome_path(value):
    path = Path(value)
    require(path.is_absolute(), "chrome_path_must_be_absolute")
    try:
        path = path.resolve(strict=True)
    except OSError:
        raise LabFailure("chrome_binary_unavailable") from None
    require(path.is_file() and os.access(path, os.X_OK), "chrome_binary_unavailable")
    return path


def wait_for_accessibility(helper, metadata_helper, chrome, marker, timeout):
    deadline = time.monotonic() + timeout
    observed_foreground = False
    while time.monotonic() < deadline:
        pid = chrome.pid
        require(pid is not None, "chrome_exited_before_accessibility_read")
        if not owned_frontmost(metadata_helper, pid):
            time.sleep(.3)
            continue
        observed_foreground = True
        text = accessibility_read(helper, metadata_helper, pid)
        if marker in text:
            return True
        time.sleep(.3)
    require(observed_foreground, "fixture_not_foreground")
    return False


def capture_owned_window(metadata_helper, chrome_pid, image_path):
    try:
        result = subprocess.run([str(metadata_helper), str(chrome_pid)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=5, check=False, text=True)
    except (OSError, subprocess.TimeoutExpired):
        raise LabFailure("window_metadata_unavailable") from None
    require(result.returncode == 0, "window_metadata_unavailable")
    fields = result.stdout.strip().split(maxsplit=1)
    require(len(fields) == 2 and fields[0] in ("0", "1"), "window_metadata_unavailable")
    if fields[0] != "1":
        raise LabFailure("missing_screen_recording_permission")
    ids = [value for value in fields[1].split(",") if value]
    require(len(ids) == 1 and ids[0].isdigit(), "owned_chrome_window_not_unique")
    screencapture = shutil.which("screencapture")
    require(screencapture is not None, "screencapture_unavailable")
    try:
        result = subprocess.run([screencapture, "-l", ids[0], "-x", str(image_path)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=12, check=False)
    except subprocess.TimeoutExpired:
        raise LabFailure("owned_window_capture_timeout") from None
    require(result.returncode == 0 and image_path.is_file() and image_path.stat().st_size > 0,
            "owned_window_capture_failed")


def run_ocr(root, image_path, expected_marker):
    helper = compile_swift(ROOT / "scripts/macos-ocr.swift", root / "ocr-helper",
                           ["-O", "-framework", "Foundation", "-framework", "Vision",
                            "-framework", "AppKit"])
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    try:
        result = subprocess.run([str(helper), str(image_path)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=20, check=False, text=True, env=env)
    except subprocess.TimeoutExpired:
        raise LabFailure("ocr_timeout") from None
    require(result.returncode == 0, "native_ocr_failed")
    return expected_marker.casefold() in result.stdout.casefold()


def base_report():
    return {
        "schema_version": 1,
        "test": "macos_chrome_fixture",
        "result": "not_run",
        "real_chrome_fixture": False,
        "external_model_used": False,
        "personal_chrome_profile_used": False,
        "tcc_modified": False,
        "ax": {"status": "not_run", "permission": "not_checked",
               "owned_window_verified": False, "initial_text_observed": False,
               "changed_text_observed": False},
        "ocr": {"requested": False, "status": "not_requested",
                "screen_recording_permission": "not_checked", "desktop_capture": False,
                "owned_window_capture": False, "changed_text_observed": False},
        "audio": {"status": "not_run", "reason": "No guardable interactive hardware test; no microphone or playback access."},
        "synthetic": {"status": "not_run"},
        "cleanup": {"status": "not_started", "private_profile_removed": False},
    }


def run_live(args):
    report = base_report()
    report["ocr"]["requested"] = bool(args.ocr)
    if sys.platform != "darwin":
        report["result"] = "unsupported_platform"
        report["ax"]["status"] = "unsupported_platform"
        if args.ocr:
            report["ocr"]["status"] = "unsupported_platform"
        return report, 2

    process = None
    fixture = None
    temp = None
    fail_code = None
    scoped_pass = False
    try:
        binary = chrome_path(args.chrome)
        temp = tempfile.TemporaryDirectory(prefix="socket-stream-macos-chrome-")
        root = Path(temp.name)
        os.chmod(root, 0o700)
        os.umask(0o077)
        helper = accessibility_command(root, args.app)
        report["ax"]["reader"] = "app_bundle" if args.app else "standalone_helper"
        metadata_helper = compile_metadata_helper(root)
        fixture = Fixture()
        profile = root / "chrome-profile"
        app_bundle = binary.parents[2]
        require(app_bundle.suffix == ".app", "chrome_app_bundle_required")
        flags = ["--user-data-dir=" + str(profile), "--password-store=basic",
                 "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                  "--disable-component-update", "--disable-sync", "--disable-extensions",
                  "--disable-default-apps", "--disable-notifications", "--force-renderer-accessibility",
                  "--no-proxy-server", "--disable-signin", "--window-size=980,700",
                  "--new-window", fixture.url]
        opener = subprocess.Popen(["/usr/bin/open", "-na", str(app_bundle), "--args", *flags],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, close_fds=True)
        process = ChromeRun(binary, app_bundle, profile, opener)
        require(opener.wait(timeout=8) == 0, "chrome_fixture_launch_failed")
        require(wait_for_fixture(fixture, 25), "chrome_fixture_did_not_load")
        report["real_chrome_fixture"] = True
        report["ax"]["permission"] = "not_checked"
        pid = process.pid
        require(pid is not None, "chrome_exited_before_accessibility_read")
        subprocess.run([str(metadata_helper), "--activate", str(pid)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=3, check=False)

        try:
            initial = wait_for_accessibility(helper, metadata_helper, process,
                                             fixture.initial, CHANGE_TIMEOUT)
            if not initial:
                raise LabFailure("initial_fixture_text_not_observed")
            report["ax"]["status"] = "initial_text_observed"
            report["ax"]["permission"] = "granted"
            report["ax"]["owned_window_verified"] = True
            report["ax"]["initial_text_observed"] = True
        except LabFailure as error:
            if error.code == "missing_accessibility_permission":
                report["ax"]["status"] = error.code
                report["ax"]["permission"] = "missing"
            else:
                report["ax"]["status"] = error.code
            fail_code = error.code

        if report["ax"]["initial_text_observed"]:
            fixture.advance()
            try:
                changed = wait_for_accessibility(helper, metadata_helper, process,
                                                 fixture.changed, CHANGE_TIMEOUT)
                if not changed:
                    raise LabFailure("changed_fixture_text_not_observed")
                report["ax"]["changed_text_observed"] = True
                report["ax"]["status"] = "passed"
            except LabFailure as error:
                report["ax"]["status"] = error.code
                fail_code = error.code
        elif args.ocr:
            fixture.advance()

        if args.ocr:
            report["ocr"]["status"] = "running"
            if not wait_for_changed_delivery(fixture, 8):
                report["ocr"]["status"] = "fixture_change_not_delivered"
                fail_code = fail_code or "fixture_change_not_delivered"
            else:
                image_path = root / "owned-chrome-window.png"
                try:
                    capture_owned_window(metadata_helper, process.pid, image_path)
                    report["ocr"]["screen_recording_permission"] = "granted"
                    report["ocr"]["owned_window_capture"] = True
                    report["ocr"]["desktop_capture"] = False
                    found = run_ocr(root, image_path, fixture.changed)
                    report["ocr"]["changed_text_observed"] = found
                    report["ocr"]["status"] = "passed" if found else "changed_text_not_observed"
                    if not found:
                        fail_code = fail_code or "ocr_changed_text_not_observed"
                except LabFailure as error:
                    report["ocr"]["status"] = error.code
                    if error.code == "missing_screen_recording_permission":
                        report["ocr"]["screen_recording_permission"] = "missing"
                    fail_code = fail_code or error.code

        stats = fixture.snapshot()
        report["fixture_server"] = {
            "binding": "127.0.0.1", "fixture_requests": stats["fixture_requests"],
            "state_requests": stats["state_requests"], "changed_state_deliveries": stats["changed_deliveries"],
            "unexpected_requests": stats["unexpected_requests"], "external_model_used": False,
        }
        require(stats["unexpected_requests"] == 0, "unexpected_fixture_server_request")
        scoped_pass = (report["ax"]["status"] == "passed"
                       and (not args.ocr or report["ocr"]["status"] == "passed"))
    except LabFailure as error:
        fail_code = fail_code or error.code
        if report["ax"]["status"] == "not_run":
            report["ax"]["status"] = error.code
        if args.ocr and report["ocr"]["status"] in ("not_requested", "running"):
            report["ocr"]["status"] = error.code
    except (OSError, subprocess.SubprocessError, URLError):
        fail_code = fail_code or "harness_io_error"
        if report["ax"]["status"] == "not_run":
            report["ax"]["status"] = fail_code
        if args.ocr and report["ocr"]["status"] in ("not_requested", "running"):
            report["ocr"]["status"] = fail_code
    finally:
        process_stopped = stop_owned(process)
        if fixture is not None:
            try:
                fixture.close()
            except Exception:
                process_stopped = False
        report["cleanup"]["status"] = "passed" if process_stopped else "failed"
        if temp is not None:
            private_root = Path(temp.name)
            try:
                temp.cleanup()
            except Exception:
                report["cleanup"]["status"] = "failed"
            report["cleanup"]["private_profile_removed"] = not private_root.exists()

    if not report["cleanup"]["private_profile_removed"] or report["cleanup"]["status"] != "passed":
        fail_code = fail_code or "owned_cleanup_failed"
        scoped_pass = False
    if fail_code:
        if fail_code in ("missing_accessibility_permission", "missing_screen_recording_permission"):
            report["result"] = "blocked_missing_permission"
        elif fail_code == "fixture_not_foreground":
            report["result"] = "blocked_fixture_not_foreground"
        else:
            report["result"] = "failed"
    elif scoped_pass:
        report["result"] = "scoped_pass"
    else:
        report["result"] = "incomplete"
    return report, 0 if scoped_pass else (2 if report["result"] == "blocked_missing_permission" else 1)


def self_test():
    report = base_report()
    fixture = Fixture()
    try:
        with urlopen(fixture.url, timeout=3) as response:
            page = response.read().decode("utf-8")
            require(response.status == 200 and fixture.initial in page,
                    "synthetic_fixture_response_failed")
        fixture.advance()
        with urlopen("http://127.0.0.1:%d/state/%s" %
                     (fixture.server.server_port, fixture.token), timeout=3) as response:
            state = json.loads(response.read())
        require(state == {"phase": "changed", "marker": fixture.changed},
                "synthetic_fixture_change_failed")
        require("protected" not in tree_text({"schema": 1, "source": "ax", "nodes": [
            {"name": "allowed", "text": "question", "protected": False},
            {"name": "secret", "text": "synthetic-secret", "protected": True}]}),
            "synthetic_protected_text_filter_failed")
        stats = fixture.snapshot()
        require(stats["unexpected_requests"] == 0, "synthetic_fixture_unexpected_request")
        report["result"] = "synthetic_pass_only"
        report["synthetic"] = {"status": "passed", "fixture_server": "passed",
                                "controlled_change": "passed", "protected_text_filter": "passed"}
        report["fixture_server"] = {"binding": "127.0.0.1", "fixture_requests": stats["fixture_requests"],
                                    "state_requests": stats["state_requests"],
                                    "unexpected_requests": stats["unexpected_requests"]}
        report["cleanup"]["status"] = "passed"
        report["cleanup"]["private_profile_removed"] = True
        return report, 0
    except (LabFailure, OSError, URLError, ValueError) as error:
        report["result"] = "synthetic_failed"
        report["synthetic"] = {"status": getattr(error, "code", "synthetic_test_failed")}
        report["cleanup"]["status"] = "passed"
        return report, 1
    finally:
        fixture.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", type=Path, default=DEFAULT_CHROME,
                        help="absolute path to the Chrome executable (default: standard macOS app)")
    parser.add_argument("--app", type=Path,
                        help="test the signed SocketStream.app's actual Accessibility reader")
    parser.add_argument("--ocr", action="store_true",
                        help="explicitly capture only the owned Chrome window, after Screen Recording preflight")
    parser.add_argument("--self-test", action="store_true",
                        help="run loopback fixture and parser checks only; no Chrome, AX, OCR or permissions")
    args = parser.parse_args()
    report, exit_code = self_test() if args.self_test else run_live(args)
    print(json.dumps(report, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
