import importlib.util
import sys
from pathlib import Path

# ``gi`` is imported lazily on first use, never at module import: pytest
# imports every test module during collection, and a module-level ``gi``
# import would pollute ``sys.modules`` for tests that assert importing the
# overlay does not pull GTK in (test_floating_overlay.py).
_RealGLib = None


def real_glib():
    global _RealGLib
    if _RealGLib is None:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        _RealGLib = GLib
    return _RealGLib


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "global_shortcuts", ROOT / "apps/socket_stream_desktop/ui/global_shortcuts.py"
)
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


class Variant:
    def __init__(self, signature, value):
        self.signature, self.value = signature, value

    def unpack(self):
        return self.value


class GLib:
    SOURCE_REMOVE = False

    @staticmethod
    def Variant(signature, value):
        return real_glib().Variant(signature, value)

    def __init__(self):
        self.idles = []

    def idle_add(self, callback, *args):
        self.idles.append((callback, args))
        return 1


class Gio:
    class BusType:
        SESSION = object()

    class DBusCallFlags:
        NONE = object()

    class DBusSignalFlags:
        NONE = object()

    def __init__(self):
        self.calls = []
        self.subscriptions = []
        self.portal = None

    def bus_get_sync(self, *_args):
        return self

    def signal_subscribe(self, *args):
        self.subscriptions.append(args)
        return len(self.subscriptions)

    def signal_unsubscribe(self, subscription):
        self.subscriptions[subscription - 1] = None

    def call_sync(self, _bus, path, interface, method, parameters, *_args):
        self.calls.append((path, interface, method, parameters))
        if method == "CreateSession":
            request = "/request/create"
            # Response arrives before caller stores returned request path.
            self._response(request, real_glib().Variant("(ua{sv})", (0, {
                "session_handle": real_glib().Variant("o", "/session/1"),
            })))
            return real_glib().Variant("(o)", (request,))
        if method == "BindShortcuts":
            request = "/request/bind"
            self._response(request, real_glib().Variant("(ua{sv})", (0, {
                "shortcuts": real_glib().Variant("a(sa{sv})", [
                    ("capture_screen", {"trigger_description": real_glib().Variant("s", "Ctrl+Alt+C")}),
                ]),
            })))
            return real_glib().Variant("(o)", (request,))
        return real_glib().Variant("()", ())

    def _response(self, path, params):
        for subscription in self.subscriptions:
            if subscription is None or subscription[2] != "Response":
                continue
            subscription[-1](self, "sender", path, module.REQUEST_IFACE,
                             "Response", params)


def test_registration_uses_portal_v1_shapes_and_spec_triggers():
    glib, gio, status, actions = GLib(), Gio(), [], []
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal.start()

    bind = next(call for call in gio.calls if call[2] == "BindShortcuts")
    assert bind[3].get_type_string() == "(oa(sa{sv})sa{sv})"
    session, shortcuts, parent_window, options = bind[3].unpack()
    assert session == "/session/1" and parent_window == "" and options == {}
    assert [item[1]["preferred_trigger"] for item in shortcuts] == [
        "CTRL+ALT+C", "CTRL+ALT+HOME", "CTRL+ALT+END",
        "CTRL+ALT+Page_Up", "CTRL+ALT+Page_Down",
    ]
    for callback, args in glib.idles:
        callback(*args)
    assert status == ["Global shortcuts active: capture_screen (Ctrl+Alt+C)"]


def test_empty_portal_binding_is_not_reported_active():
    glib, gio, status, actions = GLib(), Gio(), [], []
    gio.call_sync = lambda _bus, path, interface, method, parameters, *_args: (
        (gio.calls.append((path, interface, method, parameters)) or
         (real_glib().Variant("(o)", ("/request/create",)) if method == "CreateSession"
          else real_glib().Variant("(o)", ("/request/bind",))))
    )
    # Exercise response handling directly, matching Request::Response results.
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal._registrations = {item.action: item for item in module.DEFAULT_GLOBAL_SHORTCUTS}
    portal._bound(None, None, None, None, None,
                  Variant("(ua{sv})", (0, {"shortcuts": Variant("a(sa{sv})", [])})))
    for callback, args in glib.idles:
        callback(*args)
    assert status == ["Global shortcuts unavailable: no requested shortcuts were bound"]


