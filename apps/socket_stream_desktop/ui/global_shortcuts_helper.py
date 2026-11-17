#!/usr/bin/env python3
"""Isolated X11 passive-grab helper for SocketStream global shortcuts.

This runs in its own process so ``ctypes``/libX11 never touches the GTK main
loop's X connection. It reads a JSON binding list, makes ``XGrabKey`` passive
grabs for exactly those combinations (plus the CapsLock/NumLock modifier
variants so the shortcut keeps working with those locks on), and prints one
JSON event per line:

* one ``summary`` line first, listing which actions registered and which
  conflicted;
* then ``activated`` lines whenever a grabbed key is pressed.

A grab that another client already owns fails with ``BadAccess`` and is
reported as a conflict; it is never stolen. A reserved compositor binding is
therefore left untouched. No audio/screen capture, no AI request and no OS
permission bypass happens here.

Run standalone for a self-check::

    python3 global_shortcuts_helper.py --bindings '{"bindings": []}'
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
import select
import signal
import stat
import sys

# X11 protocol constants (X.h / keysymdef.h).
KEY_PRESS = 2
SHIFT_MASK = 1 << 0
LOCK_MASK = 1 << 1
CONTROL_MASK = 1 << 2
MOD1_MASK = 1 << 3
MOD2_MASK = 1 << 4
MOD4_MASK = 1 << 6
BAD_ACCESS = 10
GRAB_KEY_REQUEST = 33
GRAB_MODE_ASYNC = 1

#: keysym names for the named keys our accelerator grammar accepts.
KEYSYM_NAMES = {
    "space": "space", "comma": "comma", "period": "period", "slash": "slash",
    "semicolon": "semicolon", "apostrophe": "apostrophe", "minus": "minus",
    "equals": "equal", "tab": "Tab", "enter": "Return", "escape": "Escape",
    "backspace": "BackSpace", "left": "Left", "right": "Right", "up": "Up",
    "down": "Down",
}


class XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint),
        ("keycode", ctypes.c_uint),
        ("same_screen", ctypes.c_int),
    ]


class XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


class XModifierKeymap(ctypes.Structure):
    _fields_ = [
        ("max_keypermod", ctypes.c_int),
        ("modifiermap", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def keysym_name(key):
    """Map an accelerator key token to its X keysym name."""
    if key in KEYSYM_NAMES:
        return KEYSYM_NAMES[key]
    if key.startswith("f") and key[1:].isdigit():
        return "F" + key[1:]
    return key


def lock_variants(mask, numlock_mask):
    """Return the base grab mask plus CapsLock/NumLock combinations."""
    return tuple(dict.fromkeys((
        mask,
        mask | LOCK_MASK,
        mask | numlock_mask,
        mask | LOCK_MASK | numlock_mask,
    )))


def parent_pipe_fd(fd=0):
    """Return ``fd`` when it is the parent-owned pipe, else ``None``.

    The parent spawns this helper with ``stdin=subprocess.PIPE``. When the
    parent exits — normally or by ``SIGKILL`` — that pipe closes and ``select``
    reports EOF, so the helper releases its grabs instead of lingering with a
    stale global grab. A terminal or ``/dev/null`` stdin is not a pipe and is
    ignored, so a standalone self-check still runs.
    """
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return None
    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
        return fd
    return None


def stdin_closed(fd):
    """True when the parent pipe reached EOF (or errored)."""
    try:
        return os.read(fd, 1) == b""
    except OSError:
        return True


def pump_events(lib, display, connection, watch_fd, running, keymap, lock_bit):
    """Forward grabbed key presses until stopped or the parent pipe closes."""
    while running["go"]:
        readers = [connection]
        if watch_fd is not None:
            readers.append(watch_fd)
        try:
            ready, _, _ = select.select(readers, [], [], 0.5)
        except (OSError, ValueError):
            break
        if watch_fd is not None and watch_fd in ready and stdin_closed(watch_fd):
            break
        if not ready:
            continue
        while lib.XPending(display):
            buffer = ctypes.create_string_buffer(192)
            lib.XNextEvent(display, ctypes.cast(buffer, ctypes.c_void_p))
            event = ctypes.cast(buffer, ctypes.POINTER(XKeyEvent)).contents
            if event.type != KEY_PRESS:
                continue
            state = event.state & ~(LOCK_MASK | lock_bit)
            action = keymap.get((event.keycode, state))
            if action:
                emit({"type": "activated", "action": action})


def load_x11():
    """Load libX11 and declare every signature we use."""
    library = ctypes.util.find_library("X11") or "libX11.so.6"
    lib = ctypes.CDLL(library)
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XStringToKeysym.restype = ctypes.c_ulong
    lib.XStringToKeysym.argtypes = [ctypes.c_char_p]
    lib.XKeysymToKeycode.restype = ctypes.c_ubyte
    lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XGrabKey.restype = ctypes.c_int
    lib.XGrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint,
                             ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.XUngrabKey.restype = ctypes.c_int
    lib.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
    lib.XSync.restype = ctypes.c_int
    lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.XPending.restype = ctypes.c_int
    lib.XPending.argtypes = [ctypes.c_void_p]
    lib.XNextEvent.restype = ctypes.c_int
    lib.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.XConnectionNumber.restype = ctypes.c_int
    lib.XConnectionNumber.argtypes = [ctypes.c_void_p]
    lib.XCloseDisplay.restype = ctypes.c_int
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XGetModifierMapping.restype = ctypes.POINTER(XModifierKeymap)
    lib.XGetModifierMapping.argtypes = [ctypes.c_void_p]
    lib.XFreeModifiermap.restype = ctypes.c_int
    lib.XFreeModifiermap.argtypes = [ctypes.c_void_p]
    return lib


def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def numlock_mask(lib, display):
    """Best-effort modifier bit used by NumLock; ``MOD2_MASK`` when unknown."""
    try:
        keycode = lib.XKeysymToKeycode(display, lib.XStringToKeysym(b"Num_Lock"))
        if not keycode:
            return MOD2_MASK
        mapping = lib.XGetModifierMapping(display)
        if not mapping:
            return MOD2_MASK
        try:
            entry = mapping.contents
            width = entry.max_keypermod
            for mod in range(8):
                for slot in range(width):
                    if entry.modifiermap[mod * width + slot] == keycode:
                        return 1 << mod
        finally:
            lib.XFreeModifiermap(mapping)
    except Exception:  # noqa: BLE001 - a missing lock bit is not fatal
        pass
    return MOD2_MASK


def run(bindings):
    try:
        lib = load_x11()
    except OSError as exc:
        emit({"type": "summary", "backend": "x11-grab", "registered": [],
              "conflicts": [], "unavailable": f"libX11 unavailable: {exc}"})
        return 0
    display = lib.XOpenDisplay(None)
    if not display:
        emit({"type": "summary", "backend": "x11-grab", "registered": [],
              "conflicts": [], "unavailable": "no X display (DISPLAY is unset or unreachable)"})
        return 0
    root = lib.XDefaultRootWindow(display)
    lock_bit = numlock_mask(lib, display)

    error_state = {"seen": False}

    def on_error(_display, event_pointer):
        event = event_pointer.contents
        if event.error_code == BAD_ACCESS and event.request_code == GRAB_KEY_REQUEST:
            error_state["seen"] = True
        return 0

    handler = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                               ctypes.POINTER(XErrorEvent))(on_error)
    lib.XSetErrorHandler.argtypes = [ctypes.c_void_p]
    lib.XSetErrorHandler.restype = ctypes.c_void_p
    lib.XSetErrorHandler(ctypes.cast(handler, ctypes.c_void_p))

    registered, conflicts, grabs, keymap = [], [], [], {}
    for binding in bindings:
        action = str(binding.get("action", ""))
        keysym_name_value = str(binding.get("keysym", ""))
        mask = int(binding.get("modifiers", 0))
        keysym = lib.XStringToKeysym(keysym_name_value.encode("utf-8"))
        keycode = lib.XKeysymToKeycode(display, keysym) if keysym else 0
        if not keycode:
            conflicts.append({"action": action, "reason": f"unknown key '{keysym_name_value}'"})
            continue
        error_state["seen"] = False
        variants = lock_variants(mask, lock_bit)
        for variant in variants:
            lib.XGrabKey(display, keycode, variant, root, 0,
                         GRAB_MODE_ASYNC, GRAB_MODE_ASYNC)
        lib.XSync(display, 0)
        if error_state["seen"]:
            for variant in variants:
                lib.XUngrabKey(display, keycode, variant, root)
            lib.XSync(display, 0)
            conflicts.append({"action": action,
                              "reason": "already grabbed by another client (reserved binding)"})
            continue
        registered.append(action)
        grabs.append((keycode, mask))
        keymap[(keycode, mask)] = action

    emit({"type": "summary", "backend": "x11-grab", "registered": registered,
          "conflicts": conflicts, "unavailable": ""})
    if not registered:
        lib.XCloseDisplay(display)
        return 0

    running = {"go": True}

    def stop(*_args):
        running["go"] = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    watch_fd = parent_pipe_fd()
    connection = lib.XConnectionNumber(display)
    try:
        pump_events(lib, display, connection, watch_fd, running, keymap, lock_bit)
    finally:
        for keycode, mask in grabs:
            for variant in lock_variants(mask, lock_bit):
                lib.XUngrabKey(display, keycode, variant, root)
        lib.XSync(display, 0)
        lib.XCloseDisplay(display)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindings", required=True,
                        help="JSON object with a 'bindings' array")
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.bindings)
        bindings = payload["bindings"]
        if not isinstance(bindings, list):
            raise ValueError("bindings must be a list")
    except (ValueError, KeyError, TypeError) as exc:
        emit({"type": "summary", "backend": "x11-grab", "registered": [],
              "conflicts": [], "unavailable": f"invalid binding payload: {exc}"})
        return 2
    return run(bindings)


if __name__ == "__main__":
    raise SystemExit(main())
