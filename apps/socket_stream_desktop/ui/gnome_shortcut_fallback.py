"""Opt-in GNOME Settings custom-shortcut fallback for global hotkeys.

The XDG GlobalShortcuts portal stays the primary out-of-focus route. When it
cannot route (missing portal, denied consent, conflicted binding), a user may
define an explicit custom shortcut in GNOME Settings whose command sends one
line to this app's private, same-user socket. Each desktop-defined shortcut
therefore produces exactly one authenticated command, marshalled onto GTK's
main context through ``GLib.idle_add`` and handed to the same dispatch entry
the portal uses.

This module never grabs or reads keystrokes and never writes GNOME settings:
bindings exist only in the user's own GNOME Settings and are undone there. The
listener authenticates callers with ``SO_PEERCRED`` (same uid only), accepts
exactly one command per connection, dispatches only the portal's action
allowlist (no pin, capture-authorization, start/stop or quit actions), and
presents no window, so focus never switches.
"""
from __future__ import annotations

import os
import socket
import struct
import sys
import tempfile
import threading


SOCKET_NAME = "socketstream-gnome-shortcut.sock"

#: Actions the GlobalShortcuts portal registers; the fallback serves the same
#: set and nothing else, so a desktop binding can never reach pin toggles,
#: capture authorization, session control or quit.
FALLBACK_ACTIONS = (
    "capture_screen",
    "scroll_answer_top",
    "scroll_answer_bottom",
    "scroll_answer_up",
    "scroll_answer_down",
)

_MAX_LINE = 128
_ACCEPT_TIMEOUT = 0.25
_RECV_TIMEOUT = 2.0


