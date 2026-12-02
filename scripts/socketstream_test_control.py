#!/usr/bin/env python3
"""Bounded local test controls for the SocketStream OpenCode adapter.

The adapter exposes only synthetic, local operations:

* ``start --mode preview`` launches the Linux GTK shell with the built-in
  preview sample (no screen or audio capture).
* ``start --mode replay`` runs the bundled JSONL replay fixture through the
  local CLI (no screen/audio capture and no provider request).
* ``status`` reads the last run's state without exposing captured content.
* ``stop`` terminates the exact owned process after verifying its start token.
* ``ocr-test --fixture sample-code`` runs local OCR on a bundled image only.

No arbitrary command, path, provider, or capture flag is accepted. Capture
remains an explicit in-app user action and is intentionally not exposed here.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE_DIR = ROOT / "target" / "socketstream-test-control"
REPLAY_FIXTURE = ROOT / "tests/fixtures/live_practice/events.jsonl"
PREVIEW_LAUNCHER = ROOT / "scripts/start-linux.sh"
OCR_FIXTURES = {"sample-code": ROOT / "tests/fixtures/sample-code.png"}
START_MODES = ("preview", "replay")
MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_STATUS_EVENTS = 10_000
STOP_GRACE_SECONDS = 5.0
CLI_CANDIDATES = (
    "target/debug/socket_stream",
    "target/debug/bin/socket_stream",
    "bin/socket_stream",
    "target/release/socket_stream",
)
PASS_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "TERM",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "DBUS_SESSION_BUS_ADDRESS",
    "XAUTHORITY",
    "PYTHONPATH",
    "SOCKET_STREAM_CLI",
    "SOCKET_STREAM_HOME",
    "SOCKET_STREAM_OVERLAY",
)


_ACTIVE: dict[int, subprocess.Popen] = {}


class ControlError(Exception):
    """A bounded, user-facing control failure."""


def state_dir() -> Path:
    override = os.environ.get("SOCKET_STREAM_TEST_STATE_DIR")
    path = Path(override).expanduser() if override else DEFAULT_STATE_DIR
    path = path.resolve()
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def state_path() -> Path:
    return state_dir() / "state.json"


def cli_path() -> Path | None:
    override = os.environ.get("SOCKET_STREAM_CLI")
    if override:
        candidate = Path(override).expanduser().resolve()
        return candidate if candidate.is_file() and os.access(candidate, os.X_OK) else None
    return next((path for path in (ROOT / item for item in CLI_CANDIDATES) if path.is_file()), None)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _process_token(pid: int) -> str | None:
    """Return a stable start token so PID reuse cannot target another process."""
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        stat = stat_path.read_text(encoding="utf-8")
        fields = stat.rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return None
        return "proc:" + fields[19]
    except (OSError, IndexError):
        pass
    try:
        output = subprocess.check_output(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
        return "ps:" + output if output else None
    except (OSError, subprocess.SubprocessError):
        return None


def _running(pid: int | None, token: str | None) -> bool:
    if not isinstance(pid, int) or pid <= 0 or not token:
        return False
    owned = _ACTIVE.get(pid)
    if owned is not None and owned.poll() is not None:
        return False
    if _process_token(pid) != token:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_state() -> dict:
    try:
        value = json.loads(state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ControlError("control state is unreadable; remove target/socketstream-test-control") from error
    return value if isinstance(value, dict) else {}


def _write_state(state: dict) -> None:
    directory = state_dir()
    handle, temporary = tempfile.mkstemp(prefix=".state-", dir=directory, text=True)
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            json.dump(state, output, indent=2, sort_keys=True)
            output.write("\n")
        os.replace(temporary, state_path())
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _child_env(preview: bool) -> dict[str, str]:
    env = {name: os.environ[name] for name in PASS_ENV if name in os.environ}
    if preview:
        env["SOCKET_STREAM_PREVIEW_DEMO"] = "1"
        env.pop("SOCKET_STREAM_CLI", None)
    return env


def _count_events(path: Path) -> int | None:
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > MAX_LOG_BYTES:
        return None
    try:
        with path.open("rb") as stream:
            return sum(1 for line in stream if line.strip())
    except OSError:
        return None


def _log_info(state: dict) -> dict:
    raw = state.get("log")
    result = {"log_bytes": None, "events": None}
    if not isinstance(raw, str):
        return result
    path = state_dir() / raw
    try:
        result["log_bytes"] = path.stat().st_size
    except OSError:
        return result
    if state.get("mode") == "replay" and (result["log_bytes"] or 0) <= MAX_LOG_BYTES:
        events = _count_events(path)
        result["events"] = min(events, MAX_STATUS_EVENTS) if events is not None else None
    return result


def _infer_exit_code(state: dict) -> int | None:
    """Infer replay success only when the bounded fixture ended normally."""
    if state.get("mode") != "replay" or not isinstance(state.get("log"), str):
        return None
    path = state_dir() / state["log"]
    try:
        if path.stat().st_size > MAX_LOG_BYTES:
            return None
        last = ""
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if line.strip():
                    last = line
        if not last:
            return None
        return 0 if json.loads(last).get("type") == "session_stopped" else None
    except (OSError, ValueError):
        return None


def _public_status(state: dict) -> dict:
    pid = state.get("pid")
    token = state.get("token")
    running = _running(pid, token)
    mode = state.get("mode")
    exit_code = state.get("exit_code")
    if exit_code is None and not running:
        exit_code = _infer_exit_code(state)
    return {
        "schema": 1,
        "run_id": state.get("run_id"),
        "mode": mode,
        "pid": pid if isinstance(pid, int) else None,
        "running": running,
        "started_at": state.get("started_at"),
        "stopped_at": state.get("stopped_at"),
        "exit_code": exit_code,
        "capture": "none",
        "scope": "synthetic-preview" if mode == "preview" else "synthetic-replay" if mode == "replay" else None,
        **_log_info(state),
    }


def _lock():
    handle = state_dir() / "control.lock"
    stream = handle.open("a+", encoding="utf-8")
    os.chmod(handle, 0o600)
    fcntl.flock(stream, fcntl.LOCK_EX)
    return stream


def _signal_owned(pid: int, sig: int) -> None:
    """Signal the exact owned process group created by ``start`` only."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def start(mode: str) -> dict:
    if mode not in START_MODES:
        raise ControlError("start mode must be preview or replay")
    if mode == "preview" and sys.platform != "linux":
        raise ControlError("the preview launcher is verified on Linux only")
    if mode == "preview" and not os.access(PREVIEW_LAUNCHER, os.X_OK):
        raise ControlError("scripts/start-linux.sh is not executable")
    fixture = REPLAY_FIXTURE
    if mode == "replay" and not fixture.is_file():
        raise ControlError("synthetic replay fixture is missing")
    cli = cli_path()
    if mode == "replay" and cli is None:
        raise ControlError("SocketStream CLI not found; build it with: cargo build -p socket_stream")
    with _lock():
        previous = _read_state()
        if _running(previous.get("pid"), previous.get("token")):
            raise ControlError(f"a synthetic run is already active (pid {previous['pid']})")
        run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
        run_dir = state_dir() / run_id
        run_dir.mkdir(mode=0o700)
        log = run_dir / "events.jsonl" if mode == "replay" else run_dir / "launcher.log"
        if mode == "replay":
            command = [str(cli), "replay-events", "--file", str(fixture)]
            cwd = ROOT
        else:
            command = [str(PREVIEW_LAUNCHER)]
            cwd = ROOT
        with log.open("xb") as output:
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                env=_child_env(preview=mode == "preview"),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        _ACTIVE[process.pid] = process
        token = _process_token(process.pid)
        state = {
            "schema": 1,
            "run_id": run_id,
            "mode": mode,
            "pid": process.pid,
            "token": token,
            "started_at": _utc_now(),
            "stopped_at": None,
            "exit_code": None,
            "log": f"{run_id}/{log.name}",
            "command": Path(command[0]).name,
            "capture": "none",
        }
        _write_state(state)
        return _public_status(state)


