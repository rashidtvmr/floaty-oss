#!/usr/bin/env python3
"""Isolated ``org.freedesktop.portal.GlobalShortcuts`` helper for native Wayland.

Best-effort global registration on Wayland: the compositor owns the binding and
may show its own approval dialog. The helper prints the same JSON-lines protocol
as the X11 helper (one ``summary`` line then ``activated`` lines). If the portal
or ``python3-dbus`` is unavailable it reports an ``unavailable`` summary instead
of pretending global shortcuts work.

No capture, no AI request and no permission bypass happens here. The compositor
decides which shortcuts are granted; a refused or reserved binding is reported,
never forced.

Run standalone for a self-check::

    python3 global_shortcuts_portal.py --bindings '{"bindings": []}'
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import sys
import uuid

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
GLOBAL_SHORTCUTS = "org.freedesktop.portal.GlobalShortcuts"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"

#: The portal may take a while to show its own dialog; give it a bounded wait.
RESPONSE_TIMEOUT_SECONDS = 30


def request_path(sender, token):
    clean = sender.lstrip(":").replace(".", "_")
    if not clean.replace("_", "").isalnum() or not token.isalnum():
        raise ValueError("Invalid D-Bus request path")
    return f"/org/freedesktop/portal/desktop/request/{clean}/{token}"


def emit(payload):
    try:
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, ValueError, OSError):
        # The parent may already be gone (crash); emitting must never crash.
        pass


def parent_pipe_fd(fd=0):
    """Return ``fd`` when it is the parent-owned pipe, else ``None``.

    The parent spawns this helper with ``stdin=subprocess.PIPE``. A terminal or
    ``/dev/null`` stdin is not a pipe and is ignored, so a standalone
    self-check still runs.
    """
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return None
    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
        return fd
    return None


def watch_parent(controller, GLib, fd=0):
    """Quit (and close the portal session) when the parent closes our pipe.

    A normal Stop closes the pipe, and a parent crash (even ``SIGKILL``) closes
    it too, so the helper aborts its portal session instead of holding a stale
    global binding. Returns the GLib source id, or ``None`` when ``fd`` is not
    the parent pipe.
    """
    if parent_pipe_fd(fd) is None:
        return None
    channel = GLib.IOChannel.unix_new(fd)
    try:
        channel.set_flags(channel.get_flags() | GLib.IOFlags.NONBLOCK)
    except Exception:  # noqa: BLE001 - nonblocking is a nicety, not required
        pass
    condition = GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR

    def on_stdin(_source, ready):
        if ready & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            controller.finish()
            return False
        try:
            if os.read(fd, 1) == b"":
                controller.finish()
                return False
        except OSError:
            controller.finish()
            return False
        return True

    return GLib.io_add_watch(channel, GLib.PRIORITY_DEFAULT, condition, on_stdin)


def unavailable(reason):
    emit({"type": "summary", "backend": "wayland-portal", "registered": [],
          "conflicts": [], "unavailable": reason})


class PortalShortcuts:
    def __init__(self, bindings, dbus, GLib):
        self.bindings = bindings
        self.dbus = dbus
        self.GLib = GLib
        self.loop = GLib.MainLoop()
        self.bus = None
        self.portal = None
        self.session = None
        self.registered = []
        self.granted = []
        self.conflicts = []
        self.unavailable = ""
        self.finished = False
        self.reported = False
        self._timeout_id = None
        self._stdin_watch = None

    # -- request plumbing -------------------------------------------------
    def request(self, method, args, options, on_response):
        token = "cl" + uuid.uuid4().hex
        path = request_path(self.bus.get_unique_name(), token)

        def response_handler(code, results):
            if int(code) != 0:
                self.fail(f"{method} was denied or cancelled (code {code})")
                return
            try:
                on_response(results)
            except Exception as error:  # noqa: BLE001 - report, never crash
                self.fail(f"{method} response invalid: {error}")

        self.bus.add_signal_receiver(
            response_handler, dbus_interface=REQUEST, signal_name="Response", path=path)
        options = dict(options)
        options["handle_token"] = self.dbus.String(token)

        def failed(error):
            self.fail(f"{method} call failed: {error}")

        getattr(self.portal, method)(
            *args, self.dbus.Dictionary(options, signature="sv"),
            reply_handler=lambda _handle: None, error_handler=failed)

    def fail(self, reason):
        if not self.unavailable:
            self.unavailable = reason
        self.finish()

    def finish(self):
        if self.finished:
            return
        self.finished = True
        if self.loop.is_running():
            self.loop.quit()

    # -- portal flow ------------------------------------------------------
    def on_activated(self, _session, shortcut_id, _timestamp, _options):
        emit({"type": "activated", "action": str(shortcut_id)})

    def start(self):
        self.bus = self.dbus.SessionBus()
        self.portal = self.dbus.Interface(
            self.bus.get_object(PORTAL_BUS, PORTAL_PATH), GLOBAL_SHORTCUTS)
        self.bus.add_signal_receiver(
            self.on_activated, dbus_interface=GLOBAL_SHORTCUTS, signal_name="Activated")
        options = {"session_handle_token": self.dbus.String("cl" + uuid.uuid4().hex)}
        self.request("CreateSession", (), options, self.on_session_created)
        # Abort the portal session if the parent closes our stdin pipe (Stop, or
        # a crash that leaves no chance to send SIGTERM).
        self._stdin_watch = watch_parent(self, self.GLib)
        self._timeout_id = self.GLib.timeout_add_seconds(
            RESPONSE_TIMEOUT_SECONDS,
            lambda: (self.fail("the portal did not respond in time"), False)[1])
        self.loop.run()
        self.close()
        self.report()

    def on_session_created(self, results):
        self.session = str(results["session_handle"])
        shortcuts = []
        for binding in self.bindings:
            action = str(binding.get("action", ""))
            shortcut = {
                "description": self.dbus.String(str(binding.get("description", action))),
                "preferred_trigger": self.dbus.String(str(binding.get("trigger", ""))),
            }
            shortcuts.append((self.dbus.String(action),
                              self.dbus.Dictionary(shortcut, signature="sv")))
        self.request("BindShortcuts",
                     (self.dbus.ObjectPath(self.session), shortcuts, ""),
                     {}, self.on_shortcuts_bound)

    def on_shortcuts_bound(self, results):
        bound = []
        granted = []
        for entry in results.get("shortcuts") or []:
            try:
                action = str(entry[0])
            except (IndexError, TypeError):
                continue
            bound.append(action)
            # Report the trigger the compositor actually granted, not the one we
            # requested: a desktop may remap it.
            trigger = ""
            try:
                trigger = str(entry[1].get("trigger_description", "") or "")
            except (IndexError, TypeError, AttributeError):
                trigger = ""
            granted.append({"action": action, "trigger": trigger})
        self.registered = bound
        self.granted = granted
        requested = [str(b.get("action", "")) for b in self.bindings]
        self.conflicts = [{"action": action,
                           "reason": "the compositor did not grant this binding"}
                          for action in requested if action not in bound]
        # The parent reads the summary synchronously to learn readiness, so emit
        # it as soon as the bind completes — not after the loop exits (which only
        # happens on SIGTERM, failure or timeout). The session then stays open and
        # keeps listening for Activated signals.
        if self._timeout_id is not None:
            self.GLib.source_remove(self._timeout_id)
            self._timeout_id = None
        self.report()

    def close(self):
        if self.session:
            try:
                session = self.dbus.Interface(
                    self.bus.get_object(PORTAL_BUS, self.session), SESSION)
                session.Close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass

    def report(self):
        if self.reported:
            return
        self.reported = True
        emit({"type": "summary", "backend": "wayland-portal",
              "registered": self.registered, "granted": self.granted,
              "conflicts": self.conflicts, "unavailable": self.unavailable})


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
        unavailable(f"invalid binding payload: {exc}")
        return 2
    if not bindings:
        unavailable("no shortcuts were requested")
        return 0
    try:
        import dbus
        import dbus.mainloop.glib
        from gi.repository import GLib
    except Exception as exc:  # noqa: BLE001 - optional dependency
        unavailable(f"portal dependencies unavailable: {exc}")
        return 0
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    controller = PortalShortcuts(bindings, dbus, GLib)
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(controller.finish))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(controller.finish))
    try:
        controller.start()
    except Exception as exc:  # noqa: BLE001 - report, never crash the parent
        unavailable(f"portal registration failed: {exc}")
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
