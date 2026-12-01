"""Readiness probes only. Never reads screen text or opens a recording device."""
import os
from pathlib import Path
import shutil
import selectors
import subprocess
import sys
import time
from types import SimpleNamespace


def _probe(args, *, timeout=3, env=None, **_kwargs):
    """Cap stdout while reading, not after an unbounded communicate()."""
    child = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    data = bytearray()
    deadline = time.monotonic() + timeout
    selector = selectors.DefaultSelector()
    try:
        os.set_blocking(child.stdout.fileno(), False)
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            if not selector.select(remaining):
                raise subprocess.TimeoutExpired(args, timeout)
            chunk = os.read(child.stdout.fileno(), 4096)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > 65536:
                raise OSError("Readiness probe output exceeded its limit")
        status = child.wait(timeout=max(0.001, deadline - time.monotonic()))
        return SimpleNamespace(returncode=status, stdout=data.decode("utf-8", "replace"))
    finally:
        selector.close()
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        child.stdout.close()


def x11_capture_backend(env=None, which=shutil.which):
    """X11 root-capture backend the Rust core will use; None when not X11.

    Mirrors ``capture.rs``: ImageMagick ``import`` first, then ffmpeg's
    x11grab. Wayland and portal selection are deliberately untouched.
    """
    env = os.environ if env is None else env
    if env.get("WAYLAND_DISPLAY") or not env.get("DISPLAY"):
        return None
    if which("import"):
        return "import"
    if which("ffmpeg"):
        return "ffmpeg"
    return "unavailable"


def check_sources(audio, screen, source, device, root, *, run=_probe,
                  which=shutil.which, env=None, ocr=True):
    env = os.environ if env is None else env
    errors = []
    notes = ["OS access may still require approval; a readiness check is not a permission grant."]
    if not audio and not screen:
        return ["Select audio and/or screen."], notes
    if audio:
        if not which("ffmpeg"):
            errors.append("Audio needs FFmpeg. Run dependency setup.")
        elif not which("pactl"):
            notes.append("PulseAudio CLI tools are unavailable; default audio devices use "
                         "PipeWire's pulse-compatible monitor. Install pulseaudio-utils to "
                         "select explicit devices.")
        else:
            try:
                result = run(["pactl", "list", "short", "sources"], capture_output=True,
                             text=True, timeout=3, check=False)
                names = {line.split()[1] for line in result.stdout[:65536].splitlines()
                         if len(line.split()) >= 2}
                if result.returncode != 0:
                    errors.append("Cannot access the audio server. Check the desktop session and audio permissions.")
                else:
                    selected = device.strip() or "default"
                    if selected == "default":
                        setting = "get-default-sink" if source == "system" else "get-default-source"
                        default = run(["pactl", setting], capture_output=True, text=True,
                                      timeout=3, check=False)
                        selected = default.stdout.strip() + (".monitor" if source == "system" else "")
                    if selected not in names:
                        errors.append("Selected audio input/monitor is unavailable. Choose an available device in Audio options.")
            except (OSError, subprocess.TimeoutExpired):
                errors.append("Audio readiness check timed out or could not run. Check the audio service.")
        worker = Path(root) / "target/native-helpers/moonshine/socket_stream_moonshine/socket_stream_moonshine"
        if not worker.is_file() or not os.access(worker, os.X_OK):
            errors.append("Bundled Moonshine speech engine is missing or not executable. Reinstall the release.")
    if screen:
        try:
            python = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
            result = run([python, "-c",
                          "import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi"],
                         capture_output=True, text=True, timeout=3, check=False)
            if result.returncode:
                errors.append("Screen reading needs AT-SPI2 and Python GI. Run dependency setup and enable Accessibility.")
        except (OSError, subprocess.TimeoutExpired):
            errors.append("Accessibility readiness check could not run. Check the desktop accessibility service.")
        if which("gdbus"):
            try:
                bus = run(["gdbus", "call", "--session", "--dest", "org.a11y.Bus",
                           "--object-path", "/org/a11y/bus", "--method", "org.a11y.Bus.GetAddress"],
                          capture_output=True, text=True, timeout=3, check=False)
                if bus.returncode != 0:
                    errors.append("Cannot reach the desktop accessibility bus. Enable Accessibility in the logged-in desktop session.")
                else:
                    status = run(["gdbus", "call", "--session", "--dest", "org.a11y.Bus",
                                  "--object-path", "/org/a11y/bus", "--method",
                                  "org.freedesktop.DBus.Properties.Get", "org.a11y.Status", "IsEnabled"],
                                 capture_output=True, text=True, timeout=3, check=False)
                    if status.returncode == 0 and "false" in status.stdout.lower():
                        notes.append("Desktop toolkit accessibility is disabled. Enable it in the desktop "
                                     "accessibility settings, or run: gsettings set org.gnome.desktop.interface "
                                     "toolkit-accessibility true. Restart an application if it still exposes no text.")
                    elif status.returncode != 0:
                        notes.append("The accessibility bus is reachable, but its toolkit status could not be checked.")
            except (OSError, subprocess.TimeoutExpired):
                errors.append("Accessibility bus check could not run. Check the desktop session.")
        else:
            notes.append("Accessibility bus connectivity was not checked because gdbus is unavailable.")
        # Accessibility-only reads must not be blocked by a pixel backend. A
        # backend is needed only when the user explicitly enabled local OCR.
        if ocr:
            backend = x11_capture_backend(env, which)
            if backend == "unavailable":
                errors.append(
                    "X11 screen capture needs ImageMagick's import or ffmpeg with x11grab. "
                    "Install either, then start again.")
            elif backend == "ffmpeg":
                notes.append(
                    "X11 capture uses ffmpeg x11grab because ImageMagick's import is unavailable.")
            notes.append("Authorized local OCR needs pixels; approve the OS screen chooser. Cancelling stops that read.")
        else:
            notes.append("Screen reading uses accessibility text first; local OCR remains disabled.")
        notes.append("ScreenCast consent selects only approved window or monitor; cancelling stops that read.")
    return errors, notes