def status() -> dict:
    state = _read_state()
    if not state:
        return {"schema": 1, "run_id": None, "mode": None, "pid": None,
                "running": False, "capture": "none", "scope": None,
                "started_at": None, "stopped_at": None, "exit_code": None,
                "log_bytes": None, "events": None}
    state = dict(state)
    if not _running(state.get("pid"), state.get("token")) and state.get("stopped_at") is None:
        state["stopped_at"] = _utc_now()
        _write_state(state)
    return _public_status(state)


def stop() -> dict:
    with _lock():
        state = _read_state()
        if not state:
            return {"schema": 1, "stopped": False, "reason": "no run recorded",
                    "capture": "none"}
        pid = state.get("pid")
        token = state.get("token")
        if not _running(pid, token):
            owned = _ACTIVE.pop(pid, None) if isinstance(pid, int) else None
            if owned is not None:
                owned.poll()
                state["exit_code"] = owned.returncode
            state["stopped_at"] = state.get("stopped_at") or _utc_now()
            _write_state(state)
            return {**_public_status(state), "stopped": False, "reason": "already exited"}
        _signal_owned(pid, signal.SIGTERM)
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        while time.monotonic() < deadline and _running(pid, token):
            time.sleep(0.05)
        if _running(pid, token):
            _signal_owned(pid, signal.SIGKILL)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and _running(pid, token):
                time.sleep(0.05)
        owned = _ACTIVE.pop(pid, None) if isinstance(pid, int) else None
        if owned is not None:
            try:
                owned.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            state["exit_code"] = owned.returncode
        state["stopped_at"] = _utc_now()
        _write_state(state)
        return {**_public_status(state), "stopped": True, "reason": "terminated"}


