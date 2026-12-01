#!/usr/bin/env python3
"""Opt-in Linux E2E: real-Chrome code and choice questions reach the provider payload intact.

Build socket_stream first. Requires distro Python with AT-SPI GI, Chrome,
dbus-daemon, headless sway + swaymsg, and wtype on PATH. Optional unpacked sway
dependencies can be provided via PATH, LD_LIBRARY_PATH and XDG_DATA_DIRS.

  /usr/bin/python3 tests/acceptance/intervue_choice_payload.py --consent

The page is a synthetic, non-personal fixture served by this loopback process:
it never reads ~/projects/ai-mock, any real interview site, the user's screen or
any credential. The only model endpoint is the loopback Provider from
test_incremental_screen_e2e.py; no external request is made and no real-model
behaviour is claimed.

What is asserted, on the request body the loopback provider actually receives:

* a JavaScript code snippet keeps its line breaks, leading indentation and
  operators (`<`, `+=`, `/`, `=`, `(` `)`);
* every single-select option and every multi-select option is present with its
  exact label, including options that are not checked, as `radio button` and
  `check box` nodes so the two selection kinds stay distinguishable;
* captured nodes appear in document order: heading, then code, then the
  single-select group in fixture order, then the multi-select group;
* the second turn re-sends only the current screen: the previous question, its
  code, its labels and the previous answer are absent from the current-turn
  payload, while a positive control proves those markers were detectable in the
  first payload (so their absence is meaningful, not a broken detector);
* exactly two provider calls, one per question — no duplicate or replayed turn.

Selection *state* (how many options are checked) is not part of the frozen
schema-1 AT-SPI node contract, so it is verified against the DOM through CDP
while the payload assertions cover selection *structure*: roles, every label
including unchecked options, and group ordering.

--stale-control runs the same flow but requires the previous question to still
be present after the page changed; it is a negative control and must fail.
"""
import argparse
from contextlib import ExitStack
import html as html_module
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

import native_browser_screen_lab as lab

ROOT = Path(__file__).resolve().parents[2]
MARKER = lab.MARKER
WINDOW_TITLE = "Choice payload practice"

CODE1 = """function average(values) {
    let total = 0;
    for (let i = 0; i < values.length; i++) {
        total += values[i];
    }
    return total / values.length;
}"""

CODE2 = """function bound(n) {
    if (n <= 0) {
        throw new RangeError("n");
    }
    return n * 2 - 1;
}"""

# Operators the payload must still carry, in addition to exact line fidelity.
OPERATORS1 = ("+=", "i < values.length", "/ values.length", "total = 0")
OPERATORS2 = ("n <= 0", "n * 2 - 1", 'throw new RangeError("n")')

HEADING1 = "Which function returns the average of an array?"
LEAD1 = "Read the JavaScript snippet below, then choose the single correct answer and every statement that also applies."
RADIO1 = [
    "Alpha: it sums then divides",
    "Beta: it divides then sums",
    "Gamma: it returns the last value",
    "Delta: it mutates the input array",
]
CHECK1 = [
    "Check one: loop visits every index",
    "Check two: total starts at zero",
    "Check three: function returns a string",
    "Check four: function throws on empty input",
]
RADIO1_CHECKED = 0
CHECK1_CHECKED = [0, 1]

HEADING2 = "What does the loop index bound equal?"
LEAD2 = "Second practice item: read the replacement snippet, then pick one answer and every statement that also applies."
RADIO2 = [
    "Epsilon: n minus one",
    "Zeta: twice n minus one",
    "Eta: n plus two",
    "Theta: zero always",
]
CHECK2 = [
    "Box one: throws for zero",
    "Box two: throws for negatives",
    "Box three: doubles then subtracts",
    "Box four: always returns even",
]
RADIO2_CHECKED = 1
CHECK2_CHECKED = [1, 2, 3]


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


def escape(text):
    return html_module.escape(text, quote=False)


def choice_rows(kind, name, labels, checked):
    rows = []
    for index, label in enumerate(labels):
        tick = " checked" if index in checked else ""
        if kind == "radio":
            rows.append(f'<label><input type="radio" name="{name}"{tick}> {escape(label)}</label>')
        else:
            rows.append(f'<label><input type="checkbox"{tick}> {escape(label)}</label>')
    return "\n".join(rows)


