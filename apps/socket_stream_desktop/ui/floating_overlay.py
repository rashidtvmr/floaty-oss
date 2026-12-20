"""Floating answer panel for the Linux live-practice workflow.

The panel renders the question and the model answer produced by
``socket_stream observe-live`` (or ``audio-live``). It applies the best-effort
exclusion plan from :mod:`overlay_guard`. Focus changes and screen-share
detection never hide it; only an explicit user hide/close action does.

The module imports cleanly with no GTK installed so it can be unit tested
headless; GTK is imported lazily inside :class:`FloatingOverlay`.

Standalone use::

    python3 floating_overlay.py --provider ollama
    python3 floating_overlay.py --stdin < events.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from live_state import LiveState  # noqa: E402  (path set above)
from diagnostics import DiagnosticJournal  # noqa: E402  (path set above)
from answer_format import answer_parts, conversation_turn_runs  # noqa: E402
from conversation_reader import ConversationReader  # noqa: E402
from ui_theme import install_theme, style  # noqa: E402
from capture_rules import PANEL_APP_ID, PANEL_WM_CLASS  # noqa: E402  (path set above)
from overlay_guard import (  # noqa: E402  (path set above)
    SESSION_WAYLAND,
    ScreenShareWatcher,
    backend_is_x11,
    build_plan,
    detect_session,
    display_is_x11,
    ensure_panel_backend,
    manual_drag_position,
    needs_manual_drag,
    should_hide,
)

WINDOW_TITLE = "SocketStream — Practice Answer"
ANSWER_LIMIT = 64_000
DEFAULT_PANEL_OPACITY = 0.90
PANEL_SIZE = (720, 620)
COMPACT_PANEL_SIZE = (560, 456)
JOURNAL = DiagnosticJournal(session_id="overlay")


def parse_opacity(value):
    """Background opacity; glyphs remain opaque for legible glass panels."""
    try:
        opacity = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("opacity must be a number from 0.55 to 1.0") from exc
    if not 0.55 <= opacity <= 1.0:
        raise argparse.ArgumentTypeError("opacity must be from 0.55 to 1.0")
    return opacity


def repo_root() -> Path:
    return _HERE.parents[2]


def input_region_rects(rects, size, locked):
    """Pure planner for the panel's X11 input shape (hover pass-through).

    ``rects`` lists input-active areas ``(x, y, width, height)`` relative to
    the panel window; ``size`` is the window ``(width, height)``. With
    ``locked`` the whole window accepts input again (text selection and
    scrolling mode). Otherwise only the given areas accept input and the
    remaining background passes hover and clicks through to the window below.

    Returns clamped, non-empty rectangles; degenerate and out-of-window rects
    are dropped so the shape never grows beyond the panel.
    """
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        return []
    if locked:
        return [(0, 0, width, height)]
    regions = []
    for x, y, w, h in rects:
        try:
            x, y, w, h = int(x), int(y), int(w), int(h)
        except (TypeError, ValueError):
            continue
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(width, x + w), min(height, y + h)
        if x1 <= x0 or y1 <= y0:
            continue
        regions.append((x0, y0, x1 - x0, y1 - y0))
    return regions


def load_saved_appearance():
    """Best-effort saved appearance for the standalone panel; never raises.

    The GTK shell loads the same ``desktop.appearance`` block, so the
    standalone panel restores the persisted cursor-blending choice too.
    """
    try:
        from shortcuts import load_appearance
        return load_appearance()
    except Exception:  # noqa: BLE001 - missing or invalid config keeps defaults
        return {}


def persist_cursor_blending(enabled, *, save=None):
    """Persist the standalone panel's cursor-blending choice; never raises.

    The standalone panel has no host controller, so the toolbar toggle must
    save itself. ``shortcuts.save_cursor_blending`` writes only that one key
    atomically under the shared config lock, preserving every other saved
    appearance value and config section. Returns ``(ok, message)`` so the
    caller can surface a failure through the panel status line instead of
    raising into GTK.
    """
    try:
        if save is None:
            from shortcuts import save_cursor_blending as save
        save(bool(enabled))
    except Exception as exc:  # noqa: BLE001 - a save failure must not crash the panel
        return False, f"Could not save cursor blending: {exc}"
    return True, ""


def default_cli_path() -> str:
    """Locate the Rust CLI the same way the GTK shell does."""
    override = os.environ.get("SOCKET_STREAM_CLI")
    if override:
        return override
    root = repo_root()
    for candidate in (root / "bin" / "socket_stream", root / "target" / "debug" / "socket_stream"):
        if candidate.is_file():
            return str(candidate)
    return str(root / "target" / "debug" / "socket_stream")


def observe_command(cli, provider, interval=4, allow_ocr=False, portal=False):
    """Build the ``observe-live`` command line consumed by the overlay."""
    command = [
        str(cli), "observe-live", "--authorized",
        "--interval", str(int(interval)), "--provider", str(provider),
    ]
    if allow_ocr:
        command.append("--allow-ocr")
    if portal:
        command.append("--portal")
    return command


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="floating_overlay.py",
        description=(
            "Floating SocketStream answer panel. Applies best-effort capture-exclusion "
            "hints and stays visible across focus changes and screen shares. Linux "
            "cannot guarantee exclusion from a full-screen capture."
        ),
    )
    parser.add_argument("--stdin", action="store_true",
                        help="read JSONL events (schema 1) from stdin")
    parser.add_argument("--provider", default=None,
                        help="provider for observe-live (default: ollama)")
    parser.add_argument("--cli", default=None, help="path to the socket_stream binary")
    parser.add_argument("--interval", type=int, default=4, help="observation interval seconds")
    parser.add_argument("--allow-ocr", action="store_true",
                        help="allow the local OCR fallback")
    parser.add_argument("--portal", action="store_true",
                        help="use the user-approved ScreenCast chooser")
    parser.add_argument("--stealth", dest="stealth", action="store_true", default=True,
                        help="apply best-effort capture-exclusion hints (default)")
    parser.add_argument("--no-stealth", dest="stealth", action="store_false",
                        help="disable best-effort capture-exclusion hints")
    parser.add_argument("--compact", action="store_true", help="start in the compact layout")
    parser.add_argument(
        "--opacity", type=parse_opacity, default=DEFAULT_PANEL_OPACITY,
        help="background opacity from 0.55 (transparent) to 1.0 (opaque; default: 0.90)",
    )
    return parser.parse_args(argv)


class OverlayModel:
    """Pure JSONL-event to view-state mapping. No GTK, fully testable."""

    def __init__(self, state=None):
        self.state = state if state is not None else LiveState()

    def feed(self, event) -> bool:
        return bool(self.state.apply(event))

    def snapshot(self) -> dict:
        return self.state.snapshot()

    def status_line(self, provider="") -> str:
        view = self.snapshot()
        if view["error"]:
            return f"Error: {view['error']}"
        parts = [view["status"].title(), view["source"], provider]
        return " · ".join(part for part in parts if part)


class FloatingOverlay:
    """A GTK3 answer panel that tries to stay out of screen captures."""

    def _create_window(self):
        """Create the panel window before it advertises the panel identity."""
        window = self._Gtk.Window(title=WINDOW_TITLE)
        try:
            window.set_wmclass(PANEL_WM_CLASS, PANEL_WM_CLASS)
        except Exception:  # noqa: BLE001 - X11 only; harmless on Wayland
            pass
        return window

    def _show_window(self):
        """Map the panel while it advertises its own compositor identity.

        GTK3 Wayland sends ``xdg_toplevel.set_app_id()`` from
        ``g_get_prgname()`` when the toplevel is first created. On GTK 3.24
        that happens at map time, not at realize time (verified on 3.24.52),
        so the identity has to be active around the first ``show_all()``.
        """
        try:
            self._with_panel_identity(self.window.show_all)
        except Exception:  # noqa: BLE001 - retry without the identity swap
            self.window.show_all()
        try:
            self._drag_debug(
                f"shown at position={self.window.get_position()} "
                f"size={self.window.get_size()}"
            )
        except Exception:  # noqa: BLE001 - diagnostics only
            pass

    def _with_panel_identity(self, action):
        """Run ``action`` while the process advertises the panel identity."""
        previous_name = previous_class = None
        try:
            previous_name = self._GLib.get_prgname()
        except Exception:  # noqa: BLE001
            pass
        try:
            previous_class = self._Gdk.get_program_class()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._GLib.set_prgname(PANEL_APP_ID)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._Gdk.set_program_class(PANEL_WM_CLASS)
        except Exception:  # noqa: BLE001
            pass
        try:
            return action()
        finally:
            if previous_name:
                try:
                    self._GLib.set_prgname(previous_name)
                except Exception:  # noqa: BLE001
                    pass
            if previous_class:
                try:
                    self._Gdk.set_program_class(previous_class)
                except Exception:  # noqa: BLE001
                    pass

    def _detect_input_shape_support(self):
        """True only where X11 input shapes can punch pass-through holes.

        X11 and XWayland expose ``input_shape_combine_region``; a native
        Wayland surface cannot, so cursor blending is disabled there and the
        whole panel accepts input instead of pretending to pass through.
        """
        try:
            from gi.repository import GdkX11
        except Exception:  # noqa: BLE001 - GDK built without the X11 backend
            return False
        try:
            display = self._Gdk.Display.get_default()
        except Exception:  # noqa: BLE001 - headless or shutdown races
            display = None
        if display is None:
            return display_is_x11(self.display_name)
        try:
            return isinstance(display, GdkX11.X11Display)
        except Exception:  # noqa: BLE001 - class missing on non-X11 builds
            return False

    def __init__(self, plan=None, session=None, *, stealth=True, compact=False,
                 opacity=DEFAULT_PANEL_OPACITY, on_stop=None, on_pause=None,
                 on_copy=None, on_minimize=None, on_settings=None, state=None,
                 on_selection_changed=None, font_size=16, reduced_motion=False,
                 on_ask=None, on_capture=None, cursor_blending=True,
                 on_cursor_blending=None, on_next_question=None, theme="light",
                 on_start=None, on_sources=None, on_profile=None, on_model=None,
                 on_providers=None, on_window=None, on_models=None, on_audio=None):
        import gi

        gi.require_version("Gdk", "3.0")
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, GLib, Gtk, Pango

        self._Gtk = Gtk
        self._Gdk = Gdk
        self._GLib = GLib
        self._Pango = Pango

        self.session = session if session is not None else detect_session()
        try:
            self.display_name = Gdk.Display.get_default().get_name() or ""
        except Exception:  # noqa: BLE001 - a headless test must not fail here
            self.display_name = ""
        self.xwayland_dock = False
        if plan is None:
            plan = build_plan(self.session)
        if (
            self.session.session_type == SESSION_WAYLAND
            and plan.strategy == "wayland-toplevel"
            and display_is_x11(self.display_name)
        ):
            # GNOME Wayland cannot keep a Wayland toplevel above a fullscreen
            # window. On XWayland the dock layer can, and mutter never focuses
            # a dock window.
            plan = build_plan(self.session, xwayland_dock=True)
            self.xwayland_dock = True
        self.plan = plan
        self.stealth = bool(stealth)
        self.compact = bool(compact)
        self.opacity = parse_opacity(opacity)
        self.font_size = max(13, min(22, int(font_size)))
        self.reduced_motion = bool(reduced_motion)
        self.theme = theme
        self._on_stop = on_stop
        self._on_pause = on_pause
        self._on_copy = on_copy
        self._on_minimize = on_minimize
        self._on_settings = on_settings
        self._on_selection_changed = on_selection_changed
        self._on_ask = on_ask
        self._on_capture = on_capture
        self._on_cursor_blending = on_cursor_blending
        self._on_next_question = on_next_question
        self._syncing_session = False
        self._frozen_display = None
        self._skip_request_id = ""
        # Cursor blending: on X11/XWayland the panel's background is removed
        # from the input shape so hover and clicks reach the site below while
        # the interactive controls stay usable. Off restores full input for
        # text selection and scrolling without hiding the panel or touching
        # capture/audio. Native Wayland cannot punch input holes, so the
        # control is disabled there and the whole panel accepts input.
        self.input_shape_supported = self._detect_input_shape_support()
        self.cursor_blending = bool(cursor_blending) and self.input_shape_supported
        self._input_locked = not self.cursor_blending
        self._syncing_blending = False
        self._shape_source = None
        self._model = OverlayModel(state)
        self._watcher = ScreenShareWatcher()
        self._share_active = False
        self._user_hidden = False
        self._ever_shown = False
        self._paused = False
        self._watch_timeout = None
        self._child = None
        self._applied = []
        self._drag_manual = False
        self._drag_origin = (0, 0)
        self._drag_grab = (0, 0)
        self._resizing = False
        self._render_timeout = None
        self._fade_tick = None
        self._raw_answer = ""
        self._rendered_runs = []
        self._display_request = ""
        self._conversation_cache = {}
        self._pin_buttons = {}
        self._pin_anchors = {}
        self._render_session = None
        self._scroll_to_request = None
        # Monotonic marker for reader-driven scrolling (shortcut or wheel). A
        # render flush captures it before scheduling its restore idle, so a
        # scroll that lands in between is never undone by stale geometry.
        self._scroll_epoch = 0
        self._new_turn = None
        self.pin_button = None
        self._syncing_pin = False
        self._provider = ""
        # Focus policy, deliberately separate from cursor blending: the panel
        # is a nonactivating on-top overlay, so keyboard focus is relaxed only
        # for an explicit interaction with the prompt entry and restored when
        # focus leaves the entry or the whole window.
        self._nonactivating = True
        self._entry_focused = False
        self._focus_restore_source = None

        self.window = self._with_panel_identity(self._create_window)
        self.window.set_default_size(*(COMPACT_PANEL_SIZE if self.compact else PANEL_SIZE))
        self.window.set_size_request(480, 340)
        self.window.set_name("socket-stream-answer-panel")
        style(self.window, "ss-overlay")
        install_theme(self.window.get_screen())
        self.window.set_decorated(False)
        # Nonactivating by default: focus_on_map stays off so a later map can
        # never steal focus, and accept_focus is relaxed only for an explicit
        # prompt interaction (see permit_prompt_focus).
        self.window.set_focus_on_map(False)
        self.window.set_accept_focus(False)
        visual = self.window.get_screen().get_rgba_visual()
        self._has_alpha = visual is not None and self.window.get_screen().is_composited()
        if visual is not None:
            self.window.set_visual(visual)
        self.window.set_app_paintable(True)
        self.window.connect("draw", self._clear_background)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.window.add(outer)
        command_row = Gtk.Box(spacing=8)
        command_row.set_halign(Gtk.Align.CENTER)
        outer.pack_start(command_row, False, False, 0)
        toolbar = style(Gtk.Box(spacing=6), "ss-command-bar")
        self.toolbar = toolbar
        command_row.pack_start(toolbar, False, False, 0)
        layout = style(Gtk.Box(orientation=Gtk.Orientation.VERTICAL), "ss-panel")
        outer.pack_start(layout, True, True, 0)
        self.drag_handle = Gtk.EventBox()
        self.drag_handle.set_visible_window(False)
        self.drag_handle.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON1_MOTION_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
        )
        drag_content = Gtk.Box(spacing=10)
        drag_content.pack_start(style(Gtk.Label(label="S"), "ss-brand"), False, False, 2)
        drag_content.pack_start(Gtk.Label(label="SocketStream"), False, False, 0)
        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        drag_content.pack_start(self.spinner, False, False, 0)
        self.status = style(Gtk.Label(label="Ready"), "ss-muted")
        self.status.set_xalign(0)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        self.status.set_max_width_chars(16)
        drag_content.pack_start(self.status, True, True, 0)
        self.drag_handle.add(drag_content)
        self.drag_handle.set_tooltip_text("Drag to move the answer panel")
        self.drag_handle.connect("button-press-event", self._on_drag_start)
        self.drag_handle.connect("motion-notify-event", self._on_drag_motion)
        self.drag_handle.connect("button-release-event", self._on_drag_release)
        toolbar.pack_start(self.drag_handle, True, True, 0)
        # Diagnostics: trace every press that reaches the panel at all, so a
        # silent no-drag (stacking, geometry, focus) is visible in the log.
        self.window.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.window.connect("button-press-event", self._on_any_press)

        self.pause_button = Gtk.Button(label="Pause")
        self.pause_button.set_sensitive(False)
        self.pause_button.connect("clicked", lambda *_: self._pause())
        toolbar.pack_start(self.pause_button, False, False, 0)
        self.stop_button = style(Gtk.Button(label="Stop"), "ss-quiet", "ss-danger")
        self.stop_button.connect("clicked", lambda *_: self._stop())
        toolbar.pack_start(self.stop_button, False, False, 0)
        if on_settings is not None:
            self.settings_button = self._icon_button(
                "preferences-system-symbolic", "Panel settings", lambda *_: on_settings())
            toolbar.pack_start(self.settings_button, False, False, 0)
        else:
            self.settings_button = None
        # Cursor blending toggle: on means the panel background passes hover
        # and clicks through to the window below (X11 input shape); off means
        # the whole panel accepts input for selection and scrolling. The
        # label and icon state are kept in sync by _sync_passthrough_button.
        self.passthrough_button = style(Gtk.ToggleButton(), "ss-quiet")
        self.passthrough_button.set_always_show_image(True)
        self.passthrough_button.get_accessible().set_name("Cursor blending")
        self.passthrough_button.connect("toggled", self._on_passthrough_toggled)
        toolbar.pack_start(self.passthrough_button, False, False, 0)
        if not self.input_shape_supported:
            self.passthrough_button.set_sensitive(False)
        self._sync_passthrough_button()
        self.minimize_button = None
        if on_minimize is not None:
            self.minimize_button = self._icon_button("window-minimize-symbolic", "Minimize app",
                                                     lambda *_: on_minimize())
            toolbar.pack_start(self.minimize_button, False, False, 0)
        self.hide_button = self._icon_button("window-close-symbolic", "Close panel", lambda *_: self.hide())
        style(self.hide_button, "ss-close")
        self.hide_button.set_valign(Gtk.Align.CENTER)
        command_row.pack_start(self.hide_button, False, False, 0)

        self.session_controls = style(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6), "ss-footer")
        self.session_controls.set_no_show_all(on_start is None)
        self.session_expander = Gtk.Expander(label="Session & provider")
        self.session_expander.set_expanded(not self.compact)
        self.session_expander.add(self.session_controls)
        if on_start is not None:
            layout.pack_start(self.session_expander, False, False, 0)
        session_row = Gtk.Box(spacing=6)
        self.session_controls.pack_start(session_row, False, False, 0)
        self.start_button = style(Gtk.Button(label="Start fresh"), "ss-primary")
        self.start_button.set_tooltip_text("Start a new session after confirmation. Previous session answers are cleared only when the new session starts.")
        self.start_button.connect("clicked", lambda *_: on_start() if on_start else None)
        session_row.pack_start(self.start_button, False, False, 0)
        self.audio_toggle = Gtk.CheckButton(label="Playback")
        self.screen_toggle = Gtk.CheckButton(label="Screen")
        for widget in (self.audio_toggle, self.screen_toggle):
            widget.connect("toggled", lambda *_: on_sources(self.audio_toggle.get_active(), self.screen_toggle.get_active())
                           if on_sources and not self._syncing_session else None)
            session_row.pack_start(widget, False, False, 0)
        self.window_button = Gtk.Button(label="Window…")
        self.window_button.connect("clicked", lambda *_: on_window() if on_window else None)
        session_row.pack_end(self.window_button, False, False, 0)
        self.audio_options_button = Gtk.Button(label="Audio…")
        self.audio_options_button.connect("clicked", lambda *_: on_audio() if on_audio else None)
        session_row.pack_end(self.audio_options_button, False, False, 0)
        provider_row = Gtk.Box(spacing=6)
        self.session_controls.pack_start(provider_row, False, False, 0)
        self.profile_select = Gtk.ComboBoxText()
        self.profile_select.get_accessible().set_name("Answer panel saved provider")
        self.profile_select.set_tooltip_text("Choose a saved provider profile. Stop the current operation before changing providers or models.")
        self.profile_select.set_hexpand(True)
        for renderer in self.profile_select.get_cells():
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            renderer.set_property("max-width-chars", 22)
        self.profile_select.connect("changed", lambda combo: on_profile(combo)
                                    if on_profile and not self._syncing_session else None)
        provider_row.pack_start(self.profile_select, True, True, 0)
        self.model_combo = Gtk.ComboBoxText.new_with_entry()
        self.model_entry = self.model_combo.get_child()
        for renderer in self.model_combo.get_cells():
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            renderer.set_property("max-width-chars", 20)
        self.model_entry.set_width_chars(12)
        self.model_entry.set_placeholder_text("Model ID / default")
        self.model_entry.get_accessible().set_name("Answer panel model")
        self.model_combo.set_tooltip_text("Fetch models or enter an ID, then Use model to save it to this profile. Stop before changing models.")
        self.model_entry.connect("button-press-event", lambda widget, event: self.permit_focus(event, widget))
        self.model_entry.connect("activate", lambda entry: on_model(entry.get_text()) if on_model else None)
        provider_row.pack_start(self.model_combo, True, True, 0)
        self.models_button = self._icon_button("view-refresh-symbolic", "Fetch provider models", lambda *_: on_models() if on_models else None)
        provider_row.pack_start(self.models_button, False, False, 0)
        self.model_save_button = Gtk.Button(label="Use model")
        self.model_save_button.connect("clicked", lambda *_: on_model(self.model_entry.get_text()) if on_model else None)
        provider_row.pack_start(self.model_save_button, False, False, 0)
        self.providers_button = Gtk.Button(label="Providers…")
        self.providers_button.connect("clicked", lambda *_: on_providers() if on_providers else None)
        provider_row.pack_end(self.providers_button, False, False, 0)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4 if self.compact else 10)
        body.set_border_width(12 if self.compact else 18)
        self.body = body
        layout.pack_start(body, True, True, 0)
        meta = Gtk.Box(spacing=8)
        self.source_label = style(Gtk.Label(label="Ready"), "ss-chip")
        meta.pack_start(self.source_label, False, False, 0)
        body.pack_start(meta, False, False, 0)

        answer_meta = Gtk.Box(spacing=8)
        self.answer_label = style(Gtk.Label(label="CONVERSATION"), "ss-eyebrow")
        self.answer_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.answer_label.set_max_width_chars(28)
        answer_meta.pack_start(self.answer_label, False, False, 0)
        self.provider_label = style(Gtk.Label(), "ss-muted")
        self.provider_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.provider_label.set_max_width_chars(32)
        answer_meta.pack_end(self.provider_label, False, False, 0)
        body.pack_start(answer_meta, False, False, 0)
        self.token_usage_label = style(Gtk.Label(label="Cache usage not reported"), "ss-muted")
        self.token_usage_label.set_xalign(0)
        self.token_usage_label.set_ellipsize(Pango.EllipsizeMode.END)
        # Share the metadata row rather than stealing vertical reading space in
        # compact mode. The tooltip retains the full counts when ellipsized.
        answer_meta.pack_start(self.token_usage_label, True, True, 0)
        self.activity_button = style(Gtk.Button(label="Details"), "ss-quiet")
        self.activity_button.set_tooltip_text("Capture and AI request status (no prompt or credentials)")
        self.activity_button.connect("clicked", self._show_activity)
        answer_meta.pack_end(self.activity_button, False, False, 0)
        self.flow_label = style(Gtk.Label(), "ss-muted")
        self.flow_label.set_xalign(0)
        self.flow_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.flow_label.set_hexpand(True)
        self.flow_label.set_max_width_chars(1)
        self.flow_label.get_accessible().set_name("Live audio to AI flow")
        body.pack_start(self.flow_label, False, False, 0)
        self.answer_stack = Gtk.Stack()
        self.answer_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.answer_stack.set_vexpand(True)
        self.answer_stack.set_hhomogeneous(False)
        self.answer_stack.set_vhomogeneous(False)
        self.answer_scroll = Gtk.ScrolledWindow()
        self.answer_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.answer_scroll.set_hexpand(True)
        self.answer_scroll.set_vexpand(True)
        self.answer = style(Gtk.TextView(), "ss-answer")
        self.answer.set_editable(False)
        self.answer.get_accessible().set_name("Question and answer conversation")
        self.answer.set_cursor_visible(False)
        self.answer.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.answer.set_pixels_below_lines(5)
        self.answer.set_left_margin(2)
        self.answer.set_right_margin(8)
        self.answer.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.answer.connect("button-press-event", self._on_selectable_press)
        self.answer_scroll.add(self.answer)
        # Wheel/trackpad scrolling must outrank a render's pending restore.
        self.answer_scroll.connect("scroll-event", self._on_answer_scroll)
        self.answer_stack.add_named(self.answer_scroll, "answer")
        self.answer_scroll.set_no_show_all(True)
        # The production reader preserves each question/answer pair in a scrollable feed.
        self.chat_scroll = Gtk.ScrolledWindow()
        self.chat_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.answer_stack.add_named(self.chat_scroll, "conversation")
        self.conversation = ConversationReader(
            self.chat_scroll, self.pin_question, self.follow_latest,
            lambda: self._motion_enabled, on_press=self._on_selectable_press)
        empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        empty.set_valign(Gtk.Align.CENTER)
        self.empty_title = Gtk.Label(label="A little space to think.")
        self.empty_detail = style(Gtk.Label(label="Ask a practice question.\nYour conversation will appear here."), "ss-muted")
        self.empty_detail.set_line_wrap(True)
        self.empty_detail.set_max_width_chars(50)
        self.empty_detail.set_justify(Gtk.Justification.CENTER)
        empty.pack_start(self.empty_title, False, False, 0)
        empty.pack_start(self.empty_detail, False, False, 0)
        self.answer_stack.add_named(empty, "empty")
        self.answer_stack.set_visible_child_name("empty")
        body.pack_start(self.answer_stack, True, True, 0)
        self.notice = style(Gtk.Label(), "ss-muted")
        self.notice.set_xalign(0)
        self.notice.set_line_wrap(True)
        self.notice.set_max_width_chars(65)
        self.notice.set_no_show_all(True)
        body.pack_start(self.notice, False, False, 0)
        self._create_answer_tags()

        self.history_revealer = Gtk.Revealer()
        self.history_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        history_body = style(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8), "ss-history")
        history_body.set_border_width(12)
        self.history_stack = Gtk.Stack()
        self.history_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.history_stack.set_vhomogeneous(True)
        history_switcher = Gtk.StackSwitcher(stack=self.history_stack)
        history_body.pack_start(history_switcher, False, False, 0)
        transcript_scroll = Gtk.ScrolledWindow()
        transcript_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        transcript_scroll.set_min_content_height(130)
        self.transcript = style(Gtk.TextView(), "ss-transcript")
        self.transcript.set_editable(False)
        self.transcript.set_cursor_visible(False)
        self.transcript.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        transcript_scroll.add(self.transcript)
        self.history_stack.add_titled(transcript_scroll, "transcript", "Heard transcript")
        screen_scroll = Gtk.ScrolledWindow()
        screen_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        screen_scroll.set_min_content_height(130)
        self.screen_view = style(Gtk.TextView(), "ss-transcript")
        self.screen_view.set_editable(False)
        self.screen_view.set_cursor_visible(False)
        self.screen_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.screen_view.get_buffer().set_text("What the app reads from your screen appears here.")
        screen_scroll.add(self.screen_view)
        self.history_stack.add_titled(screen_scroll, "screen", "Screen")
        history_body.pack_start(self.history_stack, True, True, 0)
        history_hint = style(Gtk.Label(label="Source previews · This session only"), "ss-muted")
        history_hint.set_ellipsize(Pango.EllipsizeMode.END)
        history_body.pack_start(history_hint, False, False, 0)
        self.history_revealer.add(history_body)
        layout.pack_start(self.history_revealer, False, False, 0)

        # Manual prompt row: type a question for the model, or capture the
        # screen now (accessibility first, screenshot fallback) and answer
        # what is on it. Both work during a live session and standalone.
        self.prompt_row = style(Gtk.Box(spacing=6), "ss-footer")
        layout.pack_start(self.prompt_row, False, False, 0)
        self.prompt_entry = style(Gtk.Entry(), "ss-prompt")
        self.prompt_entry.set_placeholder_text("Ask about this screen…")
        self.prompt_entry.set_max_length(2000)
        self.prompt_entry.set_hexpand(True)
        self.prompt_entry.get_accessible().set_name("Manual question")
        self.prompt_entry.connect("activate", self._on_prompt_activate)
        # A deliberate click permits typing; leaving the panel restores its
        # nonactivating behavior. Selectable answer text has the same policy.
        self.prompt_entry.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.FOCUS_CHANGE_MASK)
        self.prompt_entry.connect("button-press-event", self._on_prompt_press)
        self.prompt_entry.connect("focus-in-event", self._on_prompt_focus_in)
        self.prompt_entry.connect("focus-out-event", self._on_prompt_focus_out)
        self.prompt_row.pack_start(self.prompt_entry, True, True, 0)
        self.ask_button = style(Gtk.Button(label="Send"), "ss-quiet")
        self.ask_button.set_tooltip_text("Send the typed question to the model")
        self.ask_button.get_accessible().set_name("Send")
        self.ask_button.connect("clicked", self._on_prompt_activate)
        self.prompt_row.pack_start(self.ask_button, False, False, 0)
        self.capture_button = style(Gtk.Button(label="Capture"), "ss-quiet")
        self.capture_button.set_tooltip_text(
            "Read the screen now and answer what is on it (accessibility first, screenshot fallback)")
        self.capture_button.get_accessible().set_name("Capture screen")
        self.capture_button.connect("clicked", lambda *_: self._on_capture_clicked())
        self.prompt_row.pack_start(self.capture_button, False, False, 0)

        self.controls = style(Gtk.Box(spacing=6), "ss-footer")
        layout.pack_start(self.controls, False, False, 0)
        self.history_button = style(Gtk.ToggleButton(label="Sources"), "ss-quiet")
        self.history_button.connect("toggled", lambda button: self.history_revealer.set_reveal_child(button.get_active()))
        self.controls.pack_start(self.history_button, False, False, 0)
        self.latest_button = style(Gtk.Button(label="Follow latest"), "ss-quiet")
        self.latest_button.set_no_show_all(True)
        self.latest_button.connect("clicked", lambda *_: self.follow_latest())
        self.controls.pack_start(self.latest_button, False, False, 0)
        self.answer_pause_button = style(Gtk.Button(label="Pause answer"), "ss-quiet")
        self.answer_pause_button.set_tooltip_text("Freeze the displayed answer. Capture and provider generation may continue; Continue catches up.")
        self.answer_pause_button.connect("clicked", self._toggle_answer_pause)
        self.controls.pack_start(self.answer_pause_button, False, False, 0)
        self.next_question_button = style(Gtk.Button(label="Next question"), "ss-quiet")
        self.next_question_button.set_tooltip_text("Cancel the current live answer and move on. When viewing an older answer, show the latest instead. Capture stays on; remote billing may continue.")
        self.next_question_button.connect("clicked", self._next_question_clicked)
        self.controls.pack_start(self.next_question_button, False, False, 0)
        spacer = Gtk.Box()
        self.controls.pack_start(spacer, True, True, 0)
        self.copy_button = self._icon_button("edit-copy-symbolic", "Copy answer", lambda *_: self.copy_answer())
        self.controls.pack_start(self.copy_button, False, False, 0)
        self.compact_button = style(Gtk.ToggleButton(), "ss-quiet", "ss-icon")
        self.compact_button.add(Gtk.Image.new_from_icon_name("view-restore-symbolic", Gtk.IconSize.MENU))
        self.compact_button.set_tooltip_text("Toggle compact layout")
        self.compact_button.get_accessible().set_name("Compact layout")
        self.compact_button.set_active(self.compact)
        self.compact_button.connect("toggled", self._on_compact)
        self.controls.pack_start(self.compact_button, False, False, 0)
        self.resize_handle = Gtk.EventBox()
        self.resize_handle.set_visible_window(False)
        self.resize_handle.add(style(Gtk.Label(label="◢"), "ss-muted"))
        self.resize_handle.set_tooltip_text("Drag to resize")
        self.resize_handle.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON1_MOTION_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.resize_handle.connect("button-press-event", self._on_resize_start)
        self.resize_handle.connect("motion-notify-event", self._on_resize_motion)
        self.resize_handle.connect("button-release-event", self._on_resize_release)
        self.controls.pack_end(self.resize_handle, False, False, 0)

        self._surface_css = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(self.window.get_screen(), self._surface_css,
                                                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.set_appearance(self.opacity, self.font_size, self.reduced_motion, theme=self.theme)
        self.render_state()

        self.window.connect("delete-event", self._on_delete)
        # The whole toplevel losing focus (user switched apps) restores the
        # nonactivating overlay; focus moving between panel widgets does not.
        self.window.connect("notify::is-active", self._on_window_active_changed)

        # Hover pass-through (X11 input shape): keep the interactive strips
        # input-active and let the background pass events through. Reapplied
        # whenever geometry or reveal state changes.
        self.window.connect("map", lambda *_: self._schedule_input_shape())
        self.window.connect("size-allocate", lambda *_: self._schedule_input_shape())
        self.history_revealer.connect("notify::reveal-child", lambda *_: self._schedule_input_shape())

        # GTK3 on Wayland derives ``xdg_toplevel.app_id`` from
        # ``g_get_prgname()``. Keep the panel identity active for realize and
        # for the first map (``_show_window``); the main window keeps its own.
        try:
            self._with_panel_identity(self.window.realize)
        except Exception:  # noqa: BLE001 - show_all() will realize it later
            pass

        if self.stealth:
            self._apply_plan()

        self._activity_timer = self._GLib.timeout_add_seconds(1, self._activity_tick)

    def _activity_tick(self):
        if getattr(self, "_destroyed", False):
            return False
        self._model.state.tick(time.monotonic())
        self._show_progress()
        return True

    def _show_progress(self):
        paused = self._frozen_display is not None
        self.answer_label.set_text("Conversation")
        self.answer_label.set_tooltip_text(self._model.state.diagnostic_text())
        flow = self._model.state.flow_text()
        self.flow_label.set_text(("Display paused · provider may continue · " if paused else "")
                                 + self._model.state.flow_text(include_content=False))
        self.flow_label.set_tooltip_text(flow)

    def _show_activity(self, *_args):
        dialog = self._Gtk.MessageDialog(
            transient_for=self.window, modal=True,
            message_type=self._Gtk.MessageType.INFO,
            buttons=self._Gtk.ButtonsType.CLOSE, text="Session activity")
        dialog.format_secondary_text(self._model.state.diagnostic_text())
        dialog.run()
        dialog.destroy()

    def _icon_button(self, icon, title, callback):
        button = style(self._Gtk.Button(), "ss-quiet", "ss-icon")
        button.add(self._Gtk.Image.new_from_icon_name(icon, self._Gtk.IconSize.MENU))
        button.set_tooltip_text(title)
        button.get_accessible().set_name(title)
        button.connect("clicked", callback)
        return button

    def _on_prompt_activate(self, *_args):
        """Send the typed question through the host callback; empty stays local.

        The entry is cleared before the callback runs, so a single Enter or
        Send gesture can never dispatch the same question twice.
        """
        text = self.prompt_entry.get_text().strip()
        if not text or self._on_ask is None:
            return
        self.prompt_entry.set_text("")
        self._on_ask(text)

    # ---- prompt focus policy -------------------------------------------

    def _set_nonactivating(self, nonactivating):
        """Toggle the WM input hint that keeps the panel nonactivating.

        The overlay is nonactivating by default so it never steals focus from
        the practice window. Keyboard focus is relaxed only while the user is
        explicitly typing or selecting text. ``focus_on_map`` is pinned off so a
        later map can never auto-focus the panel.
        """
        self._nonactivating = bool(nonactivating)
        try:
            self.window.set_accept_focus(not self._nonactivating)
        except Exception:  # noqa: BLE001 - headless/test stubs
            pass
        try:
            self.window.set_focus_on_map(False)
        except Exception:  # noqa: BLE001
            pass
        return self._nonactivating

    def permit_focus(self, event=None, widget=None):
        """Explicitly allow keyboard focus for a purposeful user interaction.

        Called from a real pointer event. The panel is nonactivating by
        default, so the WM input hint is relaxed before the compositor will
        deliver key events. ``present_with_time`` uses the event's real server
        timestamp when available. When ``widget`` is given it is focused explicitly (the
        prompt entry); otherwise GTK's own click handler focuses the clicked
        selectable widget. Returns False so GTK's default handler still runs.
        """
        self._set_nonactivating(False)
        timestamp = 0
        if event is not None:
            try:
                timestamp = int(getattr(event, "time", 0) or 0)
            except (TypeError, ValueError):
                timestamp = 0
        try:
            if timestamp:
                self.window.present_with_time(timestamp)
            else:
                self.window.present()
        except Exception:  # noqa: BLE001 - a focus request is best effort
            pass
        if widget is not None:
            try:
                widget.grab_focus()
            except Exception:  # noqa: BLE001
                pass
        return False

    def permit_prompt_focus(self, event=None):
        """Explicitly allow keyboard focus so the user can type a question."""
        return self.permit_focus(event, widget=self.prompt_entry)

    def restore_nonactivating(self):
        """Return the panel to its nonactivating overlay behaviour."""
        self._cancel_focus_restore()
        self._entry_focused = False
        return self._set_nonactivating(True)

    def _cancel_focus_restore(self):
        source = getattr(self, "_focus_restore_source", None)
        self._focus_restore_source = None
        if source is not None:
            try:
                self._GLib.source_remove(source)
            except Exception:  # noqa: BLE001 - already fired or shutting down
                pass

    def _schedule_focus_restore(self):
        """Restore nonactivating once focus has left the panel entirely.

        Focus moving between widgets inside the panel (for example from the
        prompt to a selectable answer) keeps keyboard focus so selection
        works; the idle check lets GTK settle the new focus widget first.
        """
        self._cancel_focus_restore()
        try:
            self._focus_restore_source = self._GLib.idle_add(self._focus_restore_if_left)
        except Exception:  # noqa: BLE001 - headless/test stubs
            self._focus_restore_source = None

    def _focus_restore_if_left(self):
        self._focus_restore_source = None
        try:
            active = bool(self.window.is_active())
        except Exception:  # noqa: BLE001
            active = False
        if not active:
            self.restore_nonactivating()
        return False

    def _on_prompt_press(self, _widget, event):
        """A click on the prompt is an explicit request to type."""
        self.permit_prompt_focus(event)
        return False

    def _on_selectable_press(self, _widget, event):
        """Clicking selectable text is a purposeful request for focus.

        With cursor blending off the whole panel accepts input, so selecting
        or copying the answer needs keyboard focus; GTK's own click handler
        then focuses the clicked widget.
        """
        self.permit_focus(event)
        return False

    def _on_prompt_focus_in(self, *_args):
        self._cancel_focus_restore()
        self._entry_focused = True
        return False

    def _on_prompt_focus_out(self, *_args):
        self._entry_focused = False
        self._schedule_focus_restore()
        return False

    def _on_window_active_changed(self, window, _param):
        """The whole toplevel lost focus: stop accepting keyboard focus."""
        try:
            active = bool(window.get_property("is-active"))
        except Exception:  # noqa: BLE001
            try:
                active = bool(window.is_active())
            except Exception:  # noqa: BLE001
                active = False
        if not active:
            self._entry_focused = False
            self.restore_nonactivating()
        return False

    def _on_capture_clicked(self):
        if self._on_capture is not None:
            self._on_capture()

    def _passthrough_tooltip(self):
        if not self.input_shape_supported:
            return ("Cursor blending needs X11 or XWayland. This session is native "
                    "Wayland, so the whole panel accepts input.")
        if self.cursor_blending:
            return ("Cursor blending on: the panel background passes hover and clicks "
                    "through to the window below (X11/XWayland). Turn off to select "
                    "and scroll the whole panel.")
        return ("Cursor blending off: the whole panel accepts clicks, selection and "
                "scrolling. Turn on to let the background pass through.")

    def _sync_passthrough_button(self):
        """Keep the panel toggle's label, icon and state in sync."""
        button = getattr(self, "passthrough_button", None)
        if button is None:
            return
        self._syncing_blending = True
        try:
            button.set_active(self.cursor_blending)
        finally:
            self._syncing_blending = False
        button.set_label("Cursor blending: On" if self.cursor_blending
                         else "Cursor blending: Off")
        button.set_image(self._Gtk.Image.new_from_icon_name(
            "changes-allow-symbolic" if self.cursor_blending else "changes-prevent-symbolic",
            self._Gtk.IconSize.MENU))
        button.set_tooltip_text(self._passthrough_tooltip())

    def _on_passthrough_toggled(self, button):
        if getattr(self, "_syncing_blending", False):
            return
        self.set_cursor_blending(button.get_active())

    def set_cursor_blending(self, enabled, notify=True):
        """Set cursor blending, apply the input shape and mirror the toggle.

        ``notify`` asks the host (when one is attached) to persist the new
        choice; the Appearance checkbox uses ``notify=False`` because it owns
        the save flow itself. Unsupported native Wayland clamps to off.
        """
        enabled = bool(enabled) and self.input_shape_supported
        changed = enabled != self.cursor_blending
        self.cursor_blending = enabled
        self._input_locked = not enabled
        self._sync_passthrough_button()
        self._cancel_input_shape()
        self._apply_input_shape()
        if notify and changed and self._on_cursor_blending is not None:
            try:
                self._on_cursor_blending(enabled)
            except Exception:  # noqa: BLE001 - a host callback must not crash the panel
                pass
        return self.cursor_blending

    def _toggle_input_lock(self, *_args):
        """Legacy lock toggle; flips cursor blending and notifies the host."""
        return self.set_cursor_blending(not self.cursor_blending)

    def _cancel_input_shape(self):
        source = getattr(self, "_shape_source", None)
        self._shape_source = None
        if source is not None:
            try:
                self._GLib.source_remove(source)
            except Exception:  # noqa: BLE001 - already fired or shutting down
                pass

    def _schedule_input_shape(self):
        """Coalesce repeated shape requests into one idle callback."""
        if getattr(self, "_shape_source", None) is not None:
            return
        try:
            self._shape_source = self._GLib.idle_add(self._apply_input_shape)
        except Exception:  # noqa: BLE001 - headless or shutdown races
            self._shape_source = None

    def _input_widget_list(self):
        """Widgets that must keep accepting input during pass-through.

        The existing reading surface includes every conversation pin. Close and
        the resize grip retain their own controls. The revealed source panel
        is included as a whole.
        """
        widgets = [
            getattr(self, "toolbar", None),
            getattr(self, "prompt_row", None),
            getattr(self, "controls", None),
            getattr(self, "hide_button", None),
            getattr(self, "resize_handle", None),
            getattr(self, "activity_button", None),
            # The answer is a reading surface, never a pass-through background.
            getattr(self, "answer_stack", None),
            getattr(self, "flow_label", None),
            getattr(self, "session_expander", None),
        ]
        revealer = getattr(self, "history_revealer", None)
        if revealer is not None and revealer.get_reveal_child():
            widgets.append(revealer)
        return [widget for widget in widgets if widget is not None]

    def _collect_input_rects(self):
        """Allocations of the input-active widgets in window coordinates."""
        rects = []
        for widget in self._input_widget_list():
            try:
                if not widget.get_visible() or not widget.get_mapped():
                    continue
                translated = widget.translate_coordinates(self.window, 0, 0)
                if translated is None:
                    continue
                alloc = widget.get_allocation()
                rects.append((translated[0], translated[1], alloc.width, alloc.height))
            except Exception:  # noqa: BLE001 - widget may be unrealized mid-teardown
                continue
        return rects

    def _apply_input_shape(self, *_args):
        """Apply the X11 input shape; non-interactive areas pass input through.

        Wayland windows cannot punch input holes, so this is skipped off X11
        (the panel runs under Xwayland in the supported GNOME setup). With
        cursor blending off the whole window is one input region, which
        restores text selection and scrolling.
        """
        self._shape_source = None
        window = self.window
        gdk_window = window.get_window()
        if gdk_window is None:
            return False
        try:
            from gi.repository import GdkX11  # noqa: F401 - display type check
            display = gdk_window.get_display()
            if not isinstance(display, GdkX11.X11Display):
                return False
        except Exception:  # noqa: BLE001 - GdkX11 unavailable outside X11 builds
            return False
        try:
            import cairo

            rects = self._collect_input_rects()
            if not self._input_locked and not rects:
                # Nothing has been allocated yet; keep the panel usable rather
                # than making the whole window click-through.
                return False
            size = (window.get_allocated_width(), window.get_allocated_height())
            region = cairo.Region()
            for x, y, w, h in input_region_rects(rects, size, self._input_locked):
                region.union(cairo.RectangleInt(x, y, w, h))
            # Keep the application region in GTK's widget state. Writing only
            # to Gdk.Window is overwritten by GTK's later CSD/layout updates.
            window.input_shape_combine_region(region)
        except Exception as exc:  # noqa: BLE001 - shape is best-effort, never fatal
            self._drag_debug(f"input shape update failed: {exc}")
            return False
        return False

    def _clear_background(self, _window, cr):
        import cairo

        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.restore()
        return False

    def set_appearance(self, opacity, font_size=16, reduced_motion=False, cursor_blending=None, theme=None):
        if theme is not None:
            self.theme = theme
        self.opacity = parse_opacity(opacity)
        self.font_size = max(13, min(22, int(font_size)))
        self.reduced_motion = bool(reduced_motion)
        if cursor_blending is not None and bool(cursor_blending) != self.cursor_blending:
            self.set_cursor_blending(cursor_blending, notify=False)
        alpha = self.opacity if self._has_alpha else 1.0
        from ui_theme import resolved_theme
        light = resolved_theme(self.theme) == "light"
        self.conversation.apply_theme(light)
        background = "248,250,253" if light else "23,23,28"
        foreground = "#202735" if light else "#edf0f4"
        muted = "#53647a" if light else "#abb9c9"
        panel_background = (
            f"background-color: rgba({background},{alpha}); "
            if light else
            f"background-color: rgba({background},{alpha}); "
            f"background-image: linear-gradient(145deg, rgba(45,50,87,{alpha}), rgba(25,28,49,{alpha})); "
        )
        self._surface_css.load_from_data((
            f"#socket-stream-answer-panel .ss-panel, #socket-stream-answer-panel .ss-command-bar {{ {panel_background}}}\n"
            f"#socket-stream-answer-panel .ss-answer {{ font-size: {self.font_size}px; }}\n"
            f"#socket-stream-answer-panel label, #socket-stream-answer-panel .ss-answer, #socket-stream-answer-panel .ss-answer text {{ color: {foreground}; }}\n"
            f"#socket-stream-answer-panel .ss-muted, #socket-stream-answer-panel .ss-transcript text {{ color: {muted}; }}\n"
            f"#socket-stream-answer-panel entry, #socket-stream-answer-panel combobox button {{ background: {'#ffffff' if light else '#202631'}; color: {foreground}; border: 1px solid {'#b7c3d3' if light else '#465164'}; }}\n"
            + ("#socket-stream-answer-panel button { background: #e6edf7; color: #202735; border-color: #b7c3d3; }\n"
               "#socket-stream-answer-panel button label { color: #202735; }\n"
               "#socket-stream-answer-panel button.ss-question-bubble { background: #e2ecfc; }\n"
               "#socket-stream-answer-panel button.ss-pin:checked { background: #d2e3fc; border-color: #376fc1; }\n"
               "#socket-stream-answer-panel button.ss-primary { background: #376fc1; }\n"
               "#socket-stream-answer-panel button.ss-primary label { color: #ffffff; }\n" if light else "")
            + f"#socket-stream-answer-panel button:disabled, #socket-stream-answer-panel button.ss-primary:disabled {{ background-image: none; background-color: {'#eef1f6' if light else '#20252c'}; border-color: {'#d5deea' if light else '#303740'}; }}\n"
            + f"#socket-stream-answer-panel button:disabled label {{ color: {'#9aa6b8' if light else '#74808e'}; }}\n"
        ).encode())
        tags = self.answer.get_buffer().get_tag_table()
        for name, color in {"strong": foreground, "heading": "#245da4" if light else "#cbe3ff",
                            "code": "#214e86" if light else "#d0e6ff",
                            "code_block": "#20344e" if light else "#dbe8fa",
                            "code_language": muted, "muted": muted,
                            "table_header": foreground, "table_row": foreground}.items():
            tag = tags.lookup(name)
            if tag:
                tag.set_property("foreground", color)
        for name in ("code_block", "code_language", "table_header", "table_row"):
            tag = tags.lookup(name)
            if tag:
                tag.set_property("paragraph-background", "#e5ecf5" if light else "#171d25")
        tags.lookup("code").set_property("background", "#e0eafa" if light else "#263348")
        settings = self._Gtk.Settings.get_default()
        animations = settings is None or settings.get_property("gtk-enable-animations")
        duration = 160 if animations and not self.reduced_motion else 0
        context = self.window.get_style_context()
        if duration:
            context.remove_class("ss-reduced-motion")
        else:
            context.add_class("ss-reduced-motion")
            self._cancel_fade()
            self.spinner.stop()
        for widget in (self.history_revealer, self.answer_stack, self.history_stack):
            widget.set_transition_duration(duration)
        self._motion_enabled = duration > 0
        self.conversation.set_motion_duration(duration)
        self._update_code_size()

    def _create_answer_tags(self):
        buffer = self.answer.get_buffer()
        buffer.create_tag("body")
        buffer.create_tag("turn_question", weight=self._Pango.Weight.BOLD, scale=1.04,
                          pixels_above_lines=7, pixels_below_lines=9)
        buffer.create_tag("strong", weight=self._Pango.Weight.BOLD, foreground="#f5f7fa")
        buffer.create_tag("emphasis", style=self._Pango.Style.ITALIC)
        buffer.create_tag("heading", weight=self._Pango.Weight.BOLD, scale=1.08,
                          pixels_above_lines=10, pixels_below_lines=7, foreground="#cbe3ff")
        buffer.create_tag("code", family="monospace", foreground="#d0e6ff", background="#263348")
        buffer.create_tag("code_block", family="monospace", foreground="#dbe8fa",
                          paragraph_background="#171d25", left_margin=12, right_margin=12,
                          pixels_below_lines=1, wrap_mode=self._Gtk.WrapMode.NONE)
        buffer.create_tag("code_language", family="monospace", foreground="#95adbe",
                          paragraph_background="#171d25", left_margin=12, pixels_above_lines=8,
                          pixels_below_lines=8)
        buffer.create_tag("muted", foreground="#788798")
        for name, weight in (("table_header", self._Pango.Weight.BOLD),
                             ("table_row", self._Pango.Weight.NORMAL)):
            buffer.create_tag(name, family="monospace", weight=weight,
                              foreground="#dbe8fa", wrap_mode=self._Gtk.WrapMode.NONE,
                              pixels_below_lines=0)

    def _update_code_size(self):
        table = self.answer.get_buffer().get_tag_table()
        for name in ("code", "code_block", "code_language", "table_header", "table_row"):
            table.lookup(name).set_property("scale", (self.font_size - 1) / self.font_size)

    def _on_resize_start(self, _widget, event):
        if getattr(event, "button", None) != 1:
            return False
        if display_is_x11(self.display_name):
            self._resizing = True
            self._resize_size = tuple(self.window.get_size())
            self._resize_pointer = (event.x_root, event.y_root)
            self.resize_handle.grab_add()
        else:
            self.window.begin_resize_drag(self._Gdk.WindowEdge.SOUTH_EAST, 1,
                                          int(event.x_root), int(event.y_root), event.time)
        return True

    def _on_resize_motion(self, _widget, event):
        if not self._resizing:
            return False
        width = max(480, int(self._resize_size[0] + event.x_root - self._resize_pointer[0]))
        height = max(340, int(self._resize_size[1] + event.y_root - self._resize_pointer[1]))
        self.window.resize(width, height)
        return True

    def _on_resize_release(self, _widget, _event):
        if not getattr(self, "_resizing", False):
            return False
        self._resizing = False
        self.resize_handle.grab_remove()
        return True

    def _window_is_unmanaged(self):
        """True when the window manager will not move this window for us.

        Override-redirect windows are unmanaged by definition, and the dock
        (plus popup-menu) type hints ask the WM to treat the window as a
        panel — mutter refuses ``begin_move_drag`` for both.
        """
        is_override = False
        try:
            gdk_window = self._gdk_window()
            if gdk_window is not None:
                is_override = bool(gdk_window.get_override_redirect())
        except Exception:  # noqa: BLE001 - backend without the attribute
            is_override = False
        hint_is_dock = False
        try:
            hint = self.window.get_type_hint()
            dock = getattr(self._Gdk.WindowTypeHint, "DOCK", None)
            popup = getattr(self._Gdk.WindowTypeHint, "POPUP_MENU", None)
            hint_is_dock = dock is not None and hint in (dock, popup)
        except Exception:  # noqa: BLE001
            hint_is_dock = False
        self._drag_debug(
            f"unmanaged check: override={is_override} hint_dock={hint_is_dock}"
        )
        return needs_manual_drag(is_override, hint_is_dock)

    def _drag_debug(self, message):
        """Stderr trace for drag decisions; enabled with SOCKET_STREAM_DEBUG=1."""
        if os.environ.get("SOCKET_STREAM_DEBUG"):
            print(f"[drag] {message}", file=sys.stderr, flush=True)

    def _grab_pointer(self, event):
        """Grab the pointer globally so motion outside the panel still tracks.

        The implicit button grab usually covers this, but an explicit seat
        grab with ``owner_events=True`` keeps motion events flowing to the
        drag handle when the pointer leaves the (small) panel — important
        for override-redirect windows that some compositors treat oddly.
        """
        try:
            display = self._Gdk.Display.get_default()
            seat = display.get_default_seat()
            if seat is None:
                return False
            status = seat.grab(
                self.drag_handle.get_window(),
                self._Gdk.SeatCapabilities.ALL_POINTING,
                True,  # owner_events: keep receiving events anywhere
                None,  # default cursor
                event,
                None,
                None,
            )
            ok = status == getattr(self._Gdk.GrabStatus, "SUCCESS", status)
            self._drag_debug(f"seat grab status={status}")
            return ok
        except Exception as exc:  # noqa: BLE001 - grabbing is best effort
            self._drag_debug(f"seat grab failed: {exc}")
            return False

    def _ungrab_pointer(self):
        try:
            display = self._Gdk.Display.get_default()
            seat = display.get_default_seat()
            if seat is not None:
                seat.ungrab()
        except Exception:  # noqa: BLE001
            pass

    def _on_any_press(self, _widget, event):
        """Log every press that reaches the panel (diagnostics only)."""
        try:
            alloc = self.drag_handle.get_allocation()
            self._drag_debug(
                f"press on panel at ({int(event.x_root)},{int(event.y_root)}) "
                f"handle alloc={alloc.x},{alloc.y} {alloc.width}x{alloc.height}"
            )
        except Exception:  # noqa: BLE001 - diagnostics only
            self._drag_debug("press on panel (allocation unavailable)")
        return False

    def _on_drag_start(self, _widget, event):
        if getattr(event, "button", None) != 1:
            return False
        if self._window_is_unmanaged() and display_is_x11(self.display_name):
            # Unmanaged windows get no window-manager move support, so the
            # panel moves itself while the button is held: keep the
            # pointer-to-origin offset from the press constant. Wayland
            # clients cannot self-move; there the WM path stays the honest
            # fallback (managed windows keep using it everywhere).
            try:
                self._drag_origin = tuple(int(v) for v in self.window.get_position())
                self._drag_grab = (int(event.x_root), int(event.y_root))
                self._drag_manual = True
                grabbed = self._grab_pointer(event)
                self.drag_handle.grab_add()
                self._drag_debug(
                    f"manual drag start origin={self._drag_origin} "
                    f"grab={self._drag_grab} seat_grab={grabbed}"
                )
                return True
            except Exception as exc:  # noqa: BLE001 - fall through to the WM path
                self._drag_debug(f"manual drag setup failed: {exc}")
                self._drag_manual = False
        try:
            self._drag_debug("WM drag (begin_move_drag)")
            self.window.begin_move_drag(1, int(event.x_root), int(event.y_root), event.time)
            return True
        except Exception:
            return False

    def _on_drag_motion(self, _widget, event):
        if not self._drag_manual:
            return False
        try:
            new_x, new_y = manual_drag_position(
                self._drag_origin[0],
                self._drag_origin[1],
                self._drag_grab[0],
                self._drag_grab[1],
                int(event.x_root),
                int(event.y_root),
            )
            self.window.move(new_x, new_y)
        except Exception:  # noqa: BLE001 - keep the drag alive on odd events
            pass
        return True

    def _on_drag_release(self, _widget, _event):
        if not getattr(self, "_drag_manual", False):
            return False
        self._drag_manual = False
        self.drag_handle.grab_remove()
        self._ungrab_pointer()
        self._drag_debug("manual drag end")
        return True

    # ---- exclusion plan -------------------------------------------------

    def _apply_plan(self):
        plan = self.plan
        applied = []
        if plan.keep_above:
            try:
                self.window.set_keep_above(True)
                applied.append("keep-above")
            except Exception:  # noqa: BLE001 - best effort
                pass
        if plan.skip_taskbar:
            for setter in ("set_skip_taskbar_hint", "set_skip_pager_hint"):
                try:
                    getattr(self.window, setter)(True)
                except Exception:  # noqa: BLE001
                    pass
            applied.append("skip-taskbar + skip-pager")
        if plan.window_type:
            hint_name = plan.window_type.rsplit("_", 1)[-1]
            hint = getattr(self._Gdk.WindowTypeHint, hint_name, None)
            if hint is not None:
                try:
                    self.window.set_type_hint(hint)
                    applied.append(f"type-hint={hint_name.lower()}")
                    if hint_name == "DOCK":
                        # The dock layer is above fullscreen windows and is
                        # nonactivating on map; no titlebar is drawn for it.
                        self.window.set_decorated(False)
                        self._center_window()
                except Exception:  # noqa: BLE001
                    pass
        if plan.override_redirect:
            if self._try_override_redirect():
                applied.append("override-redirect (unmanaged)")
            else:
                applied.append("override-redirect unavailable")
        self._applied = applied
        self._drag_debug(f"apply_plan: {applied}")
        return applied

    def _clear_plan(self):
        """Best-effort removal of hints when the user disables stealth."""
        for setter, value in (
            ("set_keep_above", False),
            ("set_skip_taskbar_hint", False),
            ("set_skip_pager_hint", False),
        ):
            try:
                getattr(self.window, setter)(value)
            except Exception:  # noqa: BLE001 - window managers vary
                pass
        normal_hint = getattr(self._Gdk.WindowTypeHint, "NORMAL", None)
        if normal_hint is not None:
            try:
                self.window.set_type_hint(normal_hint)
            except Exception:  # noqa: BLE001
                pass
        for target in (self._gdk_window(), self.window):
            setter = getattr(target, "set_override_redirect", None) if target is not None else None
            if callable(setter):
                try:
                    setter(False)
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.window.set_decorated(True)
        except Exception:  # noqa: BLE001
            pass
        self._applied = []

    def _gdk_window(self):
        try:
            return self.window.get_window()
        except Exception:  # noqa: BLE001
            return None

    def _center_window(self):
        """Place the panel at the centre of the primary monitor."""
        try:
            screen = self.window.get_screen()
            primary = screen.get_primary_monitor()
            monitor = screen.get_monitor_geometry(primary)
            width, height = self.window.get_size()
            if width <= 1 or height <= 1:
                width, height = self.window.get_default_size()
            x = monitor.x + max(0, (monitor.width - width) // 2)
            y = monitor.y + max(0, (monitor.height - height) // 2)
            self.window.move(x, y)
            self._drag_debug(
                f"center: primary={primary} monitor={monitor.x},{monitor.y} "
                f"{monitor.width}x{monitor.height} size={width}x{height} "
                f"-> move({x}, {y})"
            )
        except Exception as exc:  # noqa: BLE001 - placement is best effort
            self._drag_debug(f"center failed: {exc}")

    def _try_override_redirect(self):
        """Make the X11 toplevel unmanaged (override-redirect).

        GTK3 does not expose this on ``Gtk.Window``, but the introspectable
        ``Gdk.Window.set_override_redirect`` works before the first map.
        Unmanaged windows have no taskbar/pager entry and stay above managed
        windows regardless of the window manager. On an already-mapped window
        the X11 attribute cannot change, so this honestly reports failure.
        """
        try:
            if self.window.get_mapped():
                return False
        except Exception:  # noqa: BLE001
            pass
        for target in (self._gdk_window(), self.window):
            setter = getattr(target, "set_override_redirect", None) if target is not None else None
            if not callable(setter):
                continue
            try:
                setter(True)
            except Exception:  # noqa: BLE001 - try the next mechanism
                continue
            try:
                self.window.set_decorated(False)
            except Exception:  # noqa: BLE001
                pass
            self._center_window()
            return True
        # GTK3 has no ``POPUP`` hint; ``POPUP_MENU`` is the closest popup
        # type. It does not set override-redirect, but is usually off-taskbar.
        try:
            hint = getattr(self._Gdk.WindowTypeHint, "POPUP_MENU", None)
            if hint is None:
                return False
            self.window.set_type_hint(hint)
            self.window.set_decorated(False)
            return True
        except Exception:  # noqa: BLE001
            return False

    def applied_hints(self):
        return list(self._applied)

    # ---- visibility -----------------------------------------------------

    def is_visible(self):
        try:
            return bool(self.window.get_visible())
        except Exception:  # noqa: BLE001
            return False

    def _should_hide(self):
        # Visibility is user-controlled. Never auto-hide on focus or share state.
        return should_hide(self.plan, self._share_active, self._user_hidden)

    def _sync_visibility(self):
        if self._should_hide():
            if self.is_visible():
                self.window.hide()
        elif self._ever_shown and not self.is_visible():
            self._show_window()

    def show(self):
        """Explicitly show the panel and clear the user's Close intent.

        This is the deliberate Open/Show path: the **Open answer panel**
        button and the show shortcuts. ``reveal()`` is the automatic path.
        """
        was_visible = self.is_visible()
        was_shown = self._ever_shown
        self._user_hidden = False
        self._ever_shown = True
        if not self._should_hide():
            self._show_window()
            if was_shown:
                # A minimized GTK window can still have visible=True, so
                # show_all() alone cannot restore an explicit Show request.
                # Leave the first map and nonactivating focus policy intact.
                try:
                    self.window.deiconify()
                except Exception:  # noqa: BLE001 - the compositor may refuse
                    pass
            self._schedule_input_shape()
            if not was_visible and getattr(self, "_motion_enabled", False):
                self._fade_in()
        return self.is_visible()

    def reveal(self):
        """Map the panel for an automatic event unless the user closed it.

        Start, Ask, capture and answer updates call this instead of ``show()``
        so an asynchronous startup completing after an explicit Close cannot
        resurrect the panel. Close stays in force for new answers and later
        starts until the user asks for the panel again with ``show()``.
        """
        if self._user_hidden:
            return False
        return self.show()

    def hide(self):
        self._user_hidden = True
        self._on_drag_release(None, None)
        self._on_resize_release(None, None)
        self._cancel_fade()
        self.restore_nonactivating()
        self.window.hide()
        return False

    def set_capture_hint(self, accelerator=None):
        """Name the resolved Capture shortcut in the Capture button tooltip."""
        hint = f" · shortcut {accelerator}" if accelerator else ""
        self.capture_button.set_tooltip_text(
            "Read the screen now and answer what is on it "
            f"(accessibility first, screenshot fallback){hint}")

    def _cancel_fade(self):
        if getattr(self, "_fade_tick", None) is not None:
            self.window.remove_tick_callback(self._fade_tick)
            self._fade_tick = None
            self.window.set_opacity(1.0)

    def _fade_in(self):
        self._cancel_fade()
        start = self._GLib.get_monotonic_time()
        self.window.set_opacity(0.45)

        def tick(_widget, _clock):
            progress = min(1.0, (self._GLib.get_monotonic_time() - start) / 160000)
            eased = 1 - (1 - progress) ** 3
            self.window.set_opacity(0.45 + 0.55 * eased)
            if progress >= 1:
                self._fade_tick = None
                return False
            return True

        self._fade_tick = self.window.add_tick_callback(tick)

    def toggle(self):
        # Keep legacy toggle callers from unexpectedly closing the panel. The
        # explicit Close button and window close control call hide() directly.
        return self.show()

    def apply_share_state(self, active):
        """Record the share state without changing panel visibility."""
        self._share_active = bool(active)
        self._sync_visibility()
        return self.is_visible()

    def set_stealth(self, enabled):
        self.stealth = bool(enabled)
        if self.stealth:
            self._apply_plan()
        else:
            self._clear_plan()
        self._sync_visibility()
        return self.stealth

    # ---- content --------------------------------------------------------

    def set_answer(self, text):
        text = (text or "")[:ANSWER_LIMIT]
        if self._raw_answer == text:
            return
        self._raw_answer = text
        self._schedule_render()

    def append_answer(self, text):
        if not text:
            return
        self.set_answer((self._raw_answer + text)[:ANSWER_LIMIT])

    def answer_text(self):
        return answer_parts(self._raw_answer)[1]

    def _schedule_render(self):
        # Coalesce fast token streams; only the changed conversation tail touches GTK.
        if self._render_timeout is None:
            self._render_timeout = self._GLib.timeout_add(80, self._flush_answer)

    def _conversation_runs(self):
        history = self._model.state.history()
        selected = self._display_request[1] if self._display_request else ""
        retained = {item["request_id"] for item in history}
        for rid in set(self._conversation_cache) - retained:
            del self._conversation_cache[rid]
        runs = []
        for item in history:
            rid = item["request_id"]
            raw = self._raw_answer if rid == selected else item["answer"]
            key = (item["question_display"], item["question"], item["status"], raw)
            cached = self._conversation_cache.get(rid)
            if cached is None or cached[0] != key:
                cached = (key, conversation_turn_runs(item, raw))
                self._conversation_cache[rid] = cached
            runs.extend(cached[1])
        return runs

    def _turn_pin(self, button, request_id):
        if self._syncing_pin:
            return
        view = self._model.state.display_snapshot()
        if button.get_active():
            self.pin_question(request_id)
        elif view["pinned"] and view["request_id"] == request_id:
            self.follow_latest()

    def _insert_turn_pin(self, buffer, request_id):
        anchor = buffer.create_child_anchor(buffer.get_end_iter())
        button = style(self._Gtk.ToggleButton(label="📌"), "ss-pin")
        button.set_relief(self._Gtk.ReliefStyle.NONE)
        button.get_accessible().set_name("Pin question for review")
        button.set_tooltip_text("Pin this question for review")
        button.connect("toggled", self._turn_pin, request_id)
        self.answer.add_child_at_anchor(button, anchor)
        self._pin_buttons[request_id] = button
        self._pin_anchors[request_id] = anchor
        button.show_all()

    def _sync_turn_pins(self):
        view = self._model.state.display_snapshot()
        selected = view["request_id"]
        self._syncing_pin = True
        try:
            for rid, button in self._pin_buttons.items():
                pinned = view["pinned"] and rid == selected
                button.set_active(pinned)
                description = "Unpin question" if pinned else "Pin question for review"
                button.set_tooltip_text(description)
                button.get_accessible().set_name(description)
            # Compatibility for callers which refer to the selected pin.
            self.pin_button = self._pin_buttons.get(selected)
        finally:
            self._syncing_pin = False

    def _flush_answer(self):
        self._render_timeout = None
        if getattr(self, "_destroyed", False):
            return False
        runs = self._conversation_runs()
        adjustment = self.answer_scroll.get_vadjustment()
        scroll_value = adjustment.get_value()
        scroll_epoch = self._scroll_epoch
        at_bottom = scroll_value + adjustment.get_page_size() >= adjustment.get_upper() - 36
        previous = self._rendered_runs
        common = 0
        while common < min(len(previous), len(runs)) and previous[common] == runs[common]:
            common += 1
        if common < len(previous) or common < len(runs):
            buffer = self.answer.get_buffer()
            # A GtkTextChildAnchor occupies exactly one buffer character.
            offset = sum(1 if tag == "pin" else len(text) for text, tag in previous[:common])
            for rid, tag in previous[common:]:
                if tag == "pin":
                    self._pin_buttons.pop(rid, None)
                    self._pin_anchors.pop(rid, None)
            buffer.delete(buffer.get_iter_at_offset(offset), buffer.get_end_iter())
            for text, tag in runs[common:]:
                if tag == "pin":
                    self._insert_turn_pin(buffer, text)
                else:
                    buffer.insert_with_tags_by_name(buffer.get_end_iter(), text, tag)
            self._rendered_runs = runs
        view = self._model.state.display_snapshot()
        self.conversation.update(
            self._model.state.history(),
            pinned_id=view["request_id"] if view["pinned"] else "",
            session_id=view["session_id"],
        )
        if self.conversation.card_count():
            self.answer_stack.set_visible_child_name("conversation")
            self.copy_button.set_sensitive(bool(self.answer_text().strip()))
            return False  # The conversation reader manages its own scroll position.
        self.answer_stack.set_visible_child_name("answer" if runs else "empty")
        self._sync_turn_pins()
        self.copy_button.set_sensitive(bool(self.answer_text().strip()))
        key = self._display_request
        jump = self._scroll_to_request
        self._scroll_to_request = None
        if jump is None and at_bottom and not self._model.state.display_snapshot()["pinned"]:
            jump = self._new_turn
        self._new_turn = None

        def restore_scroll():
            if not getattr(self, "_destroyed", False) and self._display_request == key:
                if self._scroll_epoch != scroll_epoch:
                    # The reader moved after this flush was scheduled; keep
                    # their position instead of snapping back to stale
                    # geometry or the bottom.
                    return False
                anchor = self._pin_anchors.get(jump)
                if anchor is not None and not anchor.get_deleted():
                    iterator = self.answer.get_buffer().get_iter_at_child_anchor(anchor)
                    self.answer.scroll_to_iter(iterator, 0.03, True, 0, 0)
                elif at_bottom and not self._model.state.display_snapshot()["pinned"]:
                    adjustment.set_value(max(0, adjustment.get_upper() - adjustment.get_page_size()))
                else:
                    adjustment.set_value(min(scroll_value, max(0, adjustment.get_upper() - adjustment.get_page_size())))
            return False

        self._GLib.idle_add(restore_scroll)
        return False

    def bind_state(self, state):
        self._frozen_display = None
        self._skip_request_id = ""
        self._model.state = state
        self.render_state()

    def render_state(self, provider=None):
        """Render the bounded conversation; selection only changes review/copy."""
        if provider is not None:
            self._provider = provider
        live = self._model.state.display_snapshot()
        if self._frozen_display is not None and self._frozen_display["session_id"] != live["session_id"]:
            self._frozen_display = None
        state = self._frozen_display or live
        self.answer_pause_button.set_label("Continue answer" if self._frozen_display is not None else "Pause answer")
        self.answer_pause_button.set_sensitive(bool(state["request_id"]))
        engine = self._model.state.snapshot()
        older = bool(engine["request_id"] and state["request_id"] != engine["request_id"])
        self.next_question_button.set_sensitive(older or (
            engine["status"] == "thinking" and engine["request_id"] != self._skip_request_id
            and (self._on_next_question is not None or self._child is not None)))
        key = (state["session_id"], state["request_id"])
        key_changed = key != self._display_request
        if state["session_id"] != self._render_session:
            self._render_session = state["session_id"]
            self._conversation_cache.clear()
            self._scroll_to_request = None
            self._new_turn = None
            self.answer.get_buffer().set_text("")
            self._rendered_runs = []
            self._pin_buttons.clear()
            self._pin_anchors.clear()
            self.pin_button = None
        if key_changed:
            self._display_request = key
            if not state["pinned"] and state["request_id"]:
                self._new_turn = state["request_id"]
        self._raw_answer = state["answer"]
        # Source/history changes may occur without any change to the selected
        # answer, especially while an older question is pinned.
        self.conversation.update(
            self._model.state.history(),
            pinned_id=state["request_id"] if state["pinned"] else "",
            session_id=state["session_id"],
        )
        if self.conversation.card_count():
            self.answer_stack.set_visible_child_name("conversation")
            if state["pinned"] and key_changed:
                self.conversation.jump(state["request_id"])
        else:
            self._schedule_render()
        sources = {"screen": "Screen", "accessibility": "Accessibility", "ocr": "Local OCR",
                   "microphone": "Microphone", "playback": "System audio", "file": "Imported",
                   "manual": "Typed question"}
        self.source_label.set_text(sources.get(state["source"], "Ready"))
        self.provider_label.set_text(self._provider)
        self.provider_label.set_tooltip_text(self._provider)
        usage = state.get("token_usage", "Cache usage not reported")
        self.token_usage_label.set_text(usage)
        self.token_usage_label.set_tooltip_text(usage)
        session_status = live["session_status"]
        is_audio = self._model.snapshot()["source"] in ("microphone", "playback")
        status = {"idle": "Ready", "observing": "Listening" if is_audio else "Reading screen",
                  "thinking": "Answering", "ready": "Listening" if is_audio else "Ready",
                  "paused": "Paused", "error": "Needs attention", "stopped": "Stopped"}.get(session_status, "Ready")
        self.set_status(status)
        busy = session_status == "thinking"
        self.spinner.set_visible(busy)
        if busy and self._motion_enabled:
            self.spinner.start()
        else:
            self.spinner.stop()
        self._show_progress()
        self._sync_turn_pins()
        self.latest_button.set_visible(state["pinned"])
        count = state["newer_count"]
        self.latest_button.set_label(f"{count} new · Latest" if count else "Follow latest")
        notice = state["error"]
        if not notice and state["live_error"]:
            notice = "Live session: " + state["live_error"]
        if not notice and state["status"] == "interrupted":
            notice = "This answer was interrupted. Newer answers are below in the conversation."
        self.notice.set_text(notice)
        self.notice.set_visible(bool(notice))
        if state["error"]:
            self.empty_title.set_text("The answer couldn't be completed.")
            self.empty_detail.set_text(state["error"])
        elif state["request_id"]:
            title = "Thinking through your question…" if state["status"] == "thinking" else "No answer text yet."
            self.empty_title.set_text(title)
            self.empty_detail.set_text("The conversation updates as the answer arrives." if busy
                                       else "Start or resume a session to continue.")
        else:
            self.empty_title.set_text("A little space to think.")
            self.empty_detail.set_text("Ask a practice question.\nYour conversation will appear here.")
        transcript = self._model.snapshot()["transcript"]
        if transcript != getattr(self, "_transcript_text", None):
            self._transcript_text = transcript
            self.transcript.get_buffer().set_text(transcript or "Recognized speech will appear here when audio listening starts.")
        screen = self._model.snapshot().get("screen", "")
        if screen != getattr(self, "_screen_text", None):
            self._screen_text = screen
            self.screen_view.get_buffer().set_text(
                screen or "What the app reads from your screen appears here.")
        self.copy_button.set_sensitive(bool(self.answer_text().strip()))

    def _selection_changed(self):
        self._frozen_display = None
        self._scroll_to_request = self._model.state.display_snapshot()["request_id"]
        self.render_state()
        if self._on_selection_changed is not None:
            self._on_selection_changed()

    def pin_question(self, request_id=None):
        if self._model.state.pin(request_id):
            self._selection_changed()

    def toggle_pin(self):
        if self._model.state.toggle_pin():
            self._selection_changed()

    def follow_latest(self):
        if self._model.state.follow_latest():
            self._selection_changed()

    def step_question(self, direction):
        if self._model.state.step_question(direction):
            self._selection_changed()

    def set_status(self, text):
        self.status.set_text(text or "")
        self.status.set_tooltip_text(text or "")

    def copy_answer(self):
        if self._on_copy is not None:
            self._on_copy(self.answer_text())
            return
        try:
            clipboard = self._Gtk.Clipboard.get(self._Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(self.answer_text(), -1)
            self.set_status("Answer copied to clipboard")
        except Exception:  # noqa: BLE001
            self.set_status("Could not access the clipboard")

    # ---- events ---------------------------------------------------------

    def feed_event(self, event):
        if not self._model.feed(event):
            return False
        self.render_state()
        state = self._model.snapshot()
        self.pause_button.set_label("Resume" if state["status"] == "paused" else "Pause")
        self.pause_button.set_sensitive(self._child is not None and state["status"] not in ("idle", "stopped"))
        return True

    # ---- controls -------------------------------------------------------

    def _toggle_answer_pause(self, *_args):
        if self._frozen_display is None:
            view = self._model.state.display_snapshot()
            if not view["request_id"]:
                return
            self._frozen_display = view
        else:
            self._frozen_display = None
        self.render_state()

    def _next_question_clicked(self, *_args):
        view = self._model.state.snapshot()
        selected = self._frozen_display or self._model.state.display_snapshot()
        if view["request_id"] and selected["request_id"] != view["request_id"]:
            self._frozen_display = None
            self._model.state.follow_latest()
            self.render_state()
            return
        if view["status"] != "thinking" or view["request_id"] == self._skip_request_id:
            return
        self._skip_request_id = view["request_id"]
        self._frozen_display = None
        try:
            if self._on_next_question is not None:
                sent = self._on_next_question()
            elif self._child is not None and self._child.stdin is not None:
                self._child.stdin.write("next-question\n")
                self._child.stdin.flush()
                sent = True
            else:
                sent = False
        except (OSError, ValueError):
            sent = False
        if sent is False:
            self._skip_request_id = ""
            self.set_status("Could not cancel the current answer")
        self.render_state()

    def _on_answer_scroll(self, _widget, _event):
        """Wheel/trackpad scrolling outranks a render's pending restore."""
        self._scroll_epoch += 1
        return False

    def scroll_answer(self, direction):
        """Scroll one readable page without changing the selected answer.

        Uses 80% of the visible page (minimum 40 px) and clamps to the real
        bounds. Exposed as ``Ctrl+Alt+PageUp`` (``scroll_answer_up``) and
        ``Ctrl+Alt+PageDown`` (``scroll_answer_down``).
        """
        adjustment = self.answer_scroll.get_vadjustment()
        self._scroll_epoch += 1
        step = max(40.0, adjustment.get_page_size() * 0.8)
        maximum = self._answer_scroll_bottom(adjustment)
        adjustment.set_value(max(adjustment.get_lower(), min(maximum, adjustment.get_value() + direction * step)))
        return True

    @staticmethod
    def _answer_scroll_bottom(adjustment):
        """Real last readable position: upper minus the visible page."""
        return max(adjustment.get_lower(),
                   adjustment.get_upper() - adjustment.get_page_size())

    def scroll_answer_to_top(self):
        """``Ctrl+Alt+Home``: jump to the first readable line."""
        adjustment = self.answer_scroll.get_vadjustment()
        self._scroll_epoch += 1
        adjustment.set_value(adjustment.get_lower())
        return True

    def scroll_answer_to_bottom(self):
        """``Ctrl+Alt+End``: jump to the last readable line."""
        adjustment = self.answer_scroll.get_vadjustment()
        self._scroll_epoch += 1
        adjustment.set_value(self._answer_scroll_bottom(adjustment))
        return True

    def _on_compact(self, button):
        self.session_expander.set_expanded(not button.get_active())
        self.compact = button.get_active()
        self.body.set_spacing(4 if self.compact else 10)
        self.body.set_border_width(12 if self.compact else 18)
        if self.compact:
            self.history_button.set_active(False)
        self.window.resize(*(COMPACT_PANEL_SIZE if self.compact else PANEL_SIZE))

    def _on_delete(self, *_args):
        self.hide()
        return True

    def _pause(self):
        if self._on_pause is not None:
            self._on_pause()
            return
        if self._child is None or self._child.stdin is None:
            return
        self._paused = not self._paused
        try:
            self._child.stdin.write("pause\n" if self._paused else "resume\n")
            self._child.stdin.flush()
            self.pause_button.set_label("Resume" if self._paused else "Pause")
        except OSError:
            self.set_status("Could not send pause/resume to the observation process")

    def _stop(self):
        if self._on_stop is not None:
            self._on_stop()
            return
        self._model.state.stop()
        self._terminate_child()
        self.render_state()
        self.pause_button.set_sensitive(False)

    def _terminate_child(self):
        child = self._child
        if child is None or child.poll() is not None:
            return
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                child.terminate()
            except OSError:
                pass

    # ---- lifecycle ------------------------------------------------------

    def _start_watch_timer(self):
        if self._watch_timeout is None:
            self._watch_timeout = self._GLib.timeout_add_seconds(2, self._tick)

    def _tick(self):
        self.apply_share_state(self._watcher.poll())
        return True

    def attach_child(self, child):
        """Track the observe-live process so Stop can terminate it."""
        self._child = child

    def run(self):
        self._start_watch_timer()
        self._Gtk.main()
        return 0

    def destroy(self):
        if getattr(self, "_destroyed", False):
            return
        self._destroyed = True
        if getattr(self, "_activity_timer", None) is not None:
            self._GLib.source_remove(self._activity_timer)
            self._activity_timer = None
        self._model.state.stop()
        self._terminate_child()
        self._on_drag_release(None, None)
        self._on_resize_release(None, None)
        self._cancel_fade()
        self._cancel_input_shape()
        self._cancel_focus_restore()
        if self._render_timeout is not None:
            self._GLib.source_remove(self._render_timeout)
            self._render_timeout = None
        if self._watch_timeout is not None:
            try:
                self._GLib.source_remove(self._watch_timeout)
            except Exception:  # noqa: BLE001
                pass
            self._watch_timeout = None
        self._Gtk.StyleContext.remove_provider_for_screen(self.window.get_screen(), self._surface_css)
        try:
            self.window.destroy()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._Gtk.main_level():
                self._Gtk.main_quit()
        except Exception:  # noqa: BLE001
            pass


def _stream_lines(stream, deliver):
    try:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                JOURNAL.record("overlay_invalid_event", source="ui", reason="invalid_json")
                continue
            deliver(event)
    except Exception as exc:  # noqa: BLE001 - reader thread must not crash the UI
        JOURNAL.record_error(f"Overlay reader error: {exc}", source="ui")


def main(argv=None):
    args = parse_args(argv)
    session = detect_session()
    backend = ensure_panel_backend(session)
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import GLib
    except (ImportError, ValueError) as exc:
        print(f"GTK3 unavailable: {exc}. Install python3-gi and gir1.2-gtk-3.0.", file=sys.stderr)
        return 2

    plan = build_plan(session, xwayland_dock=backend_is_x11(backend))
    appearance = load_saved_appearance()

    def persist_blending(enabled):
        """Standalone persistence: save the toggle and report a failure."""
        ok, message = persist_cursor_blending(enabled)
        if not ok:
            overlay.set_status(message)

    overlay = FloatingOverlay(
        plan=plan, session=session, stealth=args.stealth, compact=args.compact,
        opacity=args.opacity,
        font_size=appearance.get("font_size", 16),
        reduced_motion=appearance.get("reduced_motion", False),
        cursor_blending=appearance.get("cursor_blending", True),
        on_cursor_blending=persist_blending,
    )

    def deliver(event):
        if isinstance(event, dict):
            session_id = event.get("session_id")
            if isinstance(session_id, str):
                JOURNAL.set_session(session_id)
            if event.get("type") == "error":
                JOURNAL.record_error(
                    event.get("message", ""), source=event.get("source", "system"),
                    request_id=event.get("request_id", ""))
        overlay.feed_event(event)
        return False

    def idle_deliver(event):
        GLib.idle_add(deliver, event)
        return False

    if args.stdin:
        threading.Thread(
            target=_stream_lines, args=(sys.stdin, idle_deliver), daemon=True,
        ).start()
    else:
        provider = args.provider or "ollama"
        cli = args.cli or default_cli_path()
        if not Path(cli).is_file():
            print(
                f"socket_stream not found at {cli}. Build it with "
                "`cargo build -p socket_stream` or pass --cli PATH.",
                file=sys.stderr,
            )
            return 2
        command = observe_command(cli, provider, args.interval, args.allow_ocr, args.portal)
        try:
            child = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=None, text=True, bufsize=1, errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            JOURNAL.record_error(f"Could not start observation: {exc}", source="ui")
            print(f"Could not start observation: {exc}", file=sys.stderr)
            return 2
        overlay.attach_child(child)
        overlay.set_status(f"Observing · {provider}")
        threading.Thread(
            target=_stream_lines, args=(child.stdout, idle_deliver), daemon=True,
        ).start()

    overlay.show()
    return overlay.run()


if __name__ == "__main__":
    raise SystemExit(main())
