"""Legitimate out-of-focus global shortcut registration for Linux.

SocketStream registers global shortcuts only through mechanisms the desktop
explicitly supports:

* **X11 (native):** an isolated helper process makes passive ``XGrabKey`` grabs
  for exactly the configured combinations. A grab another client already owns
  fails with ``BadAccess`` and is reported as a conflict instead of being
  stolen, so a reserved compositor binding is never taken over. CapsLock/NumLock
  variants are grabbed alongside the base combination.
* **Wayland:** the ``org.freedesktop.portal.GlobalShortcuts`` portal, when the
  compositor provides it. The compositor owns the binding and may show its own
  approval dialog. XWayland grabs only reach the compositor while an XWayland
  window is focused, so they are not offered as a global fallback on Wayland.

Nothing here captures audio or screen, starts an AI request, or bypasses an OS
permission prompt. The module is pure standard library and imports headless
(no GTK, no display), so it can be unit tested everywhere.
"""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from shortcuts import ACTION_LABELS, detect_platform

#: X11 modifier bits (X.h). ``meta`` maps to the physical Super key (Mod4).
X11_SHIFT_MASK = 1 << 0
X11_LOCK_MASK = 1 << 1
X11_CONTROL_MASK = 1 << 2
X11_MOD1_MASK = 1 << 3
X11_MOD2_MASK = 1 << 4
X11_MOD4_MASK = 1 << 6

#: keysym names for the named keys our accelerator grammar accepts.
X11_KEYSYM_NAMES = {
    "space": "space", "comma": "comma", "period": "period", "slash": "slash",
    "semicolon": "semicolon", "apostrophe": "apostrophe", "minus": "minus",
    "equals": "equal", "tab": "Tab", "enter": "Return", "escape": "Escape",
    "backspace": "BackSpace", "left": "Left", "right": "Right", "up": "Up",
    "down": "Down",
}


def x11_keysym_name(key):
    """Map an accelerator key token to its X keysym name."""
    if key in X11_KEYSYM_NAMES:
        return X11_KEYSYM_NAMES[key]
    if key.startswith("f") and key[1:].isdigit():
        return "F" + key[1:]
    return key


def x11_modifier_mask(accelerator):
    """Translate an Accelerator's modifiers into an X11 modifier mask."""
    mask = 0
    if accelerator.shift:
        mask |= X11_SHIFT_MASK
    if accelerator.ctrl:
        mask |= X11_CONTROL_MASK
    if accelerator.alt:
        mask |= X11_MOD1_MASK
    if accelerator.meta:
        mask |= X11_MOD4_MASK
    return mask


def x11_lock_variants(mask, numlock_mask=X11_MOD2_MASK):
    """Base grab mask plus the CapsLock/NumLock combinations."""
    return tuple(dict.fromkeys((
        mask,
        mask | X11_LOCK_MASK,
        mask | numlock_mask,
        mask | X11_LOCK_MASK | numlock_mask,
    )))


#: Portal trigger modifier names (org.freedesktop.portal.GlobalShortcuts).
PORTAL_MODIFIER_NAMES = (
    ("ctrl", "CTRL"), ("alt", "ALT"), ("shift", "SHIFT"), ("meta", "LOGO"),
)


def portal_trigger(accelerator):
    """Build a portal ``preferred_trigger`` from an accelerator.

    The key keeps its keysym name's own case (``comma``, ``Left``, ``Return``,
    ``F8``) instead of being upper-cased, and Meta maps to ``LOGO``. Upper-casing
    the whole display string produced invalid names such as ``COMMA``/``LEFT``
    and the wrong ``META`` modifier.
    """
    parts = [name for attribute, name in PORTAL_MODIFIER_NAMES
             if getattr(accelerator, attribute)]
    parts.append(x11_keysym_name(accelerator.key))
    return "+".join(parts)


class RegistrationResult:
    """One action's global registration outcome."""

    __slots__ = ("action", "accelerator", "ok", "reason")

    def __init__(self, action, accelerator, ok, reason=""):
        self.action = action
        self.accelerator = accelerator
        self.ok = bool(ok)
        self.reason = reason

    def __repr__(self):
        state = "ok" if self.ok else "unavailable"
        return f"RegistrationResult({self.action!r}, {self.accelerator!r}, {state}, {self.reason!r})"


