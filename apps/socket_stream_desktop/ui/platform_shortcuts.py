"""Permission-bound desktop shortcuts through the XDG GlobalShortcuts portal.

Importing this module is headless. ``configure`` only updates a local snapshot;
``probe`` checks support without binding. ``enable`` is the explicit permission
action (or restoration of an already saved opt-in). All Gio I/O is asynchronous,
uses an owned connection, and is fenced by portal owner, session and generation.
"""
import os
import re
import secrets
import threading
from typing import NamedTuple

APP_ID = "io.github.rashidtvmr.Floaty"
BUS = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
GLOBAL = "org.freedesktop.portal.GlobalShortcuts"
REGISTRY = "org.freedesktop.host.portal.Registry"
REQUEST = "org.freedesktop.portal.Request"
SESSION = "org.freedesktop.portal.Session"
DBUS = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
UNSUPPORTED_ERRORS = frozenset({
    "org.freedesktop.DBus.Error.UnknownMethod",
    "org.freedesktop.DBus.Error.UnknownInterface",
})


class ShortcutStatus(NamedTuple):
    state: str
    message: str
    available: bool = False
    version: int = 0
    bindings: tuple = ()
    missing: tuple = ()

    @property
    def active(self):
        return bool(self.bindings)

    @property
    def bound_actions(self):
        return tuple(action for action, _trigger in self.bindings)


class PortalError(Exception):
    def __init__(self, message, *, state="error", remote_name=""):
        super().__init__(message)
        self.state = state
        self.remote_name = remote_name


def _parent_window(value):
    if (not isinstance(value, str) or len(value) > 4096 or "\0" in value
            or value and not value.startswith(("x11:", "wayland:"))):
        raise ValueError("Expected an X11/Wayland parent handle or an empty string")
    return value


