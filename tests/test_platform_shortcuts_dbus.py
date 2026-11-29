"""Real Gio wire round trip on an explicitly private bus, never the desktop bus.

This fixture exports a synthetic portal. It proves wire signatures, early
responses, partial grants, owner release and asynchronous delivery, not GNOME
permission dialogs or physical keyboard behavior.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def portal_wire_worker():
    if os.environ.get("FLOATY_PRIVATE_SHORTCUT_TEST") != "1":
        raise RuntimeError("Private fixture worker requires its explicit test marker")
    from gi.repository import Gio, GLib
    sys.path.insert(0, str(ROOT / "apps/socket_stream_desktop/ui"))
    from platform_shortcuts import APP_ID, BUS, PATH, GLOBAL, REGISTRY, REQUEST, SESSION, DBUS, DBUS_PATH, DesktopShortcuts
    from shortcuts import Accelerator, ShortcutMap

    loop = GLib.MainLoop()
    flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
    service = Gio.DBusConnection.new_for_address_sync(os.environ["DBUS_SESSION_BUS_ADDRESS"], flags, None, None)
    service.set_exit_on_close(False)
    service.call_sync(DBUS, DBUS_PATH, DBUS, "RequestName", GLib.Variant("(su)", (BUS, 0)),
                      GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 3000, None)
    record = {"methods": [], "actions": [], "states": [], "early_responses": 0,
              "released": False, "configured": False, "errors": []}
    client, session, registrations = [None], [None], []
    registry_xml = '<node><interface name="' + REGISTRY + '"><method name="Register"><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/></method></interface></node>'
    global_xml = '''<node><interface name="org.freedesktop.portal.GlobalShortcuts">
      <property name="version" type="u" access="read"/>
      <method name="CreateSession"><arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>
      <method name="BindShortcuts"><arg type="o" direction="in"/><arg type="a(sa{sv})" direction="in"/><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>
      <method name="ListShortcuts"><arg type="o" direction="in"/><arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>
      <method name="ConfigureShortcuts"><arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/></method>
      <signal name="Activated"><arg type="o"/><arg type="s"/><arg type="t"/><arg type="a{sv}"/></signal>
      <signal name="ShortcutsChanged"><arg type="o"/><arg type="a(sa{sv})"/></signal>
    </interface></node>'''
    session_xml = '<node><interface name="' + SESSION + '"><method name="Close"/></interface></node>'

    def fail(message):
        record["errors"].append(str(message))
        loop.quit()

    def rows(*actions):
        return [(action, {"trigger_description": GLib.Variant("s", "Super+" + action)}) for action in actions]

    def respond_early(sender, options, results, invocation):
        handle = PATH + "/request/" + sender[1:].replace(".", "_") + "/" + options["handle_token"]
        service.emit_signal(sender, handle, REQUEST, "Response", GLib.Variant("(ua{sv})", (0, results)))
        record["early_responses"] += 1
        def finish():
            invocation.return_value(GLib.Variant("(o)", (handle,)))
            return False
        GLib.timeout_add(15, finish)

    def method(_connection, sender, _path, interface, name, parameters, invocation):
        try:
            args = parameters.unpack()
            record["methods"].append(name)
            if interface == REGISTRY:
                assert name == "Register" and args == (APP_ID, {})
                assert client[0] is None
                client[0] = sender
                invocation.return_value(GLib.Variant("()", ()))
            elif interface == SESSION:
                assert name == "Close" and sender == client[0]
                invocation.return_value(GLib.Variant("()", ()))
            else:
                assert sender == client[0], "Portal used before host Registry identity"
                if name == "CreateSession":
                    options = args[0]
                    session[0] = PATH + "/session/" + sender[1:].replace(".", "_") + "/" + options["session_handle_token"]
                    info = Gio.DBusNodeInfo.new_for_xml(session_xml).interfaces[0]
                    registrations.append(service.register_object(session[0], info, method, None, None))
                    respond_early(sender, options, {"session_handle": GLib.Variant("s", session[0])}, invocation)
                elif name == "BindShortcuts":
                    assert args[0] == session[0] and args[2] == ""
                    assert [row[0] for row in args[1]] == ["hide_overlay", "scroll_answer_down"]
                    assert [row[1]["preferred_trigger"] for row in args[1]] == ["CTRL+ALT+h", "CTRL+ALT+Down"]
                    respond_early(sender, args[3], {"shortcuts": GLib.Variant("a(sa{sv})", rows("hide_overlay"))}, invocation)
                elif name == "ListShortcuts":
                    assert args[0] == session[0]
                    respond_early(sender, args[1], {"shortcuts": GLib.Variant("a(sa{sv})", rows("hide_overlay", "scroll_answer_down"))}, invocation)
                elif name == "ConfigureShortcuts":
                    assert args == (session[0], "", {})
                    record["configured"] = True
                    invocation.return_value(GLib.Variant("()", ()))
                    GLib.timeout_add(15, lambda: (backend.disable(), False)[1])
                else:
                    raise AssertionError("Unexpected portal method " + name)
        except Exception as error:
            invocation.return_dbus_error("org.freedesktop.portal.Error.Failed", type(error).__name__)
            fail(error)

    def get_property(_connection, sender, _path, _interface, name):
        if sender != client[0] or name != "version":
            fail("Version probed before Registry identity")
        return GLib.Variant("u", 2)

    registrations.append(service.register_object(PATH, Gio.DBusNodeInfo.new_for_xml(registry_xml).interfaces[0], method, None, None))
    registrations.append(service.register_object(PATH, Gio.DBusNodeInfo.new_for_xml(global_xml).interfaces[0], method, get_property, None))

    def owner_changed(_connection, _sender, _path, _interface, _signal, parameters, _data):
        name, old, new = parameters.unpack()
        if name == client[0] and old and not new:
            record["released"] = True
            loop.quit()

    service.signal_subscribe(DBUS, DBUS, "NameOwnerChanged", DBUS_PATH, None,
                             Gio.DBusSignalFlags.NONE, owner_changed, None)

    def activated(action):
        record["actions"].append(action)
        # This is a change notification, not a full list. The production client
        # must obtain authoritative ListShortcuts before allowing more actions.
        service.emit_signal(client[0], PATH, GLOBAL, "ShortcutsChanged",
                            GLib.Variant("(oa(sa{sv}))", (session[0], rows("scroll_answer_down"))))

    sent = [False]
    def status(value):
        record["states"].append(value.state)
        if value.state in ("error", "identity", "unavailable", "disconnected", "cancelled"):
            fail(value.message)
        if value.state == "partial" and not sent[0]:
            sent[0] = True
            def signals():
                for target, action in ((session[0] + "_wrong", "hide_overlay"),
                                       (session[0], "scroll_answer_down"), (session[0], "hide_overlay")):
                    service.emit_signal(client[0], PATH, GLOBAL, "Activated",
                                        GLib.Variant("(osta{sv})", (target, action, 1, {})))
                return False
            GLib.idle_add(signals)
        if value.state == "active":
            backend.configure_desktop()

    backend = DesktopShortcuts(activated, status)
    backend.configure(ShortcutMap({"hide_overlay": Accelerator.parse("ctrl+alt+h"),
                                    "scroll_answer_down": Accelerator.parse("ctrl+alt+down")}), True)
    backend.enable()
    GLib.timeout_add_seconds(8, lambda: (fail("Private portal fixture timed out"), False)[1])
    loop.run()
    backend.close()
    service.close_sync(None)
    print(json.dumps(record, sort_keys=True))
    return 1 if record["errors"] else 0


class PrivatePortalWireTests(unittest.TestCase):
    def test_real_gio_private_bus_permission_and_lifecycle_roundtrip(self):
        python = "/usr/bin/python3"
        runner = shutil.which("dbus-run-session")
        if not Path(python).is_file() or not runner:
            self.skipTest("Private D-Bus runner or system Python is unavailable")
        check = subprocess.run([python, "-c", "from gi.repository import Gio,GLib"],
                               capture_output=True, text=True, timeout=5)
        if check.returncode:
            self.skipTest("System Python Gio is unavailable")
        env = dict(os.environ, FLOATY_PRIVATE_SHORTCUT_TEST="1")
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        result = subprocess.run([runner, "--", python, "-B", str(Path(__file__).resolve()), "--portal-wire-worker"],
                                capture_output=True, text=True, timeout=15, env=env)
        if "Failed to start message bus" in result.stderr and "Operation not permitted" in result.stderr:
            self.skipTest("Executor prohibits a private D-Bus socket (EPERM); no live desktop fallback")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        record = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(record["errors"], [])
        self.assertEqual(record["actions"], ["hide_overlay"])
        self.assertEqual(record["methods"][:4], ["Register", "CreateSession", "BindShortcuts", "ListShortcuts"])
        self.assertGreaterEqual(record["early_responses"], 3)
        self.assertTrue(record["released"])
        self.assertTrue(record["configured"])
        for state in ("partial", "active", "disabled"):
            self.assertIn(state, record["states"])


if __name__ == "__main__":
    if "--portal-wire-worker" in sys.argv:
        raise SystemExit(portal_wire_worker())
    unittest.main()