class Debouncer:
    """Per-action rate limiter.

    A local GTK accelerator and a global grab can both fire for one key press
    (an X11 passive grab is global, including while the app is focused). The
    debouncer lets only the first dispatch for an action through inside the
    window, so one press never runs an action twice.
    """

    def __init__(self, window=0.120, clock=time.monotonic):
        self.window = float(window)
        self._clock = clock
        self._last = {}

    def allow(self, action):
        now = self._clock()
        previous = self._last.get(action)
        if previous is not None and (now - previous) < self.window:
            return False
        self._last[action] = now
        return True

    def reset(self, action=None):
        if action is None:
            self._last.clear()
        else:
            self._last.pop(action, None)


class NullBackend:
    """Reports that no global registration mechanism is available."""

    name = "unavailable"

    def __init__(self, reason="global shortcuts are unavailable in this session"):
        self.reason = reason

    def start(self, bindings, on_action, on_ready):
        on_ready([RegistrationResult(action, accelerator.display(), False, self.reason)
                  for action, accelerator in bindings])

    def stop(self):
        pass


class _Session:
    """One helper process plus the state shared with its reader/reaper threads."""

    __slots__ = ("proc", "on_action", "queue", "reader", "cancelled")

    def __init__(self):
        self.proc = None
        self.on_action = None
        self.queue = queue.Queue()
        self.reader = None
        self.cancelled = False


class _HelperBackend:
    """Spawns an isolated helper process and reads its JSON-lines protocol.

    ``start`` and ``stop`` never block the caller. ``start`` spawns the helper,
    a reader thread forwards ``activated`` lines, and a worker thread delivers
    the one ``summary`` line to ``on_ready`` when it arrives (or the timeout
    fires). ``stop`` closes the parent-owned stdin pipe so the helper sees EOF
    and releases its grab/portal session even if the parent later dies, then
    signals it as a backup; the process is reaped on a background thread.
    """

    name = "helper"
    helper_name = ""
    #: How long the worker waits for the helper's ``summary`` line before
    #: reporting it as unavailable. The X11 helper reports within milliseconds;
    #: the Wayland portal may first show the compositor's own approval dialog,
    #: so it overrides this.
    timeout = 8.0

    def __init__(self, *, python=None, helper_path=None, popen=None, timeout=None,
                 env=None):
        self._python = python or sys.executable
        self._helper_path = helper_path
        self._popen = popen or subprocess.Popen
        self._timeout = self.timeout if timeout is None else timeout
        self._env = env
        self._lock = threading.Lock()
        self._session = None

    def helper_path(self):
        return Path(self._helper_path) if self._helper_path else (
            Path(__file__).resolve().parent / self.helper_name)

    def command(self, payload):
        return [self._python, str(self.helper_path()), "--bindings", json.dumps(payload)]

    def payload(self, bindings):
        return {"bindings": [self._binding(action, accelerator)
                             for action, accelerator in bindings]}

    def _binding(self, action, accelerator):
        raise NotImplementedError

    def start(self, bindings, on_action, on_ready):
        """Spawn the helper and return immediately; ``on_ready(results)`` later."""
        self.stop()
        session = _Session()
        try:
            proc = self._popen(
                self.command(self.payload(bindings)), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                bufsize=1, env=self._env, start_new_session=True)
        except OSError as exc:
            on_ready([RegistrationResult(action, accelerator.display(), False,
                                         f"helper could not start: {exc}")
                      for action, accelerator in bindings])
            return
        session.proc = proc
        session.on_action = on_action
        with self._lock:
            self._session = session
        session.reader = threading.Thread(target=self._pump, args=(session,), daemon=True)
        session.reader.start()
        threading.Thread(target=self._await_summary,
                         args=(session, bindings, on_ready), daemon=True).start()

    def _await_summary(self, session, bindings, on_ready):
        try:
            summary = session.queue.get(timeout=self._timeout)
        except queue.Empty:
            summary = None
        if session.cancelled:
            return
        if not isinstance(summary, dict) or summary.get("type") != "summary":
            results = [RegistrationResult(action, accelerator.display(), False,
                                          "helper did not report readiness")
                       for action, accelerator in bindings]
        else:
            results = self._results_from_summary(summary, bindings)
        on_ready(results)

    def _results_from_summary(self, summary, bindings):
        registered = set(summary.get("registered") or [])
        granted = {}
        for item in summary.get("granted") or []:
            if isinstance(item, dict) and item.get("action"):
                granted[item["action"]] = item.get("trigger") or ""
        conflicts = {}
        for item in summary.get("conflicts") or []:
            if isinstance(item, dict):
                conflicts[item.get("action")] = item.get("reason") or "conflict"
        unavailable = summary.get("unavailable") or ""
        results = []
        for action, accelerator in bindings:
            if action in registered:
                # Report the trigger the desktop actually granted, not the one
                # requested: a compositor may remap it.
                reason = granted.get(action) or "registered"
                results.append(RegistrationResult(action, accelerator.display(), True, reason))
            elif action in conflicts:
                results.append(RegistrationResult(action, accelerator.display(), False,
                                                  conflicts[action]))
            elif unavailable:
                results.append(RegistrationResult(action, accelerator.display(), False, unavailable))
            else:
                results.append(RegistrationResult(action, accelerator.display(), False,
                                                  "not registered"))
        return results

    def _pump(self, session):
        proc = session.proc
        try:
            for line in proc.stdout or ():
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "summary":
                    session.queue.put(event)
                elif event.get("type") == "activated":
                    action = event.get("action")
                    if action and session.on_action is not None:
                        session.on_action(action)
        except Exception:  # noqa: BLE001 - a broken helper must not crash the UI
            pass
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass

    def stop(self):
        """Begin asynchronous teardown; never blocks the caller."""
        with self._lock:
            session = self._session
            self._session = None
        if session is None:
            return
        session.cancelled = True
        session.on_action = None
        proc = session.proc
        if proc is None:
            return
        # Closing stdin is the graceful path: the helper watches for EOF and
        # releases its grab/portal session even if the parent is SIGKILLed.
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
        except (OSError, ValueError):
            pass
        threading.Thread(target=self._reap, args=(proc,), daemon=True).start()

    @staticmethod
    def _reap(proc):
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                proc.wait(timeout=1)
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass


