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


def screen_backend(env=None, which=shutil.which):
    """Backend the Rust core will use for pixels; mirrors capture.rs.

    ``portal`` means the desktop's ScreenCast chooser decides exactly which
    window or monitor is shared, so pixels are never broader than that choice.
    """
    env = os.environ if env is None else env
    wayland = bool(env.get("WAYLAND_DISPLAY"))
    desktop = (env.get("XDG_CURRENT_DESKTOP") or "").lower()
    if wayland:
        compositor = any(name in desktop for name in ("gnome", "kde", "plasma"))
        if compositor or not which("grim"):
            return "portal"
        return "grim"
    if env.get("DISPLAY"):
        return "x11"
    return "unavailable"


def portal_expected(env=None, which=shutil.which):
    """True when starting a screen session will open the OS ScreenCast chooser."""
    return screen_backend(env, which) == "portal"


def _portal_errors(run, which, root):
    errors = []
    if not which("gdbus"):
        errors.append(
            "Screen reading on this desktop needs the XDG ScreenCast portal; "
            "install GLib's gdbus (glib2) and run dependency setup.")
    if not which("gst-inspect-1.0"):
        errors.append(
            "Screen reading on this desktop needs GStreamer with the PipeWire source; "
            "run dependency setup.")
    else:
        try:
            source = run(["gst-inspect-1.0", "pipewiresrc"], capture_output=True,
                         text=True, timeout=3, check=False)
            if source.returncode != 0:
                errors.append(
                    "GStreamer's pipewiresrc element is missing; install the PipeWire "
                    "GStreamer plugin, then start the session again.")
        except (OSError, subprocess.TimeoutExpired):
            errors.append("GStreamer readiness check timed out; check the desktop session.")
    try:
        probe = run([sys.executable, "-c",
                     "import dbus, gi; gi.require_version('Gst', '1.0'); "
                     "from gi.repository import Gst"],
                    capture_output=True, text=True, timeout=3, check=False)
        if probe.returncode:
            errors.append(
                "The ScreenCast helper needs python3-dbus, Python GI and GStreamer. "
                "Run dependency setup.")
    except (OSError, subprocess.TimeoutExpired):
        errors.append("ScreenCast helper readiness check could not run.")
    helper = Path(root) / "scripts/linux-portal-capture.py"
    if not helper.is_file():
        errors.append(
            "Bundled ScreenCast capture helper is missing or not executable. "
            "Reinstall the release.")
    return errors


def check_sources(audio, screen, source, device, root, *, run=_probe,
                  which=shutil.which, ocr=False, env=None):
    """Return ``(errors, notes)``. ``ocr`` adds local-OCR readiness only when
    the user enabled the OCR fallback, so a missing Tesseract never blocks
    accessibility-only sessions."""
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
        backend = screen_backend(env, which)
        if backend == "unavailable":
            errors.append(
                "No working screenshot backend for this desktop session. On Wayland use "
                "a desktop with the ScreenCast portal; on X11 install ImageMagick's import.")
        elif backend == "portal":
            errors.extend(_portal_errors(run, which, root))
            notes.append(
                "Pixels come from the desktop ScreenCast chooser; only the window or "
                "monitor you pick is captured, and cancelling stops that read.")
        if ocr:
            configured = env.get("SOCKET_STREAM_TESSERACT") or "tesseract"
            if not which(configured):
                errors.append(
                    "Local OCR fallback needs Tesseract on PATH or SOCKET_STREAM_TESSERACT "
                    "set to an executable Tesseract. Install it or point that variable at the "
                    "bundled runtime binary, then start again.")
            elif not (which("magick") or which("convert")):
                notes.append(
                    "Image-region OCR needs ImageMagick's convert; without it the fallback "
                    "reads the whole approved frame instead of cropped regions.")
        notes.append("Screen reading prefers accessibility. When authorized OCR needs pixels, approve the OS screen chooser; cancelling stops that read.")
    return errors, notes
