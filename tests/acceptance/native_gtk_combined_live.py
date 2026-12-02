#!/usr/bin/env python3
"""Opt-in production-GTK simultaneous audio + screen acceptance check (Linux).

Drives the REAL ``linux-gtk.py`` controller inside a private headless sway
desktop with a private D-Bus/AT-SPI bus, so every control is the shipped one:

  * the fixture Chrome window is chosen through the panel's own "Window…"
    dialog (real helper listing, real ComboBoxText selection),
  * the owned null-sink monitor and the Solo-practice speaker role are chosen
    through the panel's "Audio listening settings" dialog,
  * Start runs through the panel's "Start fresh" button and the real consent
    dialog, and the production preflight launches one ``audio-live
    --read-screen`` child against the SAVED practice provider profile,
  * one automatic screen turn plus one real panel "Capture" click produce the
    screen turns, and a generated spoken clip captured from the owned monitor
    (real Moonshine) produces the spoken turn,
  * Pause / Resume / Stop are pressed on the panel buttons.

The saved practice provider profile answers (real provider, at most three
benign generated requests). Credentials stay in the child environment: they
are never placed in argv, never printed, and are asserted absent from the
report. Private microphone recording, default-sink changes, OCR/portal/vision
payloads and non-owned capture sources are asserted absent.

Run --self-test for guards that need no display, browser, capture or provider.
"""
from __future__ import annotations

import argparse
import importlib.util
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
import native_combined_audio_screen as base

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_TITLE = base.FIXTURE_TITLE
SCREEN_MARKERS = base.SCREEN_MARKERS
SPEECH_WORDS = base.SPEECH_MARKERS["audio-only"]  # ("binary", "search")
PROVIDER_COMBO = ("mock", "ollama", "codex", "openai-compatible")
DEFAULT_SWAY_PREFIX = Path("/home/rashid/floaty-portal-lab/prefix")
DEFAULT_WTYPE = Path("/home/rashid/foreground-qa.BntiGo/lab/wtype-dist/usr/bin/wtype")
DEFAULT_GI_CAIRO = Path("/tmp/opencode/gi-cairo/usr/lib/python3/dist-packages/gi")
START_CONSENT_TEXT = "Start selected sources?"


def practice_profile(path):
    """Read the saved practice provider profile; never echo its secrets."""
    lab.require(path.is_file() and path.stat().st_mode & 0o077 == 0,
                "practice_provider_settings_missing_or_world_readable")
    data = json.loads(path.read_text(encoding="utf-8"))
    active = str(data.get("active_profile") or "")
    item = (data.get("profiles") or {}).get(active) or {}
    settings = dict(item.get("settings") or {})
    profile = {
        "profile": active,
        "provider": str(item.get("provider") or settings.get("SOCKET_STREAM_PROVIDER") or ""),
        "api_key": str(settings.get("SOCKET_STREAM_API_KEY") or ""),
        "base_url": str(settings.get("SOCKET_STREAM_BASE_URL") or ""),
        "model": str(settings.get("SOCKET_STREAM_MODEL") or ""),
        "fallback": str(data.get("fallback_profile") or ""),
    }
    lab.require(all(profile[key] for key in
                    ("profile", "provider", "api_key", "base_url", "model")),
                "practice_provider_profile_incomplete")
    lab.require(profile["provider"] == "openai-compatible",
                "practice_provider_not_openai_compatible:" + profile["provider"])
    return profile


def desktop(root, pulse_server, cli, sway_binary, wtype_binary):
    """Replace the process environment with the private desktop's own."""
    sway_prefix = sway_binary.parent.parent  # .../prefix/usr/bin/sway → .../prefix/usr
    keep = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "XDG_DATA_DIRS")
            if k in os.environ}
    os.environ.clear()
    path = [str(sway_prefix / "bin")]
    if wtype_binary is not None:
        path.append(str(wtype_binary.parent))
    path.append(keep.get("PATH", os.defpath))
    libraries = [str(sway_prefix / "lib/x86_64-linux-gnu")]
    if "LD_LIBRARY_PATH" in keep:
        libraries.append(keep["LD_LIBRARY_PATH"])
    data_dirs = [str(sway_prefix / "share"), keep.get("XDG_DATA_DIRS", "/usr/share")]
    os.environ.update(
        keep, PATH=":".join(path), LD_LIBRARY_PATH=":".join(libraries),
        XDG_DATA_DIRS=":".join(data_dirs),
        HOME=str(root), XDG_RUNTIME_DIR=str(root), TMPDIR=str(root),
        LANG="C.UTF-8", PULSE_SERVER=pulse_server,
        WLR_BACKENDS="headless", WLR_RENDERER="pixman", WLR_LIBINPUT_NO_DEVICES="1",
        XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="sway",
        GTK_MODULES="atk-bridge", GTK_A11Y="always", GDK_BACKEND="wayland",
        GSETTINGS_BACKEND="memory", GIO_USE_VFS="local",
        SOCKET_STREAM_HOME=str(ROOT), SOCKET_STREAM_CLI=str(cli),
        SOCKET_STREAM_CONFIG=str(root / "cfg.json"),
        DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(root / "bus"))