def ocr_test(fixture: str) -> dict:
    path = OCR_FIXTURES.get(fixture)
    if path is None:
        raise ControlError("fixture must be sample-code")
    if not path.is_file():
        raise ControlError("bundled OCR fixture is missing")
    cli = cli_path()
    if cli is None:
        raise ControlError("SocketStream CLI not found; build it with: cargo build -p socket_stream")
    environment = _child_env(preview=False)
    environment.pop("SOCKET_STREAM_CLI", None)
    try:
        completed = subprocess.run(
            [str(cli), "ocr", "--file", str(path)],
            cwd=str(ROOT),
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired as error:
        raise ControlError("local OCR did not finish within 90 seconds") from error
    output = (completed.stdout or "")[:16_384]
    identifiers = [name for name in ("twoSum", "target") if name in output]
    passed = completed.returncode == 0 and len(identifiers) == 2
    return {
        "schema": 1,
        "fixture": fixture,
        "passed": passed,
        "exit_code": completed.returncode,
        "identifiers_retained": identifiers,
        "characters": len(output),
        "capture": "none",
        "backend_scope": "local fixture OCR (Apple Vision on macOS, Tesseract on Linux); no screen capture",
        "excerpt": " ".join(output.split())[:400] if passed else "",
        "error": "" if passed else (completed.stderr or "local OCR did not retain both identifiers")[:400],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    start_parser = subcommands.add_parser("start")
    start_parser.add_argument("--mode", choices=START_MODES, default="preview")
    subcommands.add_parser("status")
    subcommands.add_parser("stop")
    ocr_parser = subcommands.add_parser("ocr-test")
    ocr_parser.add_argument("--fixture", choices=tuple(OCR_FIXTURES), default="sample-code")
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            result = start(args.mode)
        elif args.command == "status":
            result = status()
        elif args.command == "stop":
            result = stop()
        else:
            result = ocr_test(args.fixture)
    except ControlError as error:
        print(json.dumps({"schema": 1, "ok": False, "error": str(error)}))
        return 2
    print(json.dumps({"schema": 1, "ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
