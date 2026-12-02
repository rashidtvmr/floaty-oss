#!/usr/bin/env python3
"""Repeatable independent-practice QA for the SocketStream and Intervue checkouts.

Runs Rust gates, Intervue unit/browser checks, explicit-question mock answers,
the existing local HTTP provider contract, and generated local audio capture. Real inference
is separate and explicit. This runner does not test proctored interviews,
desktop-wide monitoring or capture exclusion.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests/acceptance"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mock-root", type=Path, default=ROOT.parent / "ai-mock")
    parser.add_argument("--node", type=Path, required=True)
    parser.add_argument("--pactl", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--real-model", help="Optional real OpenAI inference (2 fixed practice requests, hidden key prompt)")
    parser.add_argument("--report", type=Path, default=ROOT / "target/practice-qa/report.json")
    args = parser.parse_args()
    mock_root = args.mock_root.resolve()
    node = args.node.resolve()
    pactl = args.pactl.resolve()
    cli = ROOT / "target/debug/socket_stream"
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("SOCKET_STREAM_") or name in ("OPENAI_API_KEY", "SSLKEYLOGFILE"):
            del env[name]
    env["PATH"] = os.pathsep.join((str(node.parent), str(pactl.parent), str(Path.home() / ".cargo/bin"), env["PATH"]))
    env["CARGO_TARGET_DIR"] = str(ROOT / "target")
    # These tests use their own local, explicit provider configuration.
    env.pop("RUST_LOG", None)
    env.pop("RUST_BACKTRACE", None)
    report = {"schema": 1, "passed": False, "seed": args.seed, "steps": [],
              "real_api": "not_requested", "proctored": False,
              "screen_share_exclusion_tested": False,
              "scope": "independent_practice_on_main",
              "integration_branch_screen_session_gate_included": False}
    server = None

    def step(name, command, cwd=ROOT, timeout=300, json_result=False):
        print("[RUN] " + name, flush=True)
        start = time.monotonic()
        result = {"name": name, "passed": False}
        report["steps"].append(result)
        try:
            proc = subprocess.run([str(item) for item in command], cwd=cwd, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, timeout=timeout)
            result["exit_code"] = proc.returncode
            if json_result:
                value = json.loads(proc.stdout)
                result["checks"] = value
                result["passed"] = proc.returncode == 0 and (value.get("passed") is True or value.get("success") is True)
            else:
                result["passed"] = proc.returncode == 0
                # Only counts/status, not arbitrary raw child process output.
                if not result["passed"]:
                    result["diagnostic"] = "Run this individual check locally for the test assertion."
            if not result["passed"]:
                raise RuntimeError("step_failed")
        except subprocess.TimeoutExpired:
            result["diagnostic"] = "test_deadline_exceeded"
            raise
        finally:
            result["seconds"] = round(time.monotonic() - start, 3)
            print(("[PASS] " if result["passed"] else "[FAIL] ") + name, flush=True)

    def metadata(repo):
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, env=env).strip()

    try:
        if not (node.is_file() and os.access(node, os.X_OK) and pactl.is_file()
                and os.access(pactl, os.X_OK) and (mock_root / "qa-questions.js").is_file()
                and (mock_root / "node_modules/playwright/package.json").is_file()
                and 0 <= args.seed <= 0xffffffff):
            raise RuntimeError("missing_prerequisite")
        report.update(floaty_commit=metadata(ROOT), mock_commit=metadata(mock_root))
        report["tracked_changes"] = {str(repo.name): bool(subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=repo, env=env)) for repo in (ROOT, mock_root)}
        step("Rust formatting", ["cargo", "fmt", "--all", "--", "--check"])
        step("Rust Clippy", ["cargo", "clippy", "--workspace", "--all-targets", "--", "-D", "warnings"], timeout=600)
        step("Rust workspace tests", ["cargo", "test", "--workspace"], timeout=600)
        step("Build SocketStream", ["cargo", "build", "--workspace"], timeout=600)
        report["cli_sha256"] = hashlib.sha256(cli.read_bytes()).hexdigest()
        step("Intervue unit tests", [node, "--test", *sorted((mock_root / "tests").glob("*.test.mjs"))], mock_root)
        # Do not connect to or replace an unrelated server already on this port.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 5178))
        server = subprocess.Popen([str(node), "server.mjs"], cwd=mock_root, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if server.poll() is not None:
                raise RuntimeError("practice_server_exited")
            try:
                with urllib.request.urlopen("http://127.0.0.1:5178/qa-practice.html", timeout=1) as response:
                    if response.read() == (mock_root / "qa-practice.html").read_bytes():
                        break
            except OSError:
                pass
            time.sleep(.2)
        else:
            raise RuntimeError("practice_server_not_ready")
        step("Randomized written/audio browser practice", [node, "tests/qa-practice.cjs"], mock_root, timeout=120)
        # Preserve the original mock app's ordinary UI behavior.
        for filename in ("browser-smoke.cjs", "answer-window.cjs", "previews.cjs", "delivery.cjs"):
            step("Intervue regression: " + filename, [node, "tests/" + filename], mock_root, timeout=120)
        base = [sys.executable, TESTS / "practice_answer_qa.py", "--cli", cli,
                "--node", node, "--mock-root", mock_root, "--seed", args.seed]
        step("Eight factual mock answers", base + ["--count", "8"], json_result=True)
        step("Local provider HTTP contract", [sys.executable, "-m", "unittest", "discover", "-s", TESTS, "-p", "test_provider_e2e.py"])
        step("Generated audio capture and local transcription",
             [sys.executable, TESTS / "native_generated_audio.py", "--cli", cli, "--pactl", pactl],
             timeout=150, json_result=True)
        report["local_gates_passed"] = True
        if args.real_model:
            report["real_api"] = "failed"
            step("Opt-in real API factual answers", base + ["--count", "2", "--real-model", args.real_model],
                 timeout=240, json_result=True)
            report["real_api"] = "passed"
        report["passed"] = True
    except (Exception, KeyboardInterrupt) as exc:
        report["failure"] = type(exc).__name__
    finally:
        if server is not None and server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
        report["owned_server_stopped"] = server is None or server.poll() is not None
        report["passed"] &= report["owned_server_stopped"]
        args.report.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=args.report.parent, delete=False) as output:
            json.dump(report, output, indent=2)
            output.write("\n")
            temporary_path = Path(output.name)
        temporary_path.replace(args.report)
        print("Report: " + str(args.report), flush=True)
        print(json.dumps({"passed": report["passed"], "local_gates_passed": report.get("local_gates_passed", False),
                          "real_api": report["real_api"],
                          "steps_passed": sum(step["passed"] for step in report["steps"]),
                          "steps_total": len(report["steps"])}), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