def question(heading, lead, code, code_id, single_name, radio_labels, radio_checked,
             box_labels, box_checked):
    return (
        f'<h1 id="{code_id}-heading">{escape(heading)}</h1>'
        f"<p>{escape(lead)}</p>"
        f'<pre id="{code_id}"><code>{escape(code)}</code></pre>'
        f"<fieldset><legend>Single best answer</legend>"
        f"{choice_rows('radio', single_name, radio_labels, radio_checked)}</fieldset>"
        f"<fieldset><legend>Choose all that apply</legend>"
        f"{choice_rows('box', None, box_labels, box_checked)}</fieldset>"
    )


def fixture_html():
    first = question(HEADING1, LEAD1, CODE1, "q1", "single1", RADIO1, [RADIO1_CHECKED],
                     CHECK1, CHECK1_CHECKED)
    second = question(HEADING2, LEAD2, CODE2, "q2", "single2", RADIO2, [RADIO2_CHECKED],
                      CHECK2, CHECK2_CHECKED)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>"
        + WINDOW_TITLE
        + "</title><style>body{font-family:sans-serif}pre{background:#eee}</style></head><body>\n<main>"
        + first
        + '<button id="next" type="button">Next question</button></main>\n<script>\n'
        + "document.getElementById('next').addEventListener('click', function () {\n"
        + "  document.querySelector('main').innerHTML = "
        + json.dumps(second)
        + ";\n});\n</script></body></html>\n"
    )


FIXTURE = fixture_html()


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


def desktop(stack, root, cli):
    """Private D-Bus/AT-SPI bus, headless sway seat and a virtual keyboard."""
    keep = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "XDG_DATA_DIRS") if k in os.environ}
    os.environ.clear()
    (root / "tmp").mkdir(mode=0o700, exist_ok=True)
    os.environ.update(keep, HOME=str(root), XDG_RUNTIME_DIR=str(root), TMPDIR=str(root / "tmp"),
                      LANG="C.UTF-8", WLR_BACKENDS="headless", WLR_RENDERER="pixman",
                      WLR_LIBINPUT_NO_DEVICES="1", XDG_SESSION_TYPE="wayland",
                      GTK_MODULES="atk-bridge", GTK_A11Y="always", GDK_BACKEND="wayland",
                      GSETTINGS_BACKEND="memory", GIO_USE_VFS="local",
                      SOCKET_STREAM_HOME=str(ROOT), SOCKET_STREAM_CLI=str(cli),
                      SOCKET_STREAM_CONFIG=str(root / "cfg.json"))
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
    # A virtual keyboard gives the headless seat a real focus target.
    spawn(stack, "wtype", "-s", "119000")


def serve_fixture(stack):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    body = FIXTURE.encode()

    class FixtureHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    service = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    service.daemon_threads = True
    stack.callback(service.server_close)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    stack.callback(service.shutdown)
    require(service.server_address[0] == "127.0.0.1", "fixture server is not loopback")
    return f"http://127.0.0.1:{service.server_port}/practice.html"


def browser(stack, root, chrome_path, url):
    chrome, cdp = lab.spawn_pipe_process(chrome_path, [
        "--ozone-platform=wayland", "--remote-debugging-pipe",
        "--force-renderer-accessibility", "--user-data-dir=" + str(root / "chrome"),
        "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
        "--disable-sync", "--disable-extensions", "--disable-component-update",
        "--password-store=basic", "--mute-audio", "--no-startup-window",
    ], dict(os.environ), root)
    stack.callback(lab.stop_owned, chrome)
    stack.callback(cdp.close)
    page = cdp.call("Target.createTarget", {"url": url, "newWindow": True})["targetId"]
    cdp.call("Target.activateTarget", {"targetId": page})
    tab = cdp.call("Target.attachToTarget", {"targetId": page, "flatten": True})["sessionId"]
    cdp.call("Runtime.enable", session=tab)
    until(lambda: cdp.evaluate(tab, "document.readyState") == "complete", "fixture page did not load")
    deadline = time.monotonic() + 10
    title = None
    while time.monotonic() < deadline:
        title = cdp.evaluate(tab, "document.title")
        if title == WINDOW_TITLE:
            break
        time.sleep(.2)
    require(title == WINDOW_TITLE, f"fixture title mismatch: {title!r}")
    return chrome, cdp, tab


def dom_state(cdp, tab):
    return cdp.evaluate(tab, """({
      heading: (document.querySelector('h1') || {}).innerText || '',
      radios: [...document.querySelectorAll('input[type=radio]')].map(r => r.checked),
      boxes: [...document.querySelectorAll('input[type=checkbox]')].map(r => r.checked),
      code: (document.querySelector('pre') || {}).innerText || ''
    })""")


