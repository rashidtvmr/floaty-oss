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
    GlobalShortcut("capture_screen", "CTRL+ALT+C", "Capture screen"),
    GlobalShortcut("scroll_answer_top", "CTRL+ALT+HOME", "Scroll answer to top"),
    GlobalShortcut("scroll_answer_bottom", "CTRL+ALT+END", "Scroll answer to bottom"),
    GlobalShortcut("scroll_answer_up", "CTRL+ALT+Page_Up", "Scroll answer up"),
    GlobalShortcut("scroll_answer_down", "CTRL+ALT+Page_Down", "Scroll answer down"),
)


def _portal_trigger(accelerator):
    """Render shared shortcut model accelerator in portal trigger syntax."""
    parts = []
    if accelerator.ctrl:
        parts.append("CTRL")
    if accelerator.alt:
        parts.append("ALT")
    if accelerator.shift:
        parts.append("SHIFT")
    if accelerator.meta:
        parts.append("META")
    key = {
        "pageup": "Page_Up",
        "pagedown": "Page_Down",
        "home": "HOME",
        "end": "END",
    }.get(accelerator.key, accelerator.key.upper())
    parts.append(key)
    return "+".join(parts)


def global_shortcuts_for(shortcut_map):
    """Build portal registrations from the resolved, saved shortcut map."""
    defaults = {item.action: item for item in DEFAULT_GLOBAL_SHORTCUTS}
    result = []
    for action in (item.action for item in DEFAULT_GLOBAL_SHORTCUTS):
        accelerator = shortcut_map.accelerator_for(action)
        if accelerator is None:
            continue
        item = defaults[action]
        result.append(GlobalShortcut(action, _portal_trigger(accelerator), item.description))
    return tuple(result)