class DesktopShortcuts:
    def __init__(self, on_action, on_status, *, app_id=APP_ID, transport_factory=None):
        self._on_action = on_action
        self._on_status = on_status
        self._app_id = app_id
        self._factory = transport_factory or GioPortal
        self._transport = None
        self._spec = ()
        self._enabled = True
        self._closed = False
        self._generation = 0
        self._version = 0
        self._session = ""
        self._listing = False
        self._list_again = False
        self._activation_token = ""
        self.status = ShortcutStatus("local", "Shortcuts work in Floaty. Enable desktop shortcuts for use in other apps.")

    @property
    def activation_token(self):
        """A bounded token valid only during the current approved on_action call."""
        return self._activation_token

    def _publish(self, state, message, bindings=()):
        bound = {action for action, _trigger in bindings}
        missing = tuple(action for action, _label, _trigger in self._spec if action not in bound)
        self.status = ShortcutStatus(state, message, self._version >= 1, self._version,
                                     tuple(bindings), missing)
        self._on_status(self.status)

    def _clear(self):
        self._generation += 1
        transport, self._transport = self._transport, None
        self._session = ""
        self._listing = self._list_again = False
        self._activation_token = ""
        if transport is not None:
            transport.close()

    def _current(self, generation):
        return not self._closed and self._enabled and generation == self._generation

    def configure(self, shortcut_map, enabled):
        """Apply preferences without opening a permission dialog or a bus."""
        if self._closed:
            return
        if type(enabled) is not bool:
            raise ValueError("Shortcut enabled state must be a boolean")
        from shortcuts import ACTION_LABELS
        shortcut_map.validate()
        spec = tuple((action, ACTION_LABELS[action], shortcut_map.accelerator_for(action).as_portal())
                     for action in shortcut_map.actions())
        if spec == self._spec and enabled == self._enabled:
            return
        self._clear()
        self._spec, self._enabled = spec, enabled
        self._publish("local" if enabled else "disabled",
                      "Saved shortcuts work in Floaty. Enable desktop shortcuts to apply them in other apps."
                      if enabled else "Keyboard shortcuts are disabled; buttons remain available.")

    def probe(self):
        if self._closed or not self._enabled or self._transport is not None:
            return False
        return self._begin(False, "")

    def enable(self, parent_window=""):
        parent_window = _parent_window(parent_window)
        if (self._closed or not self._enabled or not self._spec
                or self.status.state in ("registering", "binding")):
            return False
        return self._begin(True, parent_window)

    def _begin(self, register, parent):
        self._clear()
        self._version = 0
        generation = self._generation
        self._publish("registering" if register else "probing",
                      "Connecting to desktop shortcuts…" if register else "Checking desktop shortcut support…")
        try:
            self._transport = self._factory(self._app_id)
            self._transport.start(
                lambda version: self._ready(generation, version, register, parent),
                lambda name, args: self._event(generation, name, args),
                lambda error: self._failed(generation, error))
        except Exception as error:
            self._failed(generation, error)
        return True

    def _failed(self, generation, error):
        if not self._current(generation):
            return
        self._clear()
        message = str(error).replace("\n", " ")[:500]
        self._publish(error.state if isinstance(error, PortalError) else "error",
                      message + ". Focused shortcuts remain available. Use Enable / reconnect to try again.")

    def _ready(self, generation, version, register, parent):
        if not self._current(generation):
            return
        if type(version) is not int or version < 1:
            self._failed(generation, PortalError("Desktop GlobalShortcuts is unavailable", state="unavailable"))
            return
        self._version = version
        if not register:
            self._publish("available", "Desktop shortcuts are available. Enable them to request approval.")
            return
        self._transport.request("CreateSession", (),
                                lambda result, error: self._created(generation, parent, result, error))

    def _created(self, generation, parent, result, error):
        if not self._current(generation):
            return
        if error:
            self._failed(generation, error)
            return
        session = result.get("session_handle") if isinstance(result, dict) else None
        if not isinstance(session, str) or not re.fullmatch(PATH + r"/session/[A-Za-z0-9_]+/[A-Za-z0-9_]+", session):
            self._failed(generation, PortalError("Desktop returned an invalid shortcut session"))
            return
        self._session = session
        self._transport.watch_session(session)
        self._publish("binding", "Approve the requested shortcuts in the desktop dialog.")
        self._transport.request("BindShortcuts", (session, self._spec, parent),
                                lambda result, error: self._bound(generation, result, error))

    def _bound(self, generation, result, error):
        if not self._current(generation):
            return
        if error:
            self._failed(generation, error)
            return
        try:
            rows = result.get("shortcuts") if isinstance(result, dict) else None
            if not isinstance(rows, (tuple, list)) or len(rows) > len(self._spec):
                raise ValueError("Invalid shortcut list")
            requested = {action for action, _label, _trigger in self._spec}
            actual, seen = {}, set()
            for row in rows:
                if not isinstance(row, (tuple, list)) or len(row) != 2:
                    raise ValueError("Invalid shortcut row")
                action, properties = row
                if not isinstance(action, str) or action not in requested or action in seen or not isinstance(properties, dict):
                    raise ValueError("Unexpected shortcut identity")
                seen.add(action)
                trigger = properties.get("trigger_description", "")
                if not isinstance(trigger, str):
                    raise ValueError("Invalid shortcut trigger")
                if trigger.strip():
                    actual[action] = trigger[:256]
            bindings = tuple((action, actual[action]) for action, _label, _trigger in self._spec if action in actual)
        except ValueError as error:
            self._failed(generation, PortalError(str(error)))
            return
        complete = len(bindings) == len(self._spec)
        self._publish("active" if complete else "partial",
                      "Desktop shortcuts are active; use the approved keys shown below." if complete else
                      f"Desktop approved {len(bindings)} of {len(self._spec)} shortcuts. Unbound actions remain available inside Floaty.",
                      bindings)
        if self._list_again:
            self._refresh_bindings(generation)

    def _refresh_bindings(self, generation):
        if self._listing or self.status.state == "binding":
            self._list_again = True
            return
        self._listing, self._list_again = True, False

        def listed(result, error):
            if not self._current(generation):
                return
            self._listing = False
            self._bound(generation, result, error)

        self._transport.request("ListShortcuts", (self._session,), listed)

    def _event(self, generation, name, args):
        if (not self._current(generation) or not args or not self._session
                or args[0] != self._session):
            return
        if name == "Closed":
            self._failed(generation, PortalError("Desktop shortcut session closed", state="disconnected"))
        elif name == "ShortcutsChanged":
            self._refresh_bindings(generation)
        elif (name == "Activated" and len(args) == 4 and self.status.state in ("active", "partial")
              and not self._listing and not self._list_again and args[1] in self.status.bound_actions):
            token = args[3].get("activation_token", "") if isinstance(args[3], dict) else ""
            if (not isinstance(token, str) or len(token) > 4096
                    or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in token)):
                token = ""
            self._activation_token = token
            try:
                self._on_action(args[1])
            finally:
                self._activation_token = ""

    def configure_desktop(self, parent_window=""):
        parent_window = _parent_window(parent_window)
        if self._closed or not self._enabled or not self._session:
            return False
        if self._version < 2:
            self._publish(self.status.state,
                          "This desktop exposes shortcut version 1. Use desktop Settings → Keyboard → Application Shortcuts.",
                          self.status.bindings)
            return False
        generation = self._generation
        self._transport.configure(self._session, parent_window,
                                  lambda error: self._failed(generation, error) if error else None)
        return True

    def disable(self):
        if self._closed:
            return
        self._enabled = False
        self._clear()
        self._publish("disabled", "Desktop shortcuts are disconnected.")

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._clear()
        self._publish("closed", "Desktop shortcuts closed.")


