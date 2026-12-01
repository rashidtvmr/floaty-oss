"""Consent-based XDG GlobalShortcuts bridge for Linux/Wayland.

This module owns only portal registration. GTK remains owner of action dispatch;
all portal callbacks are marshalled onto GTK's main context by Gio.
"""
from __future__ import annotations

from dataclasses import dataclass


PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_IFACE = "org.freedesktop.portal.GlobalShortcuts"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.GlobalShortcuts.Session"


@dataclass(frozen=True)
class GlobalShortcut:
    action: str
    trigger: str
    description: str


DEFAULT_GLOBAL_SHORTCUTS = (
    GlobalShortcut("capture_screen", "<Control><Alt>C", "Capture screen"),
    GlobalShortcut("scroll_answer_top", "<Control><Alt>Home", "Scroll answer to top"),
    GlobalShortcut("scroll_answer_bottom", "<Control><Alt>End", "Scroll answer to bottom"),
    GlobalShortcut("scroll_answer_up", "<Control><Alt>Page_Up", "Scroll answer up"),
    GlobalShortcut("scroll_answer_down", "<Control><Alt>Page_Down", "Scroll answer down"),
)


class GlobalShortcutsPortal:
    """Small async portal client; no fallback grabs or permission bypasses."""

    def __init__(self, GLib, Gio, on_activate, on_status):
        self._GLib, self._Gio = GLib, Gio
        self._on_activate, self._on_status = on_activate, on_status
        self._bus = None
        self._session = None
        self._request_subscriptions = []
        self._closed = False

    def start(self):
        try:
            self._bus = self._Gio.bus_get_sync(self._Gio.BusType.SESSION, None)
            result = self._bus.call_sync(
                PORTAL_BUS, PORTAL_PATH, PORTAL_IFACE, "CreateSession",
                self._GLib.Variant("(a{sv})", ({"session_handle_token": self._token()},)),
                None, self._Gio.DBusCallFlags.NONE, 5000, None)
            self._watch_request(result.unpack()[0], self._created)
        except Exception as exc:  # portal absence is a truthful, non-fatal state
            self._status(f"Global shortcuts unavailable: {exc}")

    def _token(self):
        import secrets
        return "socketstream_" + secrets.token_hex(8)

    def _watch_request(self, path, callback):
        sub = self._bus.signal_subscribe(
            PORTAL_BUS, REQUEST_IFACE, "Response", path, None,
            self._Gio.DBusSignalFlags.NONE,
            lambda *_args: callback(*_args),
        )
        self._request_subscriptions.append(sub)

    def _created(self, _connection, _sender, path, _iface, _signal, params):
        code, values = params.unpack()
        if code != 0:
            self._status("Global shortcut consent denied")
            return
        self._session = values.get("session_handle")
        if not self._session:
            self._status("Global shortcut portal returned no session")
            return
        self._bus.signal_subscribe(
            PORTAL_BUS, SESSION_IFACE, "Activated", self._session, None,
            self._Gio.DBusSignalFlags.NONE, self._activated,
        )
        shortcuts = [(item.action, {"description": item.description,
                                     "preferred_trigger": item.trigger})
                     for item in DEFAULT_GLOBAL_SHORTCUTS]
        try:
            result = self._bus.call_sync(
                PORTAL_BUS, PORTAL_PATH, PORTAL_IFACE, "BindShortcuts",
                self._GLib.Variant("(oa(sa{sv})s)",
                                   (self._session, shortcuts, "")),
                None, self._Gio.DBusCallFlags.NONE, 5000, None)
            self._watch_request(result.unpack()[0], self._bound)
        except Exception as exc:
            self._status(f"Global shortcut registration failed: {exc}")

    def _bound(self, _connection, _sender, _path, _iface, _signal, params):
        code, values = params.unpack()
        if code != 0:
            self._status("Global shortcut consent denied or binding conflicted")
            return
        self._status("Global shortcuts active")
        if values:
            self._status("Global shortcuts active (host remapped one or more triggers)")

    def _activated(self, _connection, _sender, _path, _iface, _signal, params):
        action = params.unpack()[0]
        self._GLib.idle_add(self._on_activate, action)

    def _status(self, text):
        self._GLib.idle_add(self._on_status, text)

    def close(self):
        self._closed = True
        if self._bus is not None:
            for subscription in self._request_subscriptions:
                self._bus.signal_unsubscribe(subscription)
            self._request_subscriptions.clear()
            if self._session:
                try:
                    self._bus.call_sync(PORTAL_BUS, self._session, SESSION_IFACE,
                                        "Close", None, None,
                                        self._Gio.DBusCallFlags.NONE, 2000, None)
                except Exception:
                    pass
                self._session = None