def mapped_windows():
    """Bounded sway tree summary used only to explain a focus failure."""
    try:
        tree = json.loads(subprocess.run(["swaymsg", "-t", "get_tree"], timeout=5,
                                         stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL).stdout or b"{}")
    except Exception:
        return []
    found, stack = [], [tree]
    while stack:
        node = stack.pop()
        if node.get("pid") is not None and (node.get("name") or node.get("app_id")):
            found.append({"pid": node.get("pid"), "name": node.get("name"),
                          "app": node.get("app_id") or node.get("window_properties", {}).get("class")})
        stack.extend(node.get("nodes", []) + node.get("floating_nodes", []))
    return found[:8]


def focus_window(chrome, environment):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if subprocess.run(["swaymsg", f"[pid={chrome.pid}] focus"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=3).returncode == 0:
            break
        time.sleep(.3)
    else:
        raise RuntimeError("Chrome window did not map: " + json.dumps(mapped_windows()))
    windows = until(lambda: (lambda rows: rows if len(rows) == 1 else None)(
        lab.read_helper(environment, "windows")), "expected exactly one private-bus window",
        seconds=20)
    environment["SOCKET_STREAM_ATSPI_TARGET"] = windows[0]["id"]
    return windows[0]


def wait_for_tree(environment, heading, absent, seconds=25):
    """Poll AT-SPI directly so the manual read observes the settled page."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        tree = lab.read_helper(environment, "tree")
        text = "\n".join(str(node.get(key, "")) for node in tree.get("nodes", [])
                         for key in ("name", "text"))
        if heading in text and absent not in text:
            return tree
        time.sleep(.3)
    raise RuntimeError("accessibility tree never showed the next question")


def current_turn(request):
    content = request["messages"][-1]["content"]
    require(MARKER in content, "current turn carried no screen payload")
    return content, json.loads(content.split(MARKER, 1)[1])


def text_of(node):
    return str(node.get("text") or node.get("name") or "")


def flat(nodes):
    """Decoded text of every node; JSON escaping would hide multi-line markers."""
    return "\n".join(text_of(node) for node in nodes)


def replay(update, baseline=None):
    """Full node list of a snapshot or of a patch applied to its baseline."""
    if update.get("kind") != "patch":
        return list(update.get("nodes", []))
    require(baseline is not None, "patch received without a baseline snapshot")
    nodes = {node["id"]: dict(node) for node in baseline.get("nodes", [])}
    for identity in update.get("removed", []):
        nodes.pop(identity, None)
    for node in update.get("added", []) + update.get("updated", []):
        nodes[node["id"]] = dict(node)
    children, roots = {}, []
    for node in nodes.values():
        parent = node.get("parent")
        if parent is None or parent not in nodes:
            roots.append(node)
        else:
            children.setdefault(parent, []).append(node)
    for bucket in children.values():
        bucket.sort(key=lambda node: node.get("position", 0))
    roots.sort(key=lambda node: node.get("position", 0))
    ordered, stack, seen = [], list(reversed(roots)), set()
    while stack:
        node = stack.pop()
        if node["id"] in seen:
            continue
        seen.add(node["id"])
        ordered.append(node)
        stack.extend(reversed(children.get(node["id"], [])))
    require(len(ordered) == len(nodes), "patch replay lost or duplicated a node")
    return ordered


def assert_code(nodes, code, operators, marker):
    joined = flat(nodes)
    require(code in joined, f"{marker}: whole code block missing from payload")
    for line in code.splitlines():
        if line.startswith("    "):
            require(line in joined, f"{marker}: indented code line lost: {line!r}")
    for operator in operators:
        require(operator in joined, f"{marker}: code operator missing: {operator!r}")


def assert_group(nodes, role, expected, marker):
    found = [text_of(node) for node in nodes if node.get("role") == role]
    require(found == expected,
            f"{marker}: {role} labels out of order or incomplete: {found!r}")


def assert_order(nodes, heading, code, marker):
    heading_at = index_of(nodes, lambda n: heading in text_of(n), f"{marker}: heading missing")
    code_at = index_of(nodes, lambda n: code in text_of(n), f"{marker}: code missing")
    radio_at = index_of(nodes, lambda n: n.get("role") == "radio button",
                        f"{marker}: single-select group missing")
    check_at = index_of(nodes, lambda n: n.get("role") == "check box",
                        f"{marker}: multi-select group missing")
    require(heading_at < code_at < radio_at < check_at,
            f"{marker}: nodes are not in document order")


def index_of(nodes, predicate, reason):
    for position, node in enumerate(nodes):
        if predicate(node):
            return position
    raise RuntimeError(reason)


def remove_tree(root):
    """Chrome leaves symlinks in its profile; rmtree refuses to cross them."""
    for directory, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            try:
                os.unlink(os.path.join(directory, name))
            except OSError:
                pass
        for name in dirnames:
            path = os.path.join(directory, name)
            try:
                if os.path.islink(path):
                    os.unlink(path)
                else:
                    os.rmdir(path)
            except OSError:
                pass
    try:
        os.rmdir(root)
    except OSError:
        pass


def private_root():
    """Disk-backed runtime root: /tmp on this class of host is a quota-limited
    tmpfs, and a Chrome profile plus sway runtime must not depend on it."""
    return Path.home() / ".cache"


def run(args, stale_control):
    private = tempfile.mkdtemp(prefix="intervue-choices-", dir=private_root())
    with ExitStack() as stack:
        root = Path(private)
        root.chmod(0o700)
        stack.callback(remove_tree, root)
        desktop(stack, root, args.cli)
        environment = dict(os.environ)
        url = serve_fixture(stack)
        chrome, cdp, tab = browser(stack, root, args.chrome, url)
        first_dom = dom_state(cdp, tab)
        require(first_dom["heading"] == HEADING1 and first_dom["code"].strip() == CODE1.strip(),
                "fixture DOM oracle mismatch for question 1")
        require(first_dom["radios"] == [i == RADIO1_CHECKED for i in range(len(RADIO1))],
                "fixture single-select state mismatch")
        require(first_dom["boxes"] == [i in CHECK1_CHECKED for i in range(len(CHECK1))],
                "fixture multi-select state mismatch")
        window = focus_window(chrome, environment)

        process, provider = lab.start_session(args.cli, environment)
        stack.callback(provider.close)
        stack.callback(lab.stop_owned, process)
        try:
            lab.wait_cli(process, "session_started")
            lab.initial_read(process, provider)
            lab.wait_cli(process, "answer_completed", timeout=30)
            require(len(provider.requests) == 1, "question 1 did not produce exactly one provider call")

            _, snapshot = current_turn(provider.requests[0])
            require(snapshot["kind"] == "snapshot" and snapshot["reason"] == "initial",
                    "first screen update is not the initial snapshot")
            require(snapshot["window"]["source"] == "atspi"
                    and snapshot["window"]["pid"] == chrome.pid
                    and snapshot["window"].get("id") == window["id"],
                    "provider screen target mismatch")

            # Positive control: these markers are detectable here, so their
            # absence later cannot come from a detector that never fires.
            seen_first = flat(snapshot["nodes"])
            for marker in (HEADING1, CODE1, RADIO1[0], CHECK1[-1]):
                require(marker in seen_first, f"positive control failed, marker absent: {marker!r}")

            nodes = replay(snapshot)
            assert_code(nodes, CODE1, OPERATORS1, "question 1")
            assert_order(nodes, HEADING1, CODE1, "question 1")
            assert_group(nodes, "radio button", RADIO1, "question 1")
            assert_group(nodes, "check box", CHECK1, "question 1")

            # Move the real Chrome page to question 2 and wait for AT-SPI to agree.
            cdp.evaluate(tab, "document.getElementById('next').click(); true")
            second_dom = dom_state(cdp, tab)
            require(second_dom["heading"] == HEADING2 and second_dom["code"].strip() == CODE2.strip(),
                    "fixture DOM oracle mismatch for question 2")
            require(second_dom["radios"] == [i == RADIO2_CHECKED for i in range(len(RADIO2))],
                    "question 2 single-select state mismatch")
            require(second_dom["boxes"] == [i in CHECK2_CHECKED for i in range(len(CHECK2))],
                    "question 2 multi-select state mismatch")
            wait_for_tree(environment, HEADING2, HEADING1)

            process.stdin.write("read-screen\n")
            process.stdin.flush()
            lab.wait_cli(process, "answer_completed", timeout=30)
            require(len(provider.requests) == 2,
                    "question 2 did not produce exactly one provider call")

            second, update = current_turn(provider.requests[1])
            require(provider.requests[1]["model"] == provider.requests[0]["model"],
                    "provider model changed between turns")
            history = provider.requests[1]["messages"]
            require([message["role"] for message in history] == ["system", "user", "assistant", "user"],
                    "second turn history roles mismatch")
            require(history[:2] == provider.requests[0]["messages"],
                    "second turn did not continue the same session")
            require(history[2]["content"] == "Fixture answer 1.",
                    "previous answer not recorded in history")

            current = replay(update, snapshot)
            seen_second = flat(current)
            # Scope the stale check to the current screen update itself: the
            # prompt may legitimately carry an abbreviated earlier checkpoint.
            payload_text = second.split(MARKER, 1)[1]

            if stale_control:
                # Negative control: the oracle must fire against stale content.
                require(HEADING1 in seen_second or HEADING1 in payload_text,
                        "stale oracle did not detect the previous question")
                raise RuntimeError("stale-control passed; this control is expected to fail")

            assert_code(current, CODE2, OPERATORS2, "question 2")
            assert_order(current, HEADING2, CODE2, "question 2")
            assert_group(current, "radio button", RADIO2, "question 2")
            assert_group(current, "check box", CHECK2, "question 2")

            # Negative oracle: nothing from question 1 may be re-sent as the
            # current screen, and the previous answer must not be presented as
            # current screen content. Checked on decoded node text and on the
            # raw payload JSON, so JSON escaping cannot mask a leak.
            for stale in (HEADING1, LEAD1, CODE1, RADIO1[0], RADIO1[-1],
                          CHECK1[0], CHECK1[-1], "Fixture answer 1."):
                require(stale not in seen_second, f"stale previous question or answer re-sent: {stale!r}")
                require(stale not in payload_text, f"stale previous question or answer re-sent: {stale!r}")
            if update["kind"] == "patch":
                require(update["base_revision"] == snapshot["revision"]
                        and update["revision"] == update["base_revision"] + 1,
                        "patch revision does not follow the acknowledged snapshot")
                retired = {node["id"] for node in snapshot["nodes"]
                           if HEADING1 in text_of(node) or CODE1 in text_of(node)
                           or text_of(node) in RADIO1 or text_of(node) in CHECK1}
                removed = set(update.get("removed", []))
                require(retired and retired <= removed,
                        f"previous question nodes not retired: {sorted(retired - removed)}")
                added = {node["id"] for node in update.get("added", [])}
                require(added.isdisjoint({node["id"] for node in snapshot["nodes"]}),
                        "patch reused a previous node identity for new content")
            else:
                require(HEADING1 not in seen_second,
                        "resync snapshot still carries question 1")

            process.stdin.write("stop\n")
            process.stdin.flush()
            lab.wait_cli(process, "session_stopped", timeout=5)
            require(process.wait(timeout=5) == 0, "observe-live exited non-zero")
            require(len(provider.requests) == 2, "duplicate or missing provider call")
            return {"provider_calls": len(provider.requests),
                    "snapshot_nodes": len(snapshot["nodes"]),
                    "snapshot_complete": snapshot.get("complete"),
                    "second_update_kind": update["kind"],
                    "window": window.get("title", ""),
                    "single_select_checked": 1,
                    "multi_select_checked": len(CHECK2_CHECKED),
                    "external_ai": False}
        finally:
            if process.poll() is None:
                try:
                    process.stdin.write("stop\n")
                    process.stdin.flush()
                except (BrokenPipeError, OSError):
                    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--consent", required=True, action="store_true")
    parser.add_argument("--cli", type=Path, default=ROOT / "target/debug/socket_stream")
    parser.add_argument("--chrome", type=Path, default=Path("/opt/google/chrome/chrome"))
    parser.add_argument("--stale-control", action="store_true",
                        help="negative control: must fail because stale content is required")
    args = parser.parse_args()
    args.cli = args.cli.resolve(strict=True)
    args.chrome = args.chrome.resolve(strict=True)
    require(sys.platform.startswith("linux"), "this acceptance test is Linux only")
    require(os.geteuid() != 0, "run as the logged-in non-root user")
    require(args.cli.is_file() and os.access(args.cli, os.X_OK), "socket_stream binary missing")
    require(args.chrome.is_file() and os.access(args.chrome, os.X_OK), "Chrome binary missing")
    report = run(args, args.stale_control)
    if args.stale_control:
        print("FAIL stale-control", flush=True)
        return 1
    print("PASS " + json.dumps(report, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