class GioPortal:
    """An owned asynchronous D-Bus transport, injectable for headless wire tests."""
    def __init__(self, app_id, *, gio=None, glib=None):
        if gio is None or glib is None:
            from gi.repository import Gio, GLib
            gio, glib = Gio, GLib
        self.Gio, self.GLib = gio, glib
        self._app_id = app_id
        self._connection = None
        self._owner = ""
        self._observed_owner = None
        self._closed = False
        self._cancel = gio.Cancellable()
        self._subscriptions = set()
        self._requests = {}
        self._sessions = set()
        self._startup_timer = 0

    def start(self, ready, event, failed):
        self._ready, self._event, self._failed = ready, event, failed
        self._startup_timer = self.GLib.timeout_add_seconds(10, self._startup_timeout)
        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        if address:
            self._connect(address)
            return

        def resolve():
            address, error = None, None
            try:
                address = self.Gio.dbus_address_get_for_bus_sync(self.Gio.BusType.SESSION, self._cancel)
            except Exception as exception:
                error = self._error(exception)
            self.GLib.idle_add(self._resolved, address, error)

        threading.Thread(target=resolve, name="shortcut-bus-address", daemon=True).start()

    def _resolved(self, address, error):
        if not self._closed:
            if error:
                self._fail(error)
            else:
                try:
                    self._connect(address)
                except Exception as exception:
                    self._fail(self._error(exception))
        return False

    def _connect(self, address):
        flags = self.Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | self.Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        self.Gio.DBusConnection.new_for_address(address, flags, None, self._cancel, self._connected, None)

    def _connected(self, _source, result, _data=None):
        try:
            connection = self.Gio.DBusConnection.new_for_address_finish(result)
        except Exception as error:
            self._fail(self._error(error))
            return
        if self._closed:
            connection.close(None, None, None)
            return
        self._connection = connection
        connection.set_exit_on_close(False)
        connection.connect("closed", lambda *_args: self._fail(PortalError("Desktop bus disconnected", state="disconnected")))
        self._subscribe(DBUS, DBUS, "NameOwnerChanged", DBUS_PATH, BUS, self._owner_changed)
        self._call(DBUS, DBUS_PATH, DBUS, "StartServiceByName", "(su)", (BUS, 0), "(u)", self._started)

    def _started(self, _result, error):
        if error:
            self._fail(error)
        else:
            self._call(DBUS, DBUS_PATH, DBUS, "GetNameOwner", "(s)", (BUS,), "(s)", self._got_owner)

    def _got_owner(self, result, error):
        if error:
            self._fail(error)
            return
        owner = result[0]
        if self._observed_owner is not None and owner != self._observed_owner:
            self._fail(PortalError("Desktop portal changed while connecting", state="disconnected"))
            return
        self._owner = owner
        self._subscribe(owner, GLOBAL, None, PATH, None, self._global_signal)
        self._call(owner, PATH, REGISTRY, "Register", "(sa{sv})", (self._app_id, {}), "()", self._registered)

    def _registered(self, _result, error):
        if error and error.remote_name not in UNSUPPORTED_ERRORS:
            self._fail(PortalError("Desktop could not register Floaty's identity; enable again after installing its desktop entry",
                                   state="identity"))
            return
        self._call(self._owner, PATH, "org.freedesktop.DBus.Properties", "Get", "(ss)",
                   (GLOBAL, "version"), "(v)", self._version)

    def _version(self, result, error):
        if error:
            self._fail(PortalError("Desktop GlobalShortcuts is unavailable", state="unavailable"))
            return
        self._stop_startup_timer()
        self._ready(result[0])

    def _owner_changed(self, _connection, sender, _path, _interface, _signal, parameters, _data=None):
        if self._closed or sender != DBUS:
            return
        name, _old, new = parameters.unpack()
        if name == BUS:
            self._observed_owner = new
            if self._owner and self._owner != new:
                self._fail(PortalError("Desktop portal restarted; reconnect shortcuts", state="disconnected"))

    def _global_signal(self, _connection, sender, _path, _interface, name, parameters, _data=None):
        if (not self._closed and sender == self._owner
                and name in ("Activated", "Deactivated", "ShortcutsChanged")):
            self._event(name, parameters.unpack())

    def _subscribe(self, sender, interface, member, path, arg0, callback):
        subscription = self._connection.signal_subscribe(sender, interface, member, path, arg0,
                                                         self.Gio.DBusSignalFlags.NONE, callback, None)
        self._subscriptions.add(subscription)
        return subscription

    def _unsubscribe(self, subscription):
        if subscription in self._subscriptions:
            self._subscriptions.remove(subscription)
            self._connection.signal_unsubscribe(subscription)

    def _error(self, error):
        name = self.Gio.DBusError.get_remote_error(error) if isinstance(error, self.GLib.Error) else None
        return PortalError(str(error), remote_name=name or "")

    def _call(self, destination, path, interface, method, signature, args, reply_type, callback):
        if self._closed:
            return

        def done(connection, result, _data=None):
            try:
                value, error = connection.call_finish(result).unpack(), None
            except Exception as exception:
                value, error = None, self._error(exception)
            if not self._closed:
                callback(value, error)

        try:
            self._connection.call(destination, path, interface, method, self.GLib.Variant(signature, args),
                                  self.GLib.VariantType.new(reply_type), self.Gio.DBusCallFlags.NONE,
                                  5000, self._cancel, done, None)
        except Exception as exception:
            callback(None, self._error(exception))

    def request(self, method, args, callback):
        if self._closed:
            return
        token = "floaty_" + secrets.token_hex(16)
        sender = self._connection.get_unique_name()[1:].replace(".", "_")
        handle = PATH + "/request/" + sender + "/" + token
        options = {"handle_token": self.GLib.Variant("s", token)}
        expected_session = None
        if method == "CreateSession":
            session_token = "floaty_" + secrets.token_hex(16)
            options["session_handle_token"] = self.GLib.Variant("s", session_token)
            expected_session = PATH + "/session/" + sender + "/" + session_token
            signature, parameters = "(a{sv})", (options,)
        elif method == "BindShortcuts":
            session, spec, parent = args
            shortcuts = [(action, {"description": self.GLib.Variant("s", label),
                                   "preferred_trigger": self.GLib.Variant("s", trigger)})
                         for action, label, trigger in spec]
            signature, parameters = "(oa(sa{sv})sa{sv})", (session, shortcuts, parent, options)
        elif method == "ListShortcuts":
            signature, parameters = "(oa{sv})", (args[0], options)
        else:
            raise ValueError("Unsupported shortcut request")
        pending = {"callback": callback, "reply": False, "response": None,
                   "session": expected_session, "subscription": 0, "timer": 0}
        self._requests[handle] = pending

        def responded(_connection, source, _path, _interface, _name, value, _data=None):
            if handle in self._requests and source == self._owner:
                pending["response"] = value.unpack()
                self._finish_response(handle)

        pending["subscription"] = self._subscribe(self._owner, REQUEST, "Response", handle, None, responded)
        pending["timer"] = self.GLib.timeout_add_seconds(120 if method == "BindShortcuts" else 15,
                                                          self._request_timeout, handle)

        def replied(result, error):
            if handle not in self._requests:
                return
            if error:
                self._complete(handle, None, error)
            elif result != (handle,):
                self._complete(handle, None, PortalError("Desktop returned a different request handle"))
            else:
                pending["reply"] = True
                self._finish_response(handle)

        self._call(self._owner, PATH, GLOBAL, method, signature, parameters, "(o)", replied)

    def _finish_response(self, handle):
        pending = self._requests.get(handle)
        if pending is None or not pending["reply"] or pending["response"] is None:
            return
        code, result = pending["response"]
        if code:
            error = PortalError("Desktop shortcut request cancelled" if code == 1 else "Desktop shortcut request denied or failed",
                                state="cancelled" if code == 1 else "error")
        elif not isinstance(result, dict):
            error = PortalError("Desktop returned an invalid request result")
        elif pending["session"] is not None and result.get("session_handle") != pending["session"]:
            error = PortalError("Desktop returned a different shortcut session")
        else:
            error = None
        self._complete(handle, result if error is None else None, error)

    def _request_timeout(self, handle):
        if handle in self._requests:
            self._requests[handle]["timer"] = 0
            self._complete(handle, None, PortalError("Desktop shortcut confirmation timed out"))
        return False

    def _complete(self, handle, result, error):
        pending = self._requests.pop(handle, None)
        if pending is None:
            return
        self._unsubscribe(pending["subscription"])
        if pending["timer"]:
            self.GLib.source_remove(pending["timer"])
        if error:
            self._close_object(handle, REQUEST)
        pending["callback"](result, error)

    def watch_session(self, session):
        self._sessions.add(session)

        def closed(_connection, sender, _path, _interface, _name, _parameters, _data=None):
            if not self._closed and sender == self._owner:
                self._event("Closed", (session,))

        self._subscribe(self._owner, SESSION, "Closed", session, None, closed)

    def configure(self, session, parent, callback):
        self._call(self._owner, PATH, GLOBAL, "ConfigureShortcuts", "(osa{sv})", (session, parent, {}),
                   "()", lambda _result, error: callback(error))

    def _close_object(self, path, interface):
        if self._connection is not None and not self._connection.is_closed() and self._owner:
            self._connection.call(self._owner, path, interface, "Close", None, None,
                                  self.Gio.DBusCallFlags.NONE, 1000, None, None, None)

    def _startup_timeout(self):
        self._startup_timer = 0
        self._fail(PortalError("Desktop shortcut connection timed out"))
        return False

    def _stop_startup_timer(self):
        if self._startup_timer:
            self.GLib.source_remove(self._startup_timer)
            self._startup_timer = 0

    def _fail(self, error):
        if not self._closed:
            self.close()
            self._failed(error)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop_startup_timer()
        self._cancel.cancel()
        for handle, pending in self._requests.items():
            if pending["timer"]:
                self.GLib.source_remove(pending["timer"])
            self._close_object(handle, REQUEST)
        self._requests.clear()
        for session in self._sessions:
            self._close_object(session, SESSION)
        self._sessions.clear()
        for subscription in tuple(self._subscriptions):
            self._unsubscribe(subscription)
        if self._connection is not None and not self._connection.is_closed():
            self._connection.close(None, None, None)