class GlobalShortcutsPortal:
    """Small async portal client; no fallback grabs or permission bypasses."""

    def __init__(self, GLib, Gio, on_activate, on_status, shortcuts=None):
        self._GLib, self._Gio = GLib, Gio
        self._on_activate, self._on_status = on_activate, on_status
        self._shortcuts = shortcuts
        self._bus = None
        self._session = None
        self._request_subscriptions = []
        self._activation_subscription = None
        self._changed_subscription = None
        self._pending_requests = {}
        self._early_responses = {}
        self._registrations = {}
        self._closed = False

    def start(self):
        try:
            self._bus = self._Gio.bus_get_sync(self._Gio.BusType.SESSION, None)
            sub = self._bus.signal_subscribe(
                PORTAL_BUS, REQUEST_IFACE, "Response", None, None,
                self._Gio.DBusSignalFlags.NONE, self._request_response)
            self._request_subscriptions.append(sub)
            result = self._bus.call_sync(
                PORTAL_BUS, PORTAL_PATH, PORTAL_IFACE, "CreateSession",
                self._GLib.Variant("(a{sv})", ({
                    "session_handle_token": self._GLib.Variant("s", self._token()),
                },)),
                None, self._Gio.DBusCallFlags.NONE, 5000, None)
            path = result.unpack()[0]
            self._pending_requests[path] = self._created
            if path in self._early_responses:
                self._created(None, None, path, None, None,
                              self._early_responses.pop(path))
        except Exception as exc:  # portal absence is a truthful, non-fatal state
            self._status(f"Global shortcuts unavailable: {exc}")

    def update_shortcuts(self, shortcuts):
        """Re-register portal bindings after the user saves shortcut settings."""
        self.close()
        self._closed = False
        self._shortcuts = shortcuts
        self.start()

    def _token(self):
        import secrets
        return "socketstream_" + secrets.token_hex(8)

    def _request_response(self, _connection, _sender, path, _iface, _signal, params):
        callback = self._pending_requests.pop(path, None)
        if callback is None:
            self._early_responses[path] = params
            return
        callback(None, None, path, None, None, params)

    def _created(self, _connection, _sender, path, _iface, _signal, params):
        if self._closed:
            return
        code, values = params.unpack()
        if code != 0:
            self._status("Global shortcut consent denied")
            return
        self._session = values.get("session_handle")
        if not self._session:
            self._status("Global shortcut portal returned no session")
            return
        self._activation_subscription = self._bus.signal_subscribe(
            PORTAL_BUS, PORTAL_IFACE, "Activated", PORTAL_PATH, None,
            self._Gio.DBusSignalFlags.NONE, self._activated,
        )
        self._changed_subscription = self._bus.signal_subscribe(
            PORTAL_BUS, PORTAL_IFACE, "ShortcutsChanged", PORTAL_PATH, None,
            self._Gio.DBusSignalFlags.NONE, self._shortcuts_changed,
        )
        registrations = (global_shortcuts_for(self._shortcuts)
                         if self._shortcuts is not None else DEFAULT_GLOBAL_SHORTCUTS)
        shortcuts = [(item.action, {"description": self._GLib.Variant("s", item.description),
                                     "preferred_trigger": self._GLib.Variant("s", item.trigger)})
                      for item in registrations]
        self._registrations = {item.action: item for item in registrations}
        try:
            result = self._bus.call_sync(
                PORTAL_BUS, PORTAL_PATH, PORTAL_IFACE, "BindShortcuts",
                self._GLib.Variant("(oa(sa{sv})sa{sv})",
                                   (self._session, shortcuts, "", {})),
                None, self._Gio.DBusCallFlags.NONE, 5000, None)
            path = result.unpack()[0]
            self._pending_requests[path] = self._bound
            if path in self._early_responses:
                self._bound(None, None, path, None, None,
                            self._early_responses.pop(path))
        except Exception as exc:
            self._status(f"Global shortcut registration failed: {exc}")

    def _bound(self, _connection, _sender, _path, _iface, _signal, params):
        if self._closed:
            return
        code, values = params.unpack()
        if code != 0:
            self._status("Global shortcut consent denied or binding conflicted")
            return
        self._report_bound(values)

    def _report_bound(self, values):
        """Report only assignments returned by the portal, never preferences."""
        if not isinstance(values, dict):
            self._status("Global shortcuts unavailable: malformed portal bindings")
            return
        bound = values.get("shortcuts")
        if bound is None:
            self._status("Global shortcuts unavailable: portal returned no bindings")
            return
        bound = bound.unpack() if hasattr(bound, "unpack") else bound
        if not isinstance(bound, (list, tuple)):
            self._status("Global shortcuts unavailable: malformed portal bindings")
            return
        actual = []
        for item in bound:
            try:
                action, properties = item
                properties = (properties.unpack() if hasattr(properties, "unpack")
                              else properties)
            except (TypeError, ValueError):
                continue
            if not isinstance(action, str) or not isinstance(properties, dict):
                continue
            if action not in self._registrations:
                continue
            trigger = properties.get("trigger_description")
            if hasattr(trigger, "unpack"):
                trigger = trigger.unpack()
            if not isinstance(trigger, str) or not trigger.strip():
                trigger = "trigger unavailable"
            actual.append((action, trigger))
        if not actual:
            self._status("Global shortcuts unavailable: no requested shortcuts were bound")
            return
        details = ", ".join(f"{action} ({trigger})" for action, trigger in actual)
        self._status(f"Global shortcuts active: {details}")

    def _shortcuts_changed(self, _connection, _sender, _path, _iface, _signal,
                           params):
        if self._closed:
            return
        try:
            session, shortcuts = params.unpack()
        except (TypeError, ValueError):
            self._status("Global shortcuts unavailable: malformed portal update")
            return
        if session != self._session:
            return
        self._report_bound({"shortcuts": shortcuts})

    def _activated(self, _connection, _sender, _path, _iface, _signal, params):
        if self._closed:
            return
        _session, action, _timestamp, _options = params.unpack()
        if _session != self._session:
            return

        def dispatch():
            self._on_activate(action)
            return self._GLib.SOURCE_REMOVE

        self._GLib.idle_add(dispatch)

    def _status(self, text):
        self._GLib.idle_add(self._on_status, text)

    def close(self):
        self._closed = True
        if self._bus is not None:
            for subscription in self._request_subscriptions:
                self._bus.signal_unsubscribe(subscription)
            self._request_subscriptions.clear()
            if self._activation_subscription is not None:
                self._bus.signal_unsubscribe(self._activation_subscription)
                self._activation_subscription = None
            if self._changed_subscription is not None:
                self._bus.signal_unsubscribe(self._changed_subscription)
                self._changed_subscription = None
            self._pending_requests.clear()
            self._early_responses.clear()
            if self._session:
                try:
                    self._bus.call_sync(PORTAL_BUS, self._session,
                                        "org.freedesktop.portal.Session",
                                        "Close", None, None,
                                        self._Gio.DBusCallFlags.NONE, 2000, None)
                except Exception:
                    pass
                self._session = None
