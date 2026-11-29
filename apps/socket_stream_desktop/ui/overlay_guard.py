"""Best-effort capture-exclusion strategy for the Linux floating overlay.

Pure standard library: importable with no GTK, no X11 and no D-Bus. The GTK
layer (``floating_overlay.py``) and the QA probe (``security-lab/overlay_probe.py``)
both consume this module.

Honest scope: Linux has no public API equivalent to Windows
``SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`` or macOS
``NSWindow.sharingType = .none``. Window hints below are best effort. Three
Wayland compositors document a per-window exclusion *rule* the user can
install (niri, Hyprland, KWin 6.7+); :mod:`capture_rules` writes it.
Stock GNOME Shell has no such rule; a separately deployed custom Mutter runtime
can filter its capture renderer. Runtime activation and capture verification
are reported separately. The floating panel remains visible during shares.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

SESSION_X11 = "x11"
SESSION_WAYLAND = "wayland"
SESSION_UNKNOWN = "unknown"

# EWMH state atoms that keep an unmanaged panel out of window pickers.
_X11_STATES = (
    "_NET_WM_STATE_ABOVE",
    "_NET_WM_STATE_STAYS_ON_TOP",
    "_NET_WM_STATE_SKIP_TASKBAR",
    "_NET_WM_STATE_SKIP_PAGER",
)
# The dock layer is above normal and above fullscreen windows in mutter, and
# dock windows are not focusable. That is the only client-side way to keep the
# panel above a fullscreen window on GNOME Wayland.
_X11_DOCK_STATES = (
    "_NET_WM_STATE_ABOVE",
    "_NET_WM_STATE_SKIP_TASKBAR",
    "_NET_WM_STATE_SKIP_PAGER",
)
_SKIP_CAPTURE = "_NET_WM_STATE_SKIP_CAPTURE"

# Compositors that document a per-window capture-exclusion rule. The setup
# itself lives in capture_rules.py; these hints are for status/reporting only.
_COMPOSITOR_RULE_HINT = {
    "niri": 'add a niri window rule: block-out-from "screen-capture"',
    "hyprland": "add a Hyprland window rule: no_screen_share = true",
    "kde": "use KWin 6.7+ on Wayland: Window Rules → Hide from Screencast",
    "gnome": "install and activate the matching custom Mutter capture runtime",
}
_RULE_COMPOSITORS = frozenset(_COMPOSITOR_RULE_HINT)

_PROBE_TIMEOUT = 0.4


class ProbeUnavailable(RuntimeError):
    """Raised when no supported screen-share probe is installed."""


@dataclass(frozen=True)
class SessionInfo:
    """Best-effort description of the current Linux session."""

    session_type: str
    desktop: str
    compositor: str
    has_x11_display: bool
    has_wayland_display: bool


@dataclass(frozen=True)
class ExclusionPlan:
    """What the overlay should try in order to stay out of a capture."""

    strategy: str
    guaranteed: bool
    override_redirect: bool
    keep_above: bool
    skip_taskbar: bool
    window_type: str
    atoms: Mapping[str, tuple]
    layer: str
    notes: tuple = field(default_factory=tuple)

    def as_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "guaranteed": self.guaranteed,
            "override_redirect": self.override_redirect,
            "keep_above": self.keep_above,
            "skip_taskbar": self.skip_taskbar,
            "window_type": self.window_type,
            "atoms": {name: list(values) for name, values in self.atoms.items()},
            "layer": self.layer,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class CaptureProtection:
    """Fresh mechanism evidence and recovery, separate from received-video proof."""

    state: str
    label: str
    recovery_action: str
    mechanism_active: bool = False
    verified: bool = False

    def as_dict(self) -> dict:
        return {
            "state": self.state, "label": self.label,
            "recovery_action": self.recovery_action,
            "mechanism_active": self.mechanism_active, "verified": self.verified,
        }


def panel_identity_matches(*, wm_class=None, wayland_app_id=None) -> Optional[bool]:
    """Compare observed window identity, never an intended GTK hint.

    Mutter matches the class component of X11's (instance, class) pair.
    Missing, malformed, or contradictory observations remain unknown.
    """
    observations = []
    if wm_class is not None:
        if (not isinstance(wm_class, (tuple, list)) or len(wm_class) != 2
                or any(not isinstance(value, str) for value in wm_class)):
            return None
        observations.append(wm_class[1] == "socket_stream_overlay")
    if wayland_app_id is not None:
        if not isinstance(wayland_app_id, str):
            return None
        observations.append(wayland_app_id == "socket_stream_overlay")
    if not observations or len(set(observations)) != 1:
        return None
    return observations[0]


def capture_protection(status, *, checking=False, stale=False,
                       identity_matches=None) -> CaptureProtection:
    """Classify a backend observation; callers must expire cached observations."""
    def value(name, default=None):
        return status.get(name, default) if isinstance(status, Mapping) else getattr(status, name, default)

    if checking or status is None:
        return CaptureProtection("checking", "Checking capture protection…", "wait")
    if stale:
        return CaptureProtection("stale", "Capture protection needs a fresh check", "check")
    backend = value("backend", "unknown")
    supported = value("supported", False) is True
    configured = value("configured", False) is True
    if backend == "gnome" and value("runtime_state") == "unsupported":
        return CaptureProtection("unavailable", "Whole-screen capture exclusion is unavailable", "share-window")
    if backend == "gnome" and value("packages_compatible") is False:
        return CaptureProtection("package_mismatch", "Capture runtime does not match installed packages", "rebuild-runtime")
    current = (supported and value("runtime_active", False) is True if backend == "gnome"
               else supported and configured and value("config_validated", False) is True)
    if current:
        if identity_matches is False:
            return CaptureProtection("identity_mismatch", "Panel identity does not match capture exclusion", "restart-app")
        if identity_matches is not True:
            return CaptureProtection("identity_unknown", "Capture filter available · panel identity unconfirmed", "check-panel-identity")
        verified = value("verified", False) is True
        if backend == "gnome":
            return CaptureProtection(
                "active", "Capture filter active · share verified" if verified else "Capture filter active · received video unverified",
                "setup" if value("fallback_latched", False) else "verify-share", True, verified)
        return CaptureProtection(
            "rule_configured", "Capture rule configured · share verified" if verified else "Capture rule configured · received video unverified",
            "verify-share", True, verified)
    if backend == "gnome":
        if value("deployed", False) is not True:
            if not value("runtime_state", ""):
                return CaptureProtection("unknown", "Capture protection could not be checked", "check")
            return CaptureProtection("runtime_missing", "Matching capture runtime is unavailable", "install-runtime")
        if value("fallback_latched", False):
            if value("startup_guard") == "pending" and not value("can_install", False):
                return CaptureProtection("guard_pending", "Capture runtime readiness is unconfirmed", "check")
            return CaptureProtection("rearm_required", "Capture startup protection needs to be rearmed", "setup")
        if value("restart_required", False):
            return CaptureProtection("login_required", "Capture runtime needs a new GNOME login", "login")
        if supported and not configured:
            return CaptureProtection("setup_required", "Capture exclusion is not set up", "setup")
        return CaptureProtection("unknown", "Capture protection is unconfirmed", "check")
    if supported and not configured:
        return CaptureProtection("setup_required", "Capture exclusion is not set up", "setup")
    if supported and configured:
        return CaptureProtection("unknown", "Capture rule has not been validated", "check")
    return CaptureProtection("unavailable", "Whole-screen capture exclusion is unavailable", "share-window")


def _compositor(desktop: str, session_type: str) -> str:
    name = desktop.lower()
    for token, compositor in (
        ("niri", "niri"),
        ("gnome", "gnome"),
        ("unity", "gnome"),
        ("plasma", "kde"),
        ("kde", "kde"),
        ("sway", "sway"),
        ("hyprland", "hyprland"),
        ("wlroots", "wlroots"),
    ):
        if token in name:
            return compositor
    if session_type == SESSION_X11:
        return "x11"
    return "unknown"


def detect_session(environ: Optional[Mapping[str, str]] = None) -> SessionInfo:
    """Classify the session from the environment. Never raises."""
    env: Mapping[str, str] = os.environ if environ is None else environ
    desktop = (env.get("XDG_CURRENT_DESKTOP") or env.get("XDG_SESSION_DESKTOP") or "").lower()
    has_wayland = bool(env.get("WAYLAND_DISPLAY"))
    has_x11 = bool(env.get("DISPLAY"))
    declared = (env.get("XDG_SESSION_TYPE") or "").lower()
    if declared == "wayland" or has_wayland:
        session_type = SESSION_WAYLAND
    elif declared == "x11" or has_x11:
        session_type = SESSION_X11
    else:
        session_type = SESSION_UNKNOWN
    return SessionInfo(
        session_type=session_type,
        desktop=desktop,
        compositor=_compositor(desktop, session_type),
        has_x11_display=has_x11,
        has_wayland_display=has_wayland,
    )


def prefer_x11_backend(session: SessionInfo) -> bool:
    """Return True when the panel should run through XWayland.

    GNOME Shell has no always-on-top protocol for Wayland clients and does not
    implement wlr-layer-shell. A Wayland toplevel is therefore covered by any
    focused or fullscreen window. mutter does honour the EWMH *dock* layer for
    X11 clients, and that layer stays above fullscreen windows without taking
    focus (verified on GNOME Shell 50 / mutter 18). KDE, niri and Hyprland are
    left on Wayland so their capture-exclusion rules keep applying.
    """
    return (
        session.session_type == SESSION_WAYLAND
        and session.compositor == "gnome"
        and session.has_x11_display
    )


def ensure_panel_backend(session: Optional[SessionInfo] = None) -> str:
    """Choose the GDK backend before GTK is imported and return the choice.

    An explicit ``GDK_BACKEND`` from the user always wins, including
    ``GDK_BACKEND=wayland`` to opt out of XWayland.
    """
    session = session or detect_session()
    explicit = (os.environ.get("GDK_BACKEND") or "").strip()
    if explicit:
        return explicit
    if prefer_x11_backend(session):
        os.environ["GDK_BACKEND"] = "x11"
    return os.environ.get("GDK_BACKEND", "")


def backend_is_x11(backend: Optional[str]) -> bool:
    """Return True when a ``GDK_BACKEND`` value selects X11."""
    parts = [part.strip().lower() for part in (backend or "").split(",")]
    return "x11" in parts


def display_is_x11(display_name: Optional[str]) -> bool:
    """Return True for a GDK display name that is not Wayland.

    GDK names Wayland displays ``wayland-0``; X11 displays are ``:0`` or
    ``:0.0``.
    """
    name = (display_name or "").strip().lower()
    return bool(name) and not name.startswith("wayland")


def build_plan(
    session: SessionInfo, *, compositor_skip_capture: bool = False,
    xwayland_dock: bool = False, runtime_active: bool = False,
) -> ExclusionPlan:
    """Return the best-effort exclusion plan for ``session``.

    ``compositor_skip_capture`` means the user has *already configured* the
    compositor to exclude this window (for example a niri
    ``block-out-from=screencast`` rule). A configured rule is not evidence of
    successful runtime exclusion; no plan claims a capture guarantee.

    ``xwayland_dock`` requests the X11 dock-layer overlay used on GNOME
    Wayland, where a Wayland toplevel cannot stay above fullscreen windows.
    It changes stacking, not capture exclusion.

    ``runtime_active`` is the capture backend's observation of the custom
    GNOME compositor process. It does not establish pixel-level exclusion.
    """
    if session.session_type == SESSION_X11:
        states = list(_X11_STATES)
        notes = [
            "X11 has no per-window exclusion from a full-screen XGetImage capture.",
            "Override-redirect and skip-taskbar keep the panel out of most window pickers.",
        ]
        if compositor_skip_capture:
            states.append(_SKIP_CAPTURE)
            notes.append("Compositor was configured to honour _NET_WM_STATE_SKIP_CAPTURE.")
        else:
            notes.append(
                "Set compositor_skip_capture=True only when the compositor honours "
                "_NET_WM_STATE_SKIP_CAPTURE."
            )
        return ExclusionPlan(
            strategy="x11-override-redirect",
            guaranteed=False,
            override_redirect=True,
            keep_above=True,
            skip_taskbar=True,
            window_type="_NET_WM_WINDOW_TYPE_NOTIFICATION",
            atoms={"_NET_WM_STATE": tuple(states)},
            layer="",
            notes=tuple(notes),
        )

    if session.session_type == SESSION_WAYLAND:
        if xwayland_dock:
            notes = [
                "The panel runs through XWayland so mutter can place it in the dock layer.",
                "The dock layer stays above fullscreen windows and does not take focus.",
                "Dock stacking alone does not exclude the panel from captures.",
            ]
            if session.compositor == "gnome" and runtime_active:
                notes.append("Custom Mutter capture runtime is active; browser capture is unverified.")
            elif session.compositor == "gnome" and compositor_skip_capture:
                notes.append("Custom Mutter activation is configured; the running compositor must load it.")
            elif compositor_skip_capture:
                notes.append("Compositor exclusion rule is configured for this window.")
            elif session.compositor == "gnome":
                notes.append(
                    "Stock GNOME includes the panel in whole-screen shares. "
                    "Capture filtering requires the custom Mutter runtime."
                )
            return ExclusionPlan(
                strategy="xwayland-dock",
                guaranteed=False,
                override_redirect=False,
                keep_above=True,
                skip_taskbar=True,
                window_type="_NET_WM_WINDOW_TYPE_DOCK",
                atoms={"_NET_WM_STATE": tuple(_X11_DOCK_STATES)},
                layer="dock",
                notes=tuple(notes),
            )
        notes = [
            "A Wayland portal screencast captures whole outputs unless the "
            "compositor supports a per-window exclusion rule.",
            "SocketStream keeps the panel visible during screen shares; it may be captured.",
            "Wayland ignores client always-on-top and skip-taskbar hints; the "
            "compositor decides stacking. Use the window menu (GNOME: Always on "
            "Top) if the panel must stay above other windows.",
        ]
        if session.compositor == "gnome" and runtime_active:
            notes.append("Custom Mutter capture runtime is active; browser capture is unverified.")
        elif session.compositor == "gnome" and compositor_skip_capture:
            notes.append("Custom Mutter activation is configured; the running compositor must load it.")
        elif compositor_skip_capture:
            notes.append("Compositor exclusion rule is configured for this window.")
        else:
            hint = _COMPOSITOR_RULE_HINT.get(session.compositor)
            if hint:
                notes.append(f"On {session.compositor}, {hint}.")
        return ExclusionPlan(
            strategy="wayland-toplevel",
            guaranteed=False,
            override_redirect=False,
            keep_above=False,
            skip_taskbar=False,
            window_type="",
            atoms={},
            layer="toplevel",
            notes=tuple(notes),
        )

    return ExclusionPlan(
        strategy="none",
        guaranteed=False,
        override_redirect=False,
        keep_above=False,
        skip_taskbar=False,
        window_type="",
        atoms={},
        layer="",
        notes=("Unknown session type; capture exclusion is unavailable.",),
    )


def capability_report(
    session: SessionInfo, *, compositor_skip_capture: bool = False,
    xwayland_dock: bool = False,
    capture_rule_supported: Optional[bool] = None,
    runtime_deployed: bool = False, runtime_active: bool = False,
    restart_required: bool = False,
) -> dict:
    """Honest, human-readable verdict for the current session.

    ``compositor_skip_capture`` means a compositor rule for this window is
    already installed; :mod:`capture_rules` is the only supported setup path.
    GNOME's deployment, process activation and restart state come from the
    capture backend. ``runtime_verified`` stays False: proving exclusion needs
    a real screen share.
    """
    plan = build_plan(
        session, compositor_skip_capture=compositor_skip_capture,
        xwayland_dock=xwayland_dock,
        runtime_active=runtime_active,
    )
    compositor = session.compositor
    rule_backend = (
        compositor if compositor in _RULE_COMPOSITORS
        and session.session_type == SESSION_WAYLAND else ""
    )
    rule_supported = bool(rule_backend) and (
        capture_rule_supported if capture_rule_supported is not None
        else compositor not in ("kde", "gnome")
    )
    limitations = [
        "Linux has no per-window exclusion API equivalent to Windows WDA_EXCLUDEFROMCAPTURE.",
        "X11 clients with display access can still read the window with XGetImage.",
        "A Wayland portal screencast captures whole outputs unless the compositor applies a per-window rule.",
        "Window hints are best effort and compositor dependent.",
    ]
    if compositor == "gnome":
        limitations.append(
            "Stock GNOME has no per-window exclusion rule; custom Mutter filtering "
            "depends on the deployed build and capture path."
        )
    elif session.session_type == SESSION_WAYLAND and not rule_backend:
        limitations.append(
            f"{compositor or 'This compositor'} has no documented per-window "
            "capture-exclusion rule."
        )
    if compositor == "gnome" and session.session_type == SESSION_WAYLAND:
        if runtime_active and rule_supported:
            mechanism = "custom Mutter capture runtime active; capture pixels unverified"
            recommended = (
                "Check the received video in a real whole-screen share while the "
                "panel stays visible locally. Test panel movement and underlying animation."
            )
        elif restart_required:
            mechanism = "custom Mutter activation changed; fresh GNOME login required"
            recommended = "Log out and back in, then check runtime status and a real whole-screen share."
        elif compositor_skip_capture:
            mechanism = "custom Mutter activation configured; running runtime not confirmed active"
            recommended = "Check the capture backend details and runtime compatibility before testing a share."
        elif rule_supported:
            mechanism = "custom Mutter runtime available; activation not configured"
            recommended = "Use Set up exclusion, log out and back in, then verify a real whole-screen share."
        else:
            mechanism = (
                "XWayland dock layer; capture exclusion unavailable"
                if plan.strategy == "xwayland-dock" else "Wayland toplevel; capture exclusion unavailable"
            )
            recommended = (
                "Stock GNOME cannot exclude one window from entire-screen shares. "
                "Install the matching custom Mutter runtime and use Set up exclusion. "
                "Share a single application window while the runtime is unavailable. "
                "SocketStream does not auto-hide the panel."
            )
    elif compositor_skip_capture and rule_supported and session.session_type == SESSION_WAYLAND:
        mechanism = f"compositor exclusion rule configured for this window ({compositor})"
        recommended = (
            "Keep the compositor rule installed and confirm it with a real screen "
            "share. SocketStream never hides the panel automatically."
        )
    elif session.session_type == SESSION_X11:
        mechanism = "override-redirect + EWMH skip hints; panel remains visible during shares"
        recommended = (
            "X11 cannot exclude a window from a full-screen capture. Share a single "
            "application window, or use niri, Hyprland, or KWin 6.7+ on "
            "Wayland with a compositor rule. SocketStream does not auto-hide the panel."
        )
    elif session.session_type == SESSION_WAYLAND:
        mechanism = "Wayland toplevel hints; panel remains visible during shares"
        if rule_backend:
            hint = _COMPOSITOR_RULE_HINT[rule_backend]
            recommended = (
                f"On {compositor}, {hint}. Run `python3 capture_rules.py install` "
                "(or use Set up exclusion in the app) to add it. Until then the "
                "visible panel may appear in a whole-screen capture. SocketStream "
                "does not auto-hide the panel."
            )
        else:
            recommended = (
                "This compositor has no documented per-window exclusion rule. Share a "
                "single application window; the visible panel may appear in a "
                "whole-screen capture. SocketStream does not auto-hide the panel."
            )
    else:
        mechanism = "no supported exclusion hints; panel remains visible during shares"
        recommended = (
            "Capture exclusion is unavailable in this session. The visible panel may "
            "appear in screen captures. SocketStream does not auto-hide the panel."
        )
    return {
        "session": session.session_type,
        "compositor": compositor,
        "guaranteed": plan.guaranteed,
        "mechanism": mechanism,
        "limitations": limitations,
        "recommended": recommended,
        "capture_rule": {
            "backend": rule_backend,
            "supported": rule_supported,
            "configured": bool(compositor_skip_capture),
            "deployed": bool(runtime_deployed),
            "runtime_active": bool(runtime_active and rule_supported),
            "restart_required": bool(restart_required),
            "runtime_verified": False,
            "setup": "python3 capture_rules.py install" if rule_supported else "",
        },
    }


def should_hide(plan: Optional[ExclusionPlan], share_active: Optional[bool], user_hidden: bool,
                *, hide_when_unprotected=False, protection_active=False, share_checked=True) -> bool:
    """Preserve local visibility unless explicitly hidden or the fallback is enabled."""
    del plan
    if user_hidden:
        return True
    if not hide_when_unprotected or protection_active:
        return False
    return not (share_checked and share_active is False)


def manual_drag_position(
    win_x: int,
    win_y: int,
    grab_root_x: int,
    grab_root_y: int,
    pointer_root_x: int,
    pointer_root_y: int,
) -> tuple:
    """Panel origin after a manual (unmanaged-window) drag.

    Override-redirect and dock-type windows get no window-manager move
    support, so the panel moves itself: keep the pointer-to-window offset
    from the button press constant while the pointer moves. Pure math so
    the GTK layer and the QA probe share one tested implementation.
    """
    return (
        int(win_x) + int(pointer_root_x) - int(grab_root_x),
        int(win_y) + int(pointer_root_y) - int(grab_root_y),
    )


def needs_manual_drag(is_override_redirect: bool, type_hint_is_dock: bool) -> bool:
    """Manual dragging is required when the window manager will not move the window."""
    return bool(is_override_redirect or type_hint_is_dock)


def _forced_state() -> Optional[bool]:
    """QA/test override: SOCKET_STREAM_SCREEN_SHARE=1|0 forces the probe result."""
    value = (os.environ.get("SOCKET_STREAM_SCREEN_SHARE") or "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return None


def _pipewire_screencast_active() -> Optional[bool]:
    """Return True/False when PipeWire can tell us, None when it cannot."""
    tool = shutil.which("pw-dump")
    if not tool:
        return None
    try:
        result = subprocess.run(
            [tool], capture_output=True, text=True, timeout=_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        nodes = json.loads(result.stdout)
    except (ValueError, TypeError):
        return None
    return _pipewire_share_state(nodes)


def _pipewire_share_state(nodes) -> Optional[bool]:
    """Inspect video-role metadata; ambiguous inventory cannot establish idle.

    This is a heuristic inventory, not a universal detector for every recorder.
    Generic camera capture names must not be confused with screen capture.
    """
    if not isinstance(nodes, list):
        return None
    ambiguous = False
    for node in nodes:
        if not isinstance(node, dict):
            ambiguous = True
            continue
        info = node.get("info") if isinstance(node.get("info"), dict) else {}
        props = info.get("props") if isinstance(info.get("props"), dict) else {}
        media_class = str(props.get("media.class", ""))
        if (media_class not in ("Video/Source", "Stream/Output/Video", "Stream/Input/Video")
                and str(props.get("media.type", "")).lower() != "video"):
            continue
        role = str(props.get("media.role", "")).lower()
        if role == "screen":
            return True
        haystack = " ".join(
            str(props.get(key, "")).lower()
            for key in ("node.name", "node.description", "application.name", "media.name")
        )
        if any(token in haystack for token in (
                "screencast", "screen-cast", "screen cast", "screenshare", "screen share")):
            return True
        if role != "camera":
            ambiguous = True
    return None if ambiguous else False


def default_probe() -> bool:
    """Best-effort screen-share detection.

    Returns True when a screencast is detected. Raises :class:`ProbeUnavailable`
    when no supported probe is installed, so callers can report
    ``checked=False`` instead of pretending the screen is clean.
    """
    forced = _forced_state()
    if forced is not None:
        return forced
    detected = _pipewire_screencast_active()
    if detected is None:
        raise ProbeUnavailable("screen-share state could not be determined from PipeWire")
    return detected


class ScreenShareWatcher:
    """Polls a probe and remembers the last result for the UI."""

    def __init__(self, probe: Optional[Callable[[], Optional[bool]]] = None, interval: float = 2.0):
        self._probe = probe if probe is not None else default_probe
        self.interval = float(interval)
        self._active = None
        self._checked = False
        self._detail = "not polled yet"

    def poll(self) -> Optional[bool]:
        try:
            observed = self._probe()
            if type(observed) is not bool:
                raise ProbeUnavailable("screen-share state is unknown")
            self._active = observed
            self._checked = True
            self._detail = "screencast detected" if self._active else "no screencast detected"
        except Exception as exc:  # noqa: BLE001 - a probe failure must never crash the UI
            self._active = None
            self._checked = False
            self._detail = f"probe unavailable: {type(exc).__name__}"
        return self._active

    def status(self) -> dict:
        return {"active": self._active, "checked": self._checked, "detail": self._detail,
                "state": "unknown" if not self._checked else ("active" if self._active else "idle")}