def default_socket_path():
    """Private per-user endpoint inside the 0700 XDG runtime directory."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return os.path.join(runtime, SOCKET_NAME)


def peer_uid(conn):
    """Same-user authentication: peer credentials of an AF_UNIX connection."""
    try:
        size = struct.calcsize("3i")
        data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
    except OSError:
        return None
    _pid, uid, _gid = struct.unpack("3i", data)
    return uid


class GnomeShortcutFallback:
    """Serve one authenticated same-user command per desktop-defined shortcut.

    The desktop owns the key binding (GNOME Settings custom shortcut) and runs
    a one-line command; this listener never observes keystrokes. Every accepted
    connection carries exactly one action name, is checked against the peer uid
    and the allowlist, and is queued with ``GLib.idle_add`` so the action runs
    on the main thread through the existing portal dispatch entry. While the
    GlobalShortcuts portal owns the bindings this endpoint stays closed, so
    the two routes are mutually exclusive.
    """

    def __init__(self, GLib, on_activate, on_status, actions=FALLBACK_ACTIONS,
                 socket_path=None, peer_uid_func=None):
        self._GLib = GLib
        self._on_activate = on_activate
        self._on_status = on_status
        self._actions = tuple(actions)
        self._socket_path = socket_path or default_socket_path()
        self._peer_uid = peer_uid_func or peer_uid
        self._listener = None
        self._thread = None
        self._stopping = True
        self._portal_active = False

    @property
    def socket_path(self):
        return self._socket_path

    @property
    def running(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self):
        """Bind the private socket and listen. Idempotent.

        Refuses to listen while the GlobalShortcuts portal is active, so the
        desktop-defined route and the portal can never both dispatch.
        """
        if self._portal_active:
            self._status("GNOME custom shortcut fallback idle: "
                         "GlobalShortcuts portal owns the bindings.")
            return False
        if self.running:
            return True
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._clear_stale_socket()
            listener.bind(self._socket_path)
            os.chmod(self._socket_path, 0o600)
            listener.listen(4)
            listener.settimeout(_ACCEPT_TIMEOUT)
        except OSError as exc:
            listener.close()
            self._status(f"GNOME custom shortcut fallback unavailable: {exc}")
            return False
        self._listener = listener
        self._stopping = False
        self._thread = threading.Thread(
            target=self._serve, args=(listener,),
            name="ss-gnome-shortcut", daemon=True)
        self._thread.start()
        self._status(self.guide())
        return True

    def stop(self):
        """Close the endpoint and drop any not-yet-dispatched command."""
        self._stopping = True
        thread, self._thread = self._thread, None
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        try:
            if os.path.exists(self._socket_path):
                os.unlink(self._socket_path)
        except OSError:
            pass

    def set_portal_active(self, active):
        """Mutual exclusion with the portal route."""
        active = bool(active)
        self._portal_active = active
        if active and not self._stopping:
            self.stop()
            self._status("GNOME custom shortcut fallback stopped: "
                         "GlobalShortcuts portal is active.")

    def guide(self):
        """How to enable the fallback in GNOME Settings, and how to undo it."""
        lines = [
            "GNOME custom shortcut fallback (opt-in): the GlobalShortcuts "
            "portal is not routing, so add your own desktop bindings.",
            "Enable: GNOME Settings → Keyboard → Custom Shortcuts → Add. "
            "One press sends exactly one command; SocketStream never takes "
            "focus and never writes these bindings.",
        ]
        for action in self._actions:
            lines.append(
                f"  {sys.executable} "
                f"{os.path.abspath(__file__)} --socket {self._socket_path} "
                f"{action}")
        lines.append(
            "Undo: delete those entries in GNOME Settings → Keyboard → "
            "Custom Shortcuts; SocketStream only stops listening.")
        return "\n".join(lines)

    # -- internals -------------------------------------------------------

    def _clear_stale_socket(self):
        """Unlink a dead socket; never steal a live endpoint."""
        if not os.path.exists(self._socket_path):
            return
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(self._socket_path)
        except OSError:
            try:
                os.unlink(self._socket_path)
            except FileNotFoundError:
                pass
        else:
            raise OSError("GNOME shortcut endpoint already served by "
                          "another SocketStream instance")
        finally:
            probe.close()

    def _serve(self, listener):
        while not self._stopping:
            try:
                conn, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(_RECV_TIMEOUT)
                try:
                    payload = conn.recv(_MAX_LINE)
                except OSError:
                    payload = b""
                reply = self._reply(conn, payload)
                try:
                    conn.sendall(reply)
                except OSError:
                    pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _reply(self, conn, payload):
        """Authorize one command; schedule at most one main-thread dispatch."""
        if self._stopping:
            return b"err stopping\n"
        if self._portal_active:
            return b"err portal-active\n"
        uid = self._peer_uid(conn)
        if uid is None or uid != os.getuid():
            return b"err denied\n"
        text = payload.decode("utf-8", "replace")
        lines = text.splitlines()
        # Exactly one command per connection: a second line in the same
        # desktop command is ignored, never queued.
        command = lines[0].strip() if lines else ""
        if command not in self._actions:
            return b"err unknown-action\n"
        self._GLib.idle_add(self._dispatch, command)
        return b"ok\n"

    def _dispatch(self, action):
        """Main-thread dispatch through the portal's activation callback."""
        if self._stopping or self._portal_active:
            return self._GLib.SOURCE_REMOVE
        try:
            self._on_activate(action)
        except Exception as exc:  # noqa: BLE001 - a shortcut must not crash GTK
            self._status(f"GNOME custom shortcut '{action}' failed: {exc}")
        return self._GLib.SOURCE_REMOVE

    def _status(self, text):
        self._GLib.idle_add(self._on_status, text)


def send_command(action, socket_path=None, timeout=2.0):
    """Client half used by the user's GNOME custom shortcut command line."""
    path = socket_path or default_socket_path()
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    try:
        conn.connect(path)
        conn.sendall(action.encode("utf-8") + b"\n")
        return conn.recv(64).decode("utf-8", "replace").strip()
    finally:
        conn.close()


def main(argv=None):
    parser = argparse_parser()
    args = parser.parse_args(argv)
    try:
        reply = send_command(args.action, args.socket)
    except OSError as exc:
        print(f"SocketStream shortcut endpoint unavailable: {exc}",
              file=sys.stderr)
        return 1
    print(reply)
    return 0 if reply == "ok" else 1


def argparse_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description="Send one SocketStream shortcut command to the running app.")
    parser.add_argument("--socket", default=None,
                        help="Override the AF_UNIX endpoint path.")
    parser.add_argument("action", help="Action name, e.g. capture_screen.")
    return parser


if __name__ == "__main__":
    raise SystemExit(main())