def spawn(command, log=None):
    """Start an owned helper in its own process group so stop_owned works."""
    handle = open(log, "w", encoding="utf-8") if log is not None else None
    proc = subprocess.Popen(
        command, stdout=handle if handle else subprocess.DEVNULL,
        stderr=subprocess.STDOUT if handle else subprocess.DEVNULL,
        start_new_session=True)
    return proc, handle


def wait_for(path, seconds, predicate):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if predicate(path):
                return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def count_events(snapshot):
    counts = {}
    for event in snapshot:
        kind = str(event.get("type", "unknown"))
        counts[kind] = min(100_000, counts.get(kind, 0) + 1)
    return counts


def model_labels(combo):
    """Every visible entry of a ComboBoxText, read through the active text API."""
    model = combo.get_model()
    labels = []
    for index in range(model.iter_n_children(None)):
        combo.set_active(index)
        labels.append(combo.get_active_text() or "")
    return labels


def choose_window(dialog, fixture_title):
    """Pick the fixture window in the production chooser, then confirm it."""
    from gi.repository import Gtk
    combos = []

    def walk(widget):
        if isinstance(widget, Gtk.ComboBoxText):
            combos.append(widget)
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                walk(child)

    walk(dialog)
    lab.require(len(combos) == 1, "window_choice_combo_count:" + str(len(combos)))
    combo = combos[0]
    labels = model_labels(combo)
    matches = [index for index, label in enumerate(labels) if fixture_title in label]
    if len(matches) != 1:
        # Re-run the production helper exactly as the chooser does, so the
        # failure code reports what the private bus listed at click time.
        probe_env = dict(os.environ)
        probe_env["SOCKET_STREAM_GUI_PID"] = str(os.getpid())
        try:
            result = subprocess.run(
                ["/usr/bin/python3", str(ROOT / "scripts/linux-accessibility.py"),
                 "--mode", "windows"], env=probe_env, capture_output=True,
                text=True, timeout=8)
            reprobe = "rc=%d out=%s err=%s" % (
                result.returncode, result.stdout[:300], result.stderr[:200])
        except (OSError, subprocess.SubprocessError) as error:
            reprobe = "reprobe_error:" + str(error)[:150]
        lab.require(False, "fixture_window_choice_matches:" + str(labels)[:200]
                    + "|reprobe:" + reprobe[:400])
    combo.set_active(matches[0])
    dialog.response(Gtk.ResponseType.OK)


def apply_audio(dialog, Gtk, monitor):
    """Select system playback, the owned monitor and Solo practice, then apply."""
    combos, entry = [], None

    def walk(widget):
        nonlocal entry
        if isinstance(widget, Gtk.ComboBoxText):
            combos.append(widget)
            child = widget.get_child()
            if isinstance(child, Gtk.Entry):
                entry = child
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                walk(child)

    walk(dialog)
    lab.require(entry is not None, "audio_device_entry_missing")
    source = next((combo for combo in combos
                   if combo.get_active_id() in ("microphone", "system")), None)
    role = next((combo for combo in combos
                 if combo.get_active_id() in ("interviewee", "interviewer",
                                              "unknown", "practice")), None)
    lab.require(source is not None and role is not None, "audio_dialog_combo_missing")
    if source.get_active_id() != "system":
        source.set_active_id("system")
    role.set_active_id("practice")
    entry.set_text(monitor)
    dialog.response(Gtk.ResponseType.OK)


def self_test(args, report):
    clips = base.load_clips()
    lab.require(all(payload.startswith(b"OggS") and len(payload) > 4096
                    for payload in clips.values()), "clip_ogg_invalid")
    oracle = json.loads(base.ORACLE.read_text(encoding="utf-8"))
    baseline = next(case for case in oracle["cases"] if case["id"] == "baseline")
    readable = " ".join(baseline["initial"]["readable_markers"])
    lab.require(all(marker in readable for marker in SCREEN_MARKERS),
                "oracle_markers_moved")
    lab.require(base.FIXTURE.read_text(encoding="utf-8").count("const audioClips") == 1,
                "audio_clip_declaration_changed")
    profile = practice_profile(args.provider_settings)
    report["practice_provider"] = {"profile": profile["profile"],
                                   "provider": profile["provider"],
                                   "model": profile["model"]}
    lab.require(args.sway.is_file() and os.access(args.sway, os.X_OK), "sway_binary_missing")
    lab.require((args.sway.parent / "swaymsg").is_file(), "swaymsg_missing")
    lab.require((args.sway.parent.parent / "lib/x86_64-linux-gnu"
                 / "libwlroots-0.19.so").is_file(), "libwlroots_missing")
    report["wtype_available"] = args.wtype is not None and args.wtype.is_file()
    lab.require(os.getpid() in base.descendant_pids(os.getpid()),
                "descendant_pids_incomplete")
    report["self_test_checks"] = 7
    report["success"] = True