def test_binding_for_unknown_action_is_not_reported_active():
    glib, gio, status, actions = GLib(), Gio(), [], []
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal._registrations = {item.action: item for item in module.DEFAULT_GLOBAL_SHORTCUTS}
    portal._bound(None, None, None, None, None,
                  Variant("(ua{sv})", (0, {"shortcuts": Variant(
                      "a(sa{sv})", [("other_app", {})])})))
    for callback, args in glib.idles:
        callback(*args)
    assert status == ["Global shortcuts unavailable: no requested shortcuts were bound"]


def test_missing_trigger_is_not_replaced_by_preferred_trigger():
    glib, gio, status, actions = GLib(), Gio(), [], []
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal._registrations = {item.action: item for item in module.DEFAULT_GLOBAL_SHORTCUTS}
    portal._report_bound({"shortcuts": [("capture_screen", {})]})
    for callback, args in glib.idles:
        callback(*args)
    assert status == ["Global shortcuts active: capture_screen (trigger unavailable)"]
    assert "CTRL+ALT+C" not in status[0]


def test_shortcuts_changed_replaces_current_assignments():
    glib, gio, status, actions = GLib(), Gio(), [], []
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal._session = "/session/1"
    portal._registrations = {item.action: item for item in module.DEFAULT_GLOBAL_SHORTCUTS}
    portal._shortcuts_changed(None, None, None, None, None, Variant(
        "(oa(sa{sv}))", ("/session/1", [("scroll_answer_up", {
            "trigger_description": Variant("s", "Alt+U")})])))
    for callback, args in glib.idles:
        callback(*args)
    assert status == ["Global shortcuts active: scroll_answer_up (Alt+U)"]
    assert "capture_screen" not in status[0]


def test_registration_uses_resolved_saved_mapping():
    glib, gio, status, actions = GLib(), Gio(), [], []
    accelerator = type("Accelerator", (), {
        "ctrl": True, "alt": True, "shift": False, "meta": False, "key": "f8"
    })()
    saved = type("Saved", (), {
        "accelerator_for": lambda self, action: accelerator
    })()
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append, saved)
    portal.start()
    bind = next(call for call in gio.calls if call[2] == "BindShortcuts")
    _session, shortcuts, _parent, _options = bind[3].unpack()
    assert [item[1]["preferred_trigger"] for item in shortcuts] == ["CTRL+ALT+F8"] * 5


def test_activation_filters_session_and_idle_is_one_shot():
    glib, gio, actions, status = GLib(), Gio(), [], []
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal._session = "/session/1"
    portal._activated(None, None, module.PORTAL_PATH, module.PORTAL_IFACE,
                      "Activated", Variant("(osta{sv})", (
                          "/session/1", "capture_screen", 42, {})))
    callback, args = glib.idles.pop()
    assert callback(*args) is GLib.SOURCE_REMOVE
    assert actions == ["capture_screen"]


def test_close_uses_generic_portal_session_interface_and_blocks_late_activation():
    glib, gio, actions, status = GLib(), Gio(), [], []
    portal = module.GlobalShortcutsPortal(glib, gio, actions.append, status.append)
    portal._bus, portal._session = gio, "/session/1"
    portal.close()
    close = next(call for call in gio.calls if call[2] == "Close")
    assert close[1] == "org.freedesktop.portal.Session"
    portal._activated(None, None, module.PORTAL_PATH, module.PORTAL_IFACE,
                      "Activated", Variant("(osta{sv})", ("/session/1", "x", 0, {})))
    assert glib.idles == []