class X11GrabBackend(_HelperBackend):
    """X11/XWayland passive grabs through the isolated ctypes helper."""

    name = "x11-grab"
    helper_name = "global_shortcuts_helper.py"

    def _binding(self, action, accelerator):
        return {"action": action, "keysym": x11_keysym_name(accelerator.key),
                "modifiers": x11_modifier_mask(accelerator)}


class PortalBackend(_HelperBackend):
    """Wayland global shortcuts through the GlobalShortcuts portal helper."""

    name = "wayland-portal"
    helper_name = "global_shortcuts_portal.py"
    #: The portal helper emits its summary only after the compositor finishes its
    #: own approval flow, so wait past the helper's own response timeout.
    timeout = 35.0

    def _binding(self, action, accelerator):
        return {"action": action, "description": ACTION_LABELS.get(action, action),
                "trigger": portal_trigger(accelerator)}


def backend_for_platform(platform):
    """Choose the honest backend for a detected session type."""
    if platform == "x11":
        return X11GrabBackend()
    if platform == "wayland":
        return PortalBackend()
    return NullBackend("no X11 or Wayland session is available")


class GlobalShortcutService:
    """Owns one global backend and keeps it in sync with the shortcut map.

    ``refresh`` and ``stop`` return immediately: registration runs on the
    backend's worker thread and the result is delivered through ``on_update``
    (which the GTK controller marshals onto the main loop). A generation token
    makes a stale completion — after a Save, a disable or an exit — unable to
    become current or dispatch an action.
    """

    def __init__(self, dispatch, *, platform=None, backend=None, backend_factory=None,
                 on_update=None):
        self._dispatch = dispatch
        self.platform = platform or detect_platform()
        self._backend = backend
        self._backend_factory = backend_factory or backend_for_platform
        self._on_update = on_update
        self._results = []
        self._active = False
        self._suspended = False
        self._detail = "Global shortcuts have not been started."
        self._generation = 0
        self._lock = threading.Lock()

    @property
    def backend_name(self):
        return self._backend.name if self._backend is not None else "none"

    def _ensure_backend(self):
        if self._backend is None:
            self._backend = self._backend_factory(self.platform)
        return self._backend

    def refresh(self, shortcut_map, enabled=True):
        """(Re)register every bound action, or release everything if disabled.

        Returns immediately. The visible status becomes "Registering…" and the
        final status arrives through ``on_update``.
        """
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._suspended = False
        backend = self._ensure_backend()
        try:
            backend.stop()
        except Exception:  # noqa: BLE001 - cleanup must never raise
            pass
        if not enabled:
            self._results = []
            self._active = False
            self._detail = "Global shortcuts are disabled in Settings."
            self._notify()
            return self._results
        bindings = [(action, shortcut_map.accelerator_for(action))
                    for action in shortcut_map.actions()]
        if not bindings:
            self._results = []
            self._active = False
            self._detail = "No shortcuts are bound."
            self._notify()
            return self._results
        self._results = []
        self._active = False
        self._detail = f"Registering {len(bindings)} global shortcuts…"
        self._notify()
        try:
            backend.start(bindings, lambda action: self._on_action(action, generation),
                          lambda results: self._on_ready(generation, results))
        except Exception as exc:  # noqa: BLE001 - report instead of crashing
            self._on_ready(generation,
                           [RegistrationResult(action, accelerator.display(), False,
                                               f"registration failed: {exc}")
                            for action, accelerator in bindings])
        return self._results

    def _on_ready(self, generation, results):
        """Apply a registration result iff it is still the current generation."""
        with self._lock:
            if generation != self._generation:
                return
            self._results = list(results)
            self._active = True
            self._detail = self._compose_status()
        self._notify()

    def stop(self):
        """Invalidate any in-flight registration and release the backend."""
        with self._lock:
            self._generation += 1
            self._active = False
            self._suspended = False
        if self._backend is not None:
            try:
                self._backend.stop()
            except Exception:  # noqa: BLE001
                pass
        self._notify()

    def suspend(self):
        """Release the grabs temporarily, e.g. while recording a new key.

        An X11 passive grab swallows the key press, so a grabbed combination
        could never be recorded. The generation token makes any late grant from
        the released helper unable to become current.
        """
        self.stop()
        with self._lock:
            self._suspended = True
            self._detail = "Global shortcuts paused while recording a new key."
        self._notify()

    def registrations(self):
        return list(self._results)

    def status_text(self):
        return self._detail

    def _on_action(self, action, generation=None):
        """Dispatch one activation, ignoring a stale generation.

        A grant that arrives after a Save/disable/exit must never trigger an
        action, so the generation captured when registration started is checked
        before dispatching.
        """
        if generation is not None:
            with self._lock:
                if generation != self._generation:
                    return
        if self._dispatch is not None:
            self._dispatch(action)

    def _notify(self):
        if self._on_update is not None:
            try:
                self._on_update()
            except Exception:  # noqa: BLE001 - a status callback must never raise
                pass

    def _compose_status(self):
        registered = [r for r in self._results if r.ok]
        unavailable = [r for r in self._results if not r.ok]
        name = self.backend_name
        if name == "x11-grab":
            text = (f"Global shortcuts active (X11 passive grabs): "
                    f"{len(registered)} of {len(self._results)} registered")
            if unavailable:
                text += (f"; unavailable: {', '.join(r.action for r in unavailable[:5])} "
                         "(already used by another app or the desktop)")
            text += ". Works while other apps are focused; conflicts are never stolen."
            return text
        if name == "wayland-portal":
            if registered:
                return (f"Global shortcuts via the desktop portal: {len(registered)} bound. "
                        "The compositor owns these bindings and may show its own dialog.")
            reason = unavailable[0].reason if unavailable else "the portal bound no shortcut"
            return (f"Native Wayland global shortcuts unavailable: {reason}. "
                    "XWayland grabs only work while an XWayland window is focused, so they "
                    "are not used as a fallback. In-app shortcuts still work while a "
                    "SocketStream window is focused.")
        if registered:
            # A backend that is neither the X11 grab helper nor the Wayland
            # portal but still reports successes: describe it by its own name
            # rather than claiming X11 passive grabs or the compositor portal.
            # An unknown mechanism is never presented as one of those two.
            text = (f"Global shortcuts active via {name}: "
                    f"{len(registered)} of {len(self._results)} registered")
            if unavailable:
                text += (f"; unavailable: {', '.join(r.action for r in unavailable[:5])} "
                         f"({unavailable[0].reason})")
            return text + "."
        reason = unavailable[0].reason if unavailable else "this session type is not supported"
        return (f"Global shortcuts unavailable: {reason}. "
                "In-app shortcuts work while a SocketStream window is focused.")