def run_case(args, root, report, profile):
    lab.require(root.stat().st_uid == os.geteuid() and root.stat().st_mode & 0o077 == 0,
                "private_runtime_invalid")
    desktop(root, args.pulse_server, args.cli, args.sway, args.wtype)
    clips = base.load_clips()
    clip_paths = {}
    for name, payload in clips.items():
        path = root / (name + ".ogg")
        path.write_bytes(payload)
        clip_paths[name] = path

    dbus_proc = launcher = sway = wtype = chrome = None
    dbus_log = sway_log = chrome_log = None
    server = thread = None
    app = None
    sampler = playback = module = None
    sink = "floaty_gtkui_" + re.sub(r"[^a-z0-9]", "", os.urandom(4).hex().lower())
    env = dict(os.environ)
    stamps = []
    stamp_lock = threading.Lock()

    def mark(name, since):
        report.setdefault("phases", {})[name] = round(time.monotonic() - since, 2)

    def stamped():
        with stamp_lock:
            return list(stamps)

    def count(kind):
        return sum(1 for event in stamped() if event.get("type") == kind)

    def completed(prefix):
        return sum(1 for event in stamped()
                   if event.get("type") == "answer_completed"
                   and str(event.get("request_id", "")).startswith(prefix))

    try:
        report["phase"] = "private_bus"
        address = os.environ["DBUS_SESSION_BUS_ADDRESS"]
        dbus_proc, dbus_log = spawn(
            ["dbus-daemon", "--session", "--nofork", "--address=" + address],
            log=root / "dbus.log")
        lab.require(wait_for(root / "bus", 10,
                             lambda p: p.is_socket() if p.exists() else False),
                    "private_bus_failed")
        launcher, _ = spawn([lab.LAUNCHER, "--launch-immediately", "--a11y=1",
                             "--screen-reader=0"], log=root / "atspi.log")
        os.environ["AT_SPI_BUS_ADDRESS"] = lab.private_a11y_address(launcher)
        env = dict(os.environ)
        lab.require(lab.read_helper(env, "windows") == [],
                    "private_bus_not_empty_before_browser")

        report["phase"] = "headless_sway"
        (root / "sway.conf").write_text(
            "xwayland disable\noutput * resolution 1600x1000\n", encoding="utf-8")
        sway, sway_log = spawn([str(args.sway), "-c", str(root / "sway.conf")],
                               log=root / "sway.log")
        lab.require(wait_for(root, 30, lambda _d: any(
            p.is_socket() for p in root.glob("sway-ipc.*.%d.sock" % sway.pid))),
            "private_sway_failed")
        ipc = next(p for p in sorted(root.glob("sway-ipc.*.%d.sock" % sway.pid))
                   if p.is_socket())
        lab.require(wait_for(root, 30, lambda d: any(
                        p.is_socket() for p in d.glob("wayland-*"))),
                    "private_sway_failed")
        wayland = next(p.name for p in sorted(root.glob("wayland-*")) if p.is_socket())
        os.environ["WAYLAND_DISPLAY"] = wayland
        os.environ["SWAYSOCK"] = str(ipc)
        env = dict(os.environ)
        ready = False
        for _ in range(50):
            try:
                if subprocess.run(["swaymsg", "-t", "get_outputs"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=5).returncode == 0:
                    ready = True
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.2)
        lab.require(ready, "sway_not_responding")
        report["wtype_used"] = False
        if args.wtype is not None and args.wtype.is_file():
            wtype, _ = spawn([str(args.wtype), "-s", "119000"])
            report["wtype_used"] = True
        report["sway_display"] = wayland

        report["phase"] = "practice_provider_copy"
        settings_dir = root / ".config" / "socket_stream"
        settings_dir.mkdir(mode=0o700, parents=True)
        saved = args.provider_settings.read_text(encoding="utf-8")
        settings_file = settings_dir / "provider-settings.json"
        settings_file.write_text(saved, encoding="utf-8")
        settings_file.chmod(0o600)
        lab.require(json.loads(saved).get("active_profile") == profile["profile"],
                    "provider_copy_profile_mismatch")

        report["phase"] = "fixture_http"
        server, thread, url = lab.serve_fixture()
        url += "?case=baseline"
        report["fixture_http"] = lab.verify_fixture_http(url)

        report["phase"] = "owned_chrome_start"
        flags = [flag.replace("{root}", str(root)) for flag in base.CHROME_FLAGS]
        chrome, chrome_log = spawn([args.chrome, *flags, url], log=root / "chrome.log")
        lab.OwnedDiagnostics(chrome, root, "chrome")
        deadline = time.monotonic() + 90
        window = None
        while time.monotonic() < deadline:
            windows = lab.read_helper(env, "windows")
            matches = [entry for entry in windows if FIXTURE_TITLE in entry.get("title", "")]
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
        report["pinned_window_title"] = window["title"]
        focused = False
        focus_deadline = time.monotonic() + 15
        while time.monotonic() < focus_deadline:
            try:
                if subprocess.run(["swaymsg", "[pid=%d] focus" % chrome.pid],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=5).returncode == 0:
                    focused = True
                    break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.5)
        lab.require(focused, "chrome_window_focus_failed")

        report["phase"] = "fixture_tree_probe"
        tree = lab.read_helper(env)
        blob = json.dumps(tree, ensure_ascii=False)
        lab.require(all(marker in blob for marker in SCREEN_MARKERS),
                    "fixture_markers_missing_from_atspi_tree")
        report["fixture_tree_markers_verified"] = list(SCREEN_MARKERS)
        report["real_chrome_atspi"] = True

        report["phase"] = "owned_null_sink"
        monitor = sink + ".monitor"
        module = base.create_null_sink(args.pactl, env, sink, report)

        report["phase"] = "gtk_controller"
        import gi
        if args.gi_cairo is not None and Path(args.gi_cairo).is_dir() \
                and str(args.gi_cairo) not in gi.__path__:
            gi.__path__.append(str(args.gi_cairo))
        import cairo  # noqa: F401  (Pycairo types for the GI foreign bridge)
        try:
            gi.require_foreign("cairo")
        except Exception as error:  # noqa: BLE001 - mapped to a stable failure code
            raise lab.LabFailure("gi_cairo_bridge_missing:" + str(error)[:120])
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk, GLib

        spec = importlib.util.spec_from_file_location(
            "gtk_controller", ROOT / "apps/socket_stream_desktop/ui/linux-gtk.py")
        controller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(controller)
        app = controller.create_window()

        def close_app():
            try:
                child = app.proc
                app.on_exit()
                if child is not None and child.poll() is None:
                    try:
                        child.wait(timeout=6)
                    except subprocess.TimeoutExpired:
                        lab.stop_owned(child, grace=4)
            except Exception:  # noqa: BLE001 - cleanup must never mask a failure
                pass

        def pump():
            for _ in range(64):
                if not Gtk.events_pending():
                    break
                Gtk.main_iteration_do(False)

        def hold(check, seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                pump()
                if check():
                    return True
                time.sleep(0.05)
            return False

        def drive_dialog(matcher, handler):
            """Answer the next matching dialog from the nested main loop."""
            state = {"done": False, "error": None}

            def tick():
                if state["done"]:
                    return False
                for top in Gtk.Window.list_toplevels():
                    try:
                        matched = matcher(top)
                    except Exception:  # noqa: BLE001 - unrelated toplevel
                        matched = False
                    if not matched:
                        continue
                    try:
                        handler(top)
                    except BaseException as exc:  # noqa: BLE001 - re-raised below
                        state["error"] = exc
                        try:
                            top.response(Gtk.ResponseType.CANCEL)
                        except Exception:  # noqa: BLE001 - dialog may be gone
                            pass
                    state["done"] = True
                    return False
                return True

            GLib.timeout_add(30, tick)

            def wait(timeout, code):
                deadline = time.monotonic() + timeout
                while not state["done"] and state["error"] is None \
                        and time.monotonic() < deadline:
                    pump()
                if state["error"] is not None:
                    raise state["error"]
                lab.require(state["done"], code)

            return wait

        def buffer_text(view):
            buf = view.get_buffer()
            return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)

        app.show_all()
        for _ in range(10):
            pump()

        report["phase"] = "gtk_configuration"
        app.audio_check.set_active(True)
        app.screen_check.set_active(True)
        app.force_ocr.set_active(False)
        app.portal.set_active(False)
        app.interval.set_value(2)
        app.provider.set_active(PROVIDER_COMBO.index(profile["provider"]))
        app.update_start_button()
        lab.require(app.selected_provider() == profile["provider"],
                    "gtk_provider_combo_mismatch:" + app.selected_provider())
        lab.require(app.env.get("SOCKET_STREAM_BASE_URL") == profile["base_url"]
                    and app.env.get("SOCKET_STREAM_MODEL") == profile["model"]
                    and app.env.get("SOCKET_STREAM_API_KEY") == profile["api_key"],
                    "gtk_provider_settings_not_loaded")
        lab.require(app.env.get("SOCKET_STREAM_PROVIDER") == profile["provider"],
                    "gtk_provider_env_mismatch")
        lab.require(app.fallback_profile == profile["fallback"] == "",
                    "unexpected_fallback_profile:" + str(app.fallback_profile))
        report["gtk_provider"] = {"profile": profile["profile"],
                                  "provider": profile["provider"],
                                  "model": profile["model"],
                                  "host": re.sub(r"^https?://([^/]+).*", r"\1",
                                                 profile["base_url"])}

        report["phase"] = "window_dialog"
        real_run = subprocess.run

        def spy_run(command, **kwargs):
            result = real_run(command, **kwargs)
            if any("linux-accessibility" in str(part) for part in command):
                spy_env = kwargs.get("env") or {}
                report.setdefault("chooser_helper_calls", []).append({
                    "rc": result.returncode,
                    "out": (result.stdout or "")[:500] if isinstance(result.stdout, str) else "",
                    "err": (result.stderr or "")[:300] if isinstance(result.stderr, str) else "",
                    "gui_pid": spy_env.get("SOCKET_STREAM_GUI_PID", ""),
                    "harness_pid": str(os.getpid()),
                    "atspi_in_env": bool(spy_env.get("AT_SPI_BUS_ADDRESS")),
                    "dbus_in_env": bool(spy_env.get("DBUS_SESSION_BUS_ADDRESS")),
                    "timeout": kwargs.get("timeout"),
                })
            return result

        subprocess.run = spy_run
        window_wait = drive_dialog(
            lambda top: isinstance(top, Gtk.Dialog)
            and not isinstance(top, Gtk.MessageDialog)
            and top.get_title() == "Choose question window",
            lambda dialog: choose_window(dialog, FIXTURE_TITLE))
        app.floating.window_button.clicked()
        window_wait(30, "choose_window_dialog_timeout")
        subprocess.run = real_run
        lab.require(app.question_window_target is not None
                    and FIXTURE_TITLE in (app.question_window_title or ""),
                    "window_not_pinned")
        report["window_dialog"] = {"pinned": True,
                                   "title": app.question_window_title}

        report["phase"] = "audio_dialog"
        audio_wait = drive_dialog(
            lambda top: isinstance(top, Gtk.Dialog)
            and not isinstance(top, Gtk.MessageDialog)
            and top.get_title() == "Audio listening settings",
            lambda dialog: apply_audio(dialog, Gtk, monitor))
        app.floating.audio_options_button.clicked()
        audio_wait(30, "audio_dialog_timeout")
        lab.require(app.audio_source == "system"
                    and app.audio_device == monitor
                    and app.speaker_role == "practice",
                    "audio_dialog_selection_invalid:%s/%s/%s" % (
                        app.audio_source, app.audio_device, app.speaker_role))
        report["audio_dialog"] = {"source": app.audio_source,
                                  "device": app.audio_device,
                                  "role": app.speaker_role}

        report["phase"] = "session_start"
        original = app.apply_live_event

        def record(event):
            with stamp_lock:
                stamps.append(event)
            return original(event)

        app.apply_live_event = record
        sampler = base.PulseSampler(args.pactl, env, os.getpid())
        sampler.thread.start()

        consent_wait = drive_dialog(
            lambda top: isinstance(top, Gtk.MessageDialog)
            and top.get_property("text") == START_CONSENT_TEXT,
            lambda dialog: dialog.response(Gtk.ResponseType.OK))
        if app.floating.start_button.get_sensitive():
            start_control = "panel_start_fresh"
            app.floating.start_button.clicked()
        else:
            lab.require(app.start_button.get_sensitive(), "gtk_start_control_inactive")
            start_control = "workspace_start"
            app.start_button.clicked()
        consent_wait(30, "start_consent_missing")
        report["start_control"] = start_control
        started_at = time.monotonic()
        lab.require(hold(lambda: app.live_state.snapshot().get("session_id"), 30),
                    "gtk_session_start_timeout:" + str(
                        app.floating.notice.get_text())[:200])
        session = app.live_state.snapshot()["session_id"]
        lab.require(not str(session).startswith("preflight-"),
                    "gtk_preflight_failed:" + str(app.floating.notice.get_text())[:300])
        lab.require(app.proc is not None and "audio-live" in app.proc.args,
                    "wrong_child_process:" + str(getattr(app.proc, "args", None)))
        argv = [str(part) for part in app.proc.args]
        lab.require(all(flag in argv for flag in
                        ("--read-screen", "--stt", "moonshine", "--provider",
                         profile["provider"], "--speaker-role", "practice")),
                    "child_arguments_missing")
        lab.require("--device" in argv and monitor in argv,
                    "child_device_not_owned_monitor")
        lab.require(all(profile["api_key"] not in part for part in argv),
                    "credential_in_child_argv")
        with open("/proc/%d/environ" % app.proc.pid, "rb") as handle:
            child_environ = handle.read()
        key_match = re.search(rb"SOCKET_STREAM_API_KEY=([^\0]*)", child_environ)
        lab.require(key_match is not None and len(key_match.group(1)) > 0,
                    "credential_missing_from_child_env")
        report["child"] = {"audio_live": True, "device": monitor,
                           "credential_in_argv": False, "credential_in_env": True}
        mark("session_started", started_at)
        lab.require(hold(lambda: app.floating.window.get_mapped(), 10),
                    "panel_window_not_mapped")

        report["phase"] = "capture_started"
        capture_at = time.monotonic()
        lab.require(base.wait_for_capture(args.pactl, env, app.proc.pid, monitor,
                                          True, 40), "capture_did_not_start")
        mark("capture_started", capture_at)

        report["phase"] = "screen_turn"
        screen_at = time.monotonic()
        lab.require(hold(lambda: any(event.get("type") == "screen_read"
                                     and event.get("status") == "ok"
                                     and all(marker in str(event.get("text", ""))
                                             for marker in SCREEN_MARKERS)
                                     for event in stamped()), 45),
                    "screen_read_markers_timeout")
        reads = [event for event in stamped() if event.get("type") == "screen_read"
                 and event.get("status") == "ok"]
        lab.require(reads and all(event.get("source") == "accessibility" for event in reads),
                    "screen_read_source_invalid:" + str(
                        sorted({str(event.get("source")) for event in reads})))
        automatic = hold(lambda: completed("manual-") >= 1, 45)
        report["screen_turn_automatic"] = bool(automatic)
        lab.require(hold(lambda: all(marker in buffer_text(app.floating.screen_view)
                                     for marker in SCREEN_MARKERS), 10),
                    "screen_view_not_rendered")
        lab.require(hold(lambda: app.floating.source_label.get_text() == "Accessibility",
                         10), "screen_source_label_not_rendered")
        mark("screen_answer", screen_at)

        report["phase"] = "panel_capture"
        capture_click_at = time.monotonic()
        reads_before = sum(1 for event in stamped() if event.get("type") == "screen_read")
        started_before = count("answer_started")
        completed_before = count("answer_completed")
        app.floating.capture_button.clicked()
        lab.require(hold(lambda: sum(1 for event in stamped()
                                     if event.get("type") == "screen_read") > reads_before,
                         15), "capture_screen_read_missing")
        capture_turn = hold(lambda: count("answer_started") > started_before, 12)
        report["capture_forced_new_turn"] = bool(capture_turn)
        if capture_turn:
            lab.require(hold(lambda: count("answer_completed") > completed_before, 60),
                        "capture_answer_timeout")
        else:
            lab.require(automatic, "screen_turn_missing")
        mark("panel_capture", capture_click_at)

        report["phase"] = "pause"
        pause_click_at = time.monotonic()
        lab.require(hold(lambda: app.floating.pause_button.get_sensitive(), 10),
                    "pause_control_inactive")
        app.floating.pause_button.clicked()
        lab.require(hold(lambda: any(event.get("type") == "session_paused"
                                     for event in stamped()), 10), "pause_timeout")
        lab.require(base.wait_for_capture(args.pactl, env, app.proc.pid, monitor,
                                          False, 5), "capture_kept_running_while_paused")
        lab.require(hold(lambda: app.floating.pause_button.get_label() == "Resume", 5),
                    "pause_label_not_resume")
        pause_at = time.monotonic()
        quiet_from = len(stamped())
        while time.monotonic() < pause_at + 4:
            pump()
            time.sleep(0.05)
        lab.require(len(stamped()) == quiet_from, "events_published_while_paused")
        resume_at = time.monotonic()
        mark("pause_verified", pause_click_at)

        report["phase"] = "resume"
        resume_click_at = time.monotonic()
        completed_before = count("answer_completed")
        app.floating.pause_button.clicked()
        lab.require(hold(lambda: any(event.get("type") == "session_resumed"
                                     for event in stamped()), 10), "resume_timeout")
        lab.require(base.wait_for_capture(args.pactl, env, app.proc.pid, monitor,
                                          True, 40), "capture_did_not_restart_after_resume")
        lab.require(hold(lambda: app.floating.pause_button.get_label() == "Pause", 5),
                    "resume_label_not_pause")
        lab.require(count("answer_completed") == completed_before,
                    "screen_answer_duplicated_after_resume")
        mark("resume_capture_restart", resume_click_at)

        report["phase"] = "spoken_turn"
        spoken_at = time.monotonic()
        started_before = count("answer_started")
        completed_before = count("answer_completed")
        playback = base.play_clip(env, clip_paths["audio-only"], sink)
        lab.require(playback.wait(timeout=15) == 0, "spoken_playback_failed")
        playback = None
        lab.require(hold(lambda: all(word in " ".join(
            str(event.get("text", "")) for event in stamped()
            if event.get("type") == "transcript_updated").lower()
            for word in SPEECH_WORDS), 40), "spoken_transcript_timeout")
        lab.require(hold(lambda: count("answer_started") > started_before, 60),
                    "spoken_answer_timeout")
        lab.require(hold(lambda: count("answer_completed") > completed_before, 60),
                    "spoken_answer_incomplete")
        report["clip_played_during_screen_session"] = True
        mark("spoken_answer", spoken_at)

        report["phase"] = "rendered_panel"
        lab.require(hold(lambda: all(word in buffer_text(app.floating.transcript).lower()
                                     for word in SPEECH_WORDS), 10),
                    "transcript_widget_missing_spoken_text")
        lab.require(hold(lambda: app.floating.source_label.get_text() == "System audio",
                         10), "spoken_source_label_not_rendered")
        lab.require(hold(lambda: bool(buffer_text(app.floating.answer).strip()), 10),
                    "answer_buffer_empty")
        lab.require(app.floating.window.get_mapped(), "panel_not_mapped")
        history = app.live_state.history()
        lab.require(history, "panel_history_empty")
        lab.require(all(str(item.get("request_id", "")).startswith(("manual-", "spoken-"))
                        for item in history), "history_request_ids_invalid")
        screen_items = [item for item in history
                        if str(item.get("request_id", "")).startswith("manual-")]
        spoken_items = [item for item in history
                        if str(item.get("request_id", "")).startswith("spoken-")]
        lab.require(screen_items and all((item.get("question") or "").strip()
                                         for item in screen_items),
                    "screen_history_question_missing")
        lab.require(len(spoken_items) == 1
                    and any(word in (spoken_items[0].get("question") or "").lower()
                            for word in SPEECH_WORDS),
                    "spoken_history_question_missing")
        answer_text = buffer_text(app.floating.answer)
        spoken_answer = (spoken_items[0].get("answer") or "").strip()
        lab.require(bool(spoken_answer), "spoken_history_answer_empty")
        # The panel renders the content after the shared "Question:/Answer:"
        # envelope; compare against that rendered part.
        from answer_format import answer_parts
        spoken_content = answer_parts(spoken_answer)[1].strip()
        lab.require(bool(spoken_content), "spoken_answer_content_empty")
        rendered = hold(lambda: spoken_content in buffer_text(app.floating.answer), 15)
        answer_text = buffer_text(app.floating.answer)
        report["panel_debug"] = {
            "rendered_spoken_answer": bool(rendered),
            "buffer_length": len(answer_text),
            "spoken_answer_length": len(spoken_answer),
            "buffer_head": answer_text[:400],
            "buffer_tail": answer_text[-400:],
            "history_ids": [str(item.get("request_id", "")) for item in history],
            "turns": [
                {"id": str(item.get("request_id", "")),
                 "q_len": len(str(item.get("question", ""))),
                 "qd_len": len(str(item.get("question_display", ""))),
                 "a_len": len(str(item.get("answer", ""))),
                 "answer_in_buffer": (answer_parts(str(item.get("answer", "")))[1] or "")[:120]
                 if answer_parts(str(item.get("answer", "")))[1] in answer_text else None,
                 "qd_in_buffer": (str(item.get("question_display", ""))[:80]
                                  if str(item.get("question_display", ""))[:80] in answer_text else None)}
                for item in history],
        }
        lab.require(rendered, "spoken_answer_not_rendered_in_panel")
        report["panel"] = {"mapped": True, "history_turns": len(history),
                           "screen_view_markers": True, "transcript_rendered": True,
                           "start_control": start_control}

        report["phase"] = "stop"
        stop_at = time.monotonic()
        child = app.proc
        lab.require(child is not None and child.poll() is None, "child_missing_before_stop")
        frozen = len(stamped())
        app.floating.stop_button.clicked()
        try:
            exit_code = child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            lab.stop_owned(child, grace=5)
            raise lab.LabFailure("child_did_not_stop")
        lab.require(exit_code == 0, "child_exit_code_" + str(exit_code))
        while time.monotonic() < stop_at + 1.5:
            pump()
            time.sleep(0.05)
        lab.require(len(stamped()) == frozen, "events_published_after_stop")
        report["child_exit_code"] = 0
        mark("stopped", stop_at)

        report["phase"] = "event_assertions"
        snapshot = stamped()
        errors = [event for event in snapshot if event.get("type") == "error"]
        lab.require(not errors, "cli_reported_error:" + str(
            [event.get("message") or event.get("text") for event in errors[:3]])[:200])
        lab.require(not any(event.get("type") == "answer_cancelled" for event in snapshot),
                    "answer_cancelled_during_session")
        forbidden = {"ocr", "portal", "screenshot", "region", "pixel", "vision"}
        lab.require(not any(event.get("source") in forbidden for event in snapshot),
                    "ocr_or_portal_source_event")
        started = count("answer_started")
        lab.require(2 <= started <= 3,
                    "provider_request_count_out_of_bounds:" + str(started))
        lab.require(count("answer_started") == count("answer_completed"),
                    "answer_started_completed_mismatch")
        ai_inputs = [str(event.get("text", "")) for event in snapshot
                     if event.get("type") == "ai_input"]
        lab.require(len(ai_inputs) == started, "ai_input_count_mismatch")
        lab.require(any(all(marker in text for marker in SCREEN_MARKERS)
                        for text in ai_inputs), "screen_ai_input_markers_missing")
        lab.require(any(all(word in text.lower() for word in SPEECH_WORDS)
                        for text in ai_inputs), "spoken_ai_input_transcript_missing")
        lab.require(not any("image_url" in text or "data:image" in text
                            or "base64" in text for text in ai_inputs),
                    "vision_payload_sent")
        lab.require(all(len(text) <= 200_000 for text in ai_inputs),
                    "ai_input_unbounded")
        questions = [event for event in snapshot if event.get("type") == "question_detected"]
        spoken_questions = [event for event in questions
                            if str(event.get("request_id", "")).startswith("spoken-")]
        lab.require(len(spoken_questions) == 1
                    and spoken_questions[0].get("source") == "playback",
                    "spoken_question_event_invalid")
        report["provider_request_count"] = started
        report["cli_event_counts"] = dict(count_events(snapshot))
        report["ai_input_count"] = len(ai_inputs)

        report["phase"] = "audio_boundary_assertions"
        sampler.join()
        samples = sampler.snapshot()
        lab.require(samples, "pulse_sampler_produced_no_samples")
        lab.require(not sampler.failures,
                    "pulse_sampler_failures:" + str(sampler.failures[:2]))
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
        report.setdefault("cli_event_counts", count_events(stamped()))
        if playback is not None and playback.poll() is None:
            playback.terminate()
            try:
                playback.wait(timeout=5)
            except subprocess.TimeoutExpired:
                playback.kill()
                playback.wait(timeout=3)
        if app is not None:
            close_app()
        if sampler is not None:
            sampler.join()
        actions = []
        if chrome is not None:
            actions.append(("chrome_stop", lambda: lab.stop_owned(chrome, grace=8)))
        if server is not None:
            actions.extend([
                ("fixture_server_shutdown", server.shutdown),
                ("fixture_server_close", server.server_close),
                ("fixture_server_thread", lambda: thread.join(timeout=3))])
        if launcher is not None:
            actions.append(("atspi_launcher_stop",
                            lambda: lab.stop_owned(launcher, grace=5)))
        if wtype is not None:
            actions.append(("wtype_stop", lambda: lab.stop_owned(wtype, grace=3)))
        if sway is not None:
            actions.append(("sway_stop", lambda: lab.stop_owned(sway, grace=6)))
        if dbus_proc is not None:
            actions.append(("dbus_stop", lambda: lab.stop_owned(dbus_proc, grace=4)))
        for handle in (sway_log, dbus_log, chrome_log):
            if handle is not None:
                actions.append(("log_close", handle.close))
        failures = lab.cleanup_owned(actions)
        if module is not None and str(module).isdecimal():
            try:
                pulse = subprocess.run(
                    [str(args.pactl), "unload-module", str(module)], env=env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6)
                report["owned_sink_removed"] = pulse.returncode == 0 \
                    and not base.sink_present(args.pactl, env, sink)
            except (subprocess.SubprocessError, OSError):
                report["owned_sink_removed"] = False
        if not report.get("owned_sink_removed", False):
            report["owned_sink_removed"] = False
            report["success"] = False
        if failures:
            report["cleanup_failures"] = failures
            report["success"] = False


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chrome", type=Path, default=Path("/opt/google/chrome/chrome"))
    parser.add_argument("--cli", type=Path, default=ROOT / "target/debug/socket_stream")
    parser.add_argument("--pactl", type=Path)
    parser.add_argument("--sway", type=Path, default=DEFAULT_SWAY_PREFIX / "usr/bin/sway")
    parser.add_argument("--wtype", type=Path, default=DEFAULT_WTYPE)
    parser.add_argument("--gi-cairo", type=Path, default=DEFAULT_GI_CAIRO)
    parser.add_argument("--provider-settings", type=Path,
                        default=Path.home() / ".config/socket_stream/provider-settings.json")
    parser.add_argument("--output", type=Path, help="optional path for the JSON report")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    report = {"schema": 1, "test": "native_gtk_combined_live", "success": False,
              "external_ai": True, "loopback_provider": False,
              "real_chrome_atspi": False, "real_moonshine_stt": True,
              "gtk_production_controls": True, "owned_null_sink_only": True,
              "physical_microphone_used": None, "ocr_or_portal_used": False,
              "vision_payloads_sent": False, "only_generated_html": True,
              "screenshots_taken": False}
    try:
        lab.require(sys.platform.startswith("linux"), "linux_required")
        if args.self_test:
            self_test(args, report)
        else:
            lab.require(os.geteuid() != 0, "run_as_logged_in_nonroot_user")
            lab.require(args.chrome.is_absolute() and args.chrome.is_file()
                        and os.access(args.chrome, os.X_OK), "chrome_binary_invalid")
            with args.chrome.open("rb") as source:
                lab.require(source.read(4) == b"\x7fELF", "use_chrome_elf_not_mime_wrapper")
            lab.require(args.cli.is_absolute() and args.cli.is_file()
                        and os.access(args.cli, os.X_OK), "cli_binary_invalid")
            lab.require(args.pactl and args.pactl.is_absolute() and args.pactl.is_file(),
                        "pactl_binary_invalid")
            lab.require(shutil.which("dbus-daemon") and shutil.which("ffmpeg"),
                        "native_dependency_missing")
            runtime = os.environ.get("XDG_RUNTIME_DIR", "")
            pulse_native = Path(runtime) / "pulse" / "native"
            lab.require(pulse_native.exists()
                        and stat.S_ISSOCK(pulse_native.stat().st_mode),
                        "pulse_native_socket_missing")
            args.pulse_server = "unix:" + str(pulse_native)
            args.sway = args.sway.resolve()
            lab.require(args.sway.is_file() and os.access(args.sway, os.X_OK),
                        "sway_binary_missing")
            lab.require((args.sway.parent / "swaymsg").is_file(), "swaymsg_missing")
            if args.wtype is not None and not args.wtype.is_file():
                args.wtype = None
            report["uid"] = os.geteuid()
            report["fixture_sha256"] = lab.sha256(base.FIXTURE)
            report["cli_sha256"] = lab.sha256(args.cli)
            profile = practice_profile(args.provider_settings)
            report["practice_provider"] = {"profile": profile["profile"],
                                           "provider": profile["provider"],
                                           "model": profile["model"]}
            root = Path(tempfile.mkdtemp(prefix="floaty-gtk-ui-"))
            root.chmod(0o700)
            report["runtime_root"] = str(root)
            run_case(args, root, report, profile)
            if report.get("success"):
                shutil.rmtree(root, ignore_errors=True)
                report.pop("runtime_root", None)
    except lab.LabFailure as error:
        report["success"] = False
        code = re.sub(r"[^\x20-\x7e]", "?", str(error))[:300]
        report["failure_code"] = code if re.fullmatch(r"[\x20-\x7e]{1,300}", code) \
            else "native_check_failed"
    except KeyboardInterrupt:
        report["success"] = False
        report["failure_code"] = "cancelled"
    except Exception as error:  # noqa: BLE001 - the report must always print
        report["success"] = False
        report["failure_code"] = "native_harness_failed"
        report["failure_type"] = type(error).__name__ + ": " + str(error)[:300]
    saved_key = ""
    try:
        saved_key = practice_profile(args.provider_settings)["api_key"]
    except Exception:  # noqa: BLE001 - report printing must not be blocked
        saved_key = ""
    if saved_key and saved_key in json.dumps(report, sort_keys=True):
        report["success"] = False
        report["failure_code"] = "credential_leak_in_report"
        report.pop("practice_provider", None)
    report["credential_absent_from_report"] = not (
        saved_key and saved_key in json.dumps(report, sort_keys=True))
    text = json.dumps(report, sort_keys=True, indent=2)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report.get("success") else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM,
                  lambda _signum, _frame: (_ for _ in ()).throw(KeyboardInterrupt()))
    raise SystemExit(main())
