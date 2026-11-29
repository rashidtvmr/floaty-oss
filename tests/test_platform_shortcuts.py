"""Headless controller and wire-boundary checks; these do not emulate key input."""
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

UI = Path(__file__).resolve().parents[1] / "apps/socket_stream_desktop/ui"
with mock.patch.object(sys, "path", [str(UI), *sys.path]):
    import platform_shortcuts as P
    import shortcuts as S


class FakeTransport:
    def __init__(self, app_id):
        self.app_id = app_id
        self.requests = []
        self.sessions = []
        self.configures = []
        self.closed = 0

    def start(self, ready, event, failed):
        self.ready, self.event, self.failed = ready, event, failed

    def request(self, method, args, callback):
        self.requests.append((method, args, callback))

    def watch_session(self, session):
        self.sessions.append(session)

    def configure(self, session, parent, callback):
        self.configures.append((session, parent, callback))

    def close(self):
        self.closed += 1


class ControllerTests(unittest.TestCase):
    SESSION = P.PATH + "/session/1_42/session1"

    def setUp(self):
        self.actions, self.statuses, self.transports = [], [], []
        def factory(app_id):
            transport = FakeTransport(app_id)
            self.transports.append(transport)
            return transport
        self.backend = P.DesktopShortcuts(self.actions.append, self.statuses.append, transport_factory=factory)
        self.mapping = S.ShortcutMap({name: S.Accelerator.parse(value) for name, value in {
            "hide_overlay": "ctrl+alt+h", "scroll_answer_down": "ctrl+alt+down"}.items()})
        self.backend.configure(self.mapping, True)

    def start(self, version=2):
        self.assertTrue(self.backend.enable("x11:ab12"))
        transport = self.transports[-1]
        transport.ready(version)
        return transport

    def session(self, version=2):
        transport = self.start(version)
        transport.requests[-1][2]({"session_handle": self.SESSION}, None)
        return transport

    def bind(self, rows=None, version=2):
        transport = self.session(version)
        if rows is None:
            rows = self.rows("hide_overlay", "scroll_answer_down")
        transport.requests[-1][2]({"shortcuts": rows}, None)
        return transport

    @staticmethod
    def rows(*actions):
        return [(action, {"trigger_description": "Super+" + action}) for action in actions]

    def activate(self, transport, action="hide_overlay", session=None, options=None):
        transport.event("Activated", (session or self.SESSION, action, 123, options or {}))

    def test_configuration_and_probe_never_request_permission(self):
        self.assertEqual(self.transports, [])
        self.assertFalse(self.backend.status.active)
        self.assertTrue(self.backend.probe())
        self.assertFalse(self.backend.probe())
        transport = self.transports[-1]
        transport.ready(2)
        self.assertEqual(transport.requests, [])
        self.assertEqual(self.backend.status.state, "available")
        self.assertTrue(self.backend.status.available)
        self.assertEqual(self.backend.status.version, 2)

    def test_explicit_enable_uses_friendly_labels_and_xdg_triggers(self):
        transport = self.session()
        self.assertEqual(transport.app_id, P.APP_ID)
        self.assertEqual(transport.requests[0][:2], ("CreateSession", ()))
        method, args, _callback = transport.requests[1]
        self.assertEqual(method, "BindShortcuts")
        self.assertEqual(args, (self.SESSION, (("hide_overlay", "Hide panel", "CTRL+ALT+h"),
                                              ("scroll_answer_down", "Scroll answer down", "CTRL+ALT+Down")), "x11:ab12"))
        self.assertEqual(transport.sessions, [self.SESSION])
        self.assertFalse(self.backend.enable())

    def test_actual_approved_triggers_override_preferred_keys(self):
        transport = self.bind()
        self.assertEqual(self.backend.status.state, "active")
        self.assertEqual(self.backend.status.bindings, tuple(self.rows_to_pairs("hide_overlay", "scroll_answer_down")))
        self.assertEqual(self.backend.status.missing, ())
        self.activate(transport)
        self.assertEqual(self.actions, ["hide_overlay"])

    @staticmethod
    def rows_to_pairs(*actions):
        return [(action, "Super+" + action) for action in actions]

    def test_partial_and_empty_grants_are_not_reported_as_complete(self):
        transport = self.bind(self.rows("hide_overlay"))
        self.assertEqual(self.backend.status.state, "partial")
        self.assertTrue(self.backend.status.active)
        self.assertEqual(self.backend.status.missing, ("scroll_answer_down",))
        self.activate(transport, "scroll_answer_down")
        self.activate(transport)
        self.assertEqual(self.actions, ["hide_overlay"])
        for rows in ([], [("hide_overlay", {})], [("hide_overlay", {"trigger_description": "  "})]):
            self.backend.enable()
            latest = self.transports[-1]
            latest.ready(2)
            latest.requests[-1][2]({"session_handle": self.SESSION}, None)
            latest.requests[-1][2]({"shortcuts": rows}, None)
            self.assertEqual(self.backend.status.state, "partial")
            self.assertFalse(self.backend.status.active)
            self.assertEqual(len(self.backend.status.missing), 2)

    def test_wrong_session_unbound_action_and_early_events_cannot_dispatch(self):
        transport = self.session()
        self.activate(transport)
        transport.requests[-1][2]({"shortcuts": self.rows("hide_overlay")}, None)
        self.activate(transport, session=self.SESSION + "_wrong")
        self.activate(transport, "quit")
        transport.event("Deactivated", (self.SESSION, "hide_overlay", 123, {}))
        transport.event("Activated", ())
        transport.event("Activated", (self.SESSION, "hide_overlay"))
        self.assertEqual(self.actions, [])

    def test_repeated_enable_while_pending_does_not_open_another_dialog(self):
        self.backend.enable()
        self.assertFalse(self.backend.enable())
        self.assertEqual(len(self.transports), 1)

    def test_unchanged_save_preserves_session_changed_save_requires_enable(self):
        transport = self.bind()
        self.backend.configure(self.mapping, True)
        self.assertEqual(transport.closed, 0)
        changed = S.ShortcutMap({"hide_overlay": S.Accelerator.parse("meta+h")})
        self.backend.configure(changed, True)
        self.assertEqual(transport.closed, 1)
        self.assertEqual(self.backend.status.state, "local")
        self.assertEqual(len(self.transports), 1)
        self.activate(transport)
        self.assertEqual(self.actions, [])

    def test_disable_during_create_rejects_late_bind_and_needs_local_enable(self):
        transport = self.start()
        self.backend.disable()
        transport.requests[-1][2]({"session_handle": self.SESSION}, None)
        self.assertEqual(len(transport.requests), 1)
        self.assertFalse(self.backend.enable())
        self.assertFalse(self.backend.probe())
        self.backend.configure(self.mapping, True)
        self.assertTrue(self.backend.enable())

    def test_cancel_does_not_retry_and_explicit_retry_owns_a_fresh_connection(self):
        transport = self.session()
        transport.requests[-1][2](None, P.PortalError("Cancelled", state="cancelled"))
        self.assertEqual(self.backend.status.state, "cancelled")
        self.assertEqual(transport.closed, 1)
        self.assertEqual(len(self.transports), 1)
        self.backend.enable()
        self.assertEqual(len(self.transports), 2)
        transport.failed(P.PortalError("late error"))
        self.assertEqual(self.backend.status.state, "registering")

    def test_owner_loss_revokes_actions_and_old_callbacks_after_reconnect(self):
        transport = self.bind()
        transport.failed(P.PortalError("restarted", state="disconnected"))
        self.activate(transport)
        fresh = self.bind()
        transport.requests[-1][2]({"shortcuts": []}, None)
        self.activate(transport)
        self.activate(fresh)
        self.assertEqual(self.actions, ["hide_overlay"])
        self.assertEqual(self.backend.status.state, "active")

    def test_session_closed_and_explicit_close_are_idempotent(self):
        transport = self.bind()
        transport.event("Closed", (self.SESSION,))
        self.assertEqual(self.backend.status.state, "disconnected")
        self.backend.close()
        self.backend.close()
        self.backend.disable()
        self.backend.configure(self.mapping, True)
        self.assertEqual(transport.closed, 1)
        self.assertFalse(self.backend.enable())
        self.assertFalse(self.backend.probe())
        self.assertFalse(self.backend.configure_desktop())
        self.activate(transport)
        self.assertEqual(self.actions, [])

    def test_list_refresh_fences_removed_shortcut_until_final_coalesced_list(self):
        transport = self.bind()
        transport.event("ShortcutsChanged", (self.SESSION, self.rows("hide_overlay")))
        self.assertEqual(transport.requests[-1][0], "ListShortcuts")
        first = transport.requests[-1][2]
        self.activate(transport)
        transport.event("ShortcutsChanged", (self.SESSION, []))
        self.assertEqual(len(transport.requests), 3)
        first({"shortcuts": self.rows("hide_overlay", "scroll_answer_down")}, None)
        self.activate(transport)
        self.assertEqual(len(transport.requests), 4)
        transport.requests[-1][2]({"shortcuts": self.rows("scroll_answer_down")}, None)
        self.activate(transport)
        self.activate(transport, "scroll_answer_down")
        self.assertEqual(self.actions, ["scroll_answer_down"])
        self.assertEqual(self.backend.status.missing, ("hide_overlay",))

    def test_changes_during_bind_are_deferred_and_late_list_after_close_ignored(self):
        transport = self.session()
        transport.event("ShortcutsChanged", (self.SESSION, []))
        self.assertEqual(len(transport.requests), 2)
        transport.requests[-1][2]({"shortcuts": self.rows("hide_overlay")}, None)
        self.assertEqual(transport.requests[-1][0], "ListShortcuts")
        self.backend.close()
        transport.requests[-1][2]({"shortcuts": self.rows("hide_overlay")}, None)
        self.assertEqual(self.backend.status.state, "closed")

    def test_configure_version_two_and_version_one_guidance(self):
        self.assertFalse(self.backend.configure_desktop())
        transport = self.bind(version=1)
        self.assertFalse(self.backend.configure_desktop())
        self.assertIn("Application Shortcuts", self.backend.status.message)
        self.assertTrue(self.backend.status.active)
        self.assertEqual(transport.configures, [])
        transport = self.bind()
        self.assertTrue(self.backend.configure_desktop("wayland:exported"))
        self.assertEqual(transport.configures[-1][:2], (self.SESSION, "wayland:exported"))
        transport.configures[-1][2](None)
        self.assertEqual(self.backend.status.state, "active")
        transport.configures[-1][2](P.PortalError("Configure failed"))
        self.assertEqual(self.backend.status.state, "error")

    def test_enable_cancels_an_old_probe_and_ignores_its_late_version(self):
        self.backend.probe()
        previous = self.transports[-1]
        self.backend.enable()
        previous.ready(2)
        self.assertEqual(previous.requests, [])
        self.assertEqual(previous.closed, 1)
        self.assertEqual(self.backend.status.state, "registering")

    def test_invalid_capability_versions_are_not_available(self):
        for version in (None, True, "2", 0, -1):
            with self.subTest(version=version):
                self.backend.enable()
                transport = self.transports[-1]
                transport.ready(version)
                self.assertEqual(self.backend.status.state, "unavailable")
                self.assertFalse(self.backend.status.available)
                self.assertEqual(transport.requests, [])

    def test_input_validation_happens_before_bus_io(self):
        for value in (None, 123, "not-a-window", "x11:" + "a" * 4097, "wayland:x\0y"):
            with self.assertRaises(ValueError):
                self.backend.enable(value)
            with self.assertRaises(ValueError):
                self.backend.configure_desktop(value)
        for value in (1, None, "true"):
            with self.assertRaises(ValueError):
                self.backend.configure(self.mapping, value)
        self.assertEqual(self.transports, [])
        self.backend.configure(S.ShortcutMap({}), True)
        self.assertFalse(self.backend.enable())

    def test_factory_failure_is_visible_and_does_not_block_local_fallback(self):
        self.backend._factory = mock.Mock(side_effect=ImportError("Gio unavailable\nplease install"))
        self.assertTrue(self.backend.enable())
        self.assertEqual(self.backend.status.state, "error")
        self.assertNotIn("\n", self.backend.status.message)
        self.assertIn("Focused shortcuts", self.backend.status.message)

    def test_invalid_session_or_create_denial_never_binds(self):
        for result in ({}, None, {"session_handle": 1}, {"session_handle": "/other/session"}):
            transport = self.start()
            transport.requests[-1][2](result, None)
            self.assertEqual(len(transport.requests), 1)
            self.assertEqual(self.backend.status.state, "error")
        transport = self.start()
        transport.requests[-1][2](None, P.PortalError("denied"))
        self.assertEqual(len(transport.requests), 1)

    def test_malformed_binding_results_fail_closed(self):
        bad = [None, {}, {"shortcuts": "wrong"}, {"shortcuts": [()]},
               {"shortcuts": [("quit", {})]}, {"shortcuts": [("hide_overlay", {})] * 2},
               {"shortcuts": [("hide_overlay", 3)]},
               {"shortcuts": [("hide_overlay", {"trigger_description": 3})]},
               {"shortcuts": [("hide_overlay", {})] * 3}]
        for result in bad:
            with self.subTest(result=result):
                transport = self.session()
                transport.requests[-1][2](result, None)
                self.assertEqual(self.backend.status.state, "error")
                self.activate(transport)
        self.assertEqual(self.actions, [])

    def test_trigger_label_length_is_bounded(self):
        self.bind([("hide_overlay", {"trigger_description": "a" * 1000})])
        self.assertEqual(len(self.backend.status.bindings[0][1]), 256)

    def test_activation_token_exists_only_during_approved_current_callback(self):
        seen = []
        self.backend._on_action = lambda action: seen.append((action, self.backend.activation_token))
        transport = self.bind()
        self.activate(transport, options={"activation_token": "token-one"})
        self.assertEqual(seen, [("hide_overlay", "token-one")])
        self.assertEqual(self.backend.activation_token, "")
        self.assertNotIn("token-one", repr(self.backend.status))
        with self.assertRaises(AttributeError):
            self.backend.activation_token = "write"
        self.activate(transport)
        self.assertEqual(seen[-1], ("hide_overlay", ""))
        self.backend.disable()
        self.activate(transport, options={"activation_token": "stale"})
        self.assertEqual(len(seen), 2)

    def test_invalid_activation_tokens_do_not_leak_or_block_approved_action(self):
        seen = []
        self.backend._on_action = lambda _action: seen.append(self.backend.activation_token)
        transport = self.bind()
        for token in (None, 123, "a" * 4097, "a\0b", "a\nb", "a\x7fb", "a\x85b"):
            self.activate(transport, options={"activation_token": token})
        self.assertEqual(seen, [""] * 7)
        self.activate(transport, options={"activation_token": "a" * 4096})
        self.assertEqual(len(seen[-1]), 4096)

    def test_token_clears_when_action_raises_or_disables_session(self):
        transport = self.bind()
        def fail(_action):
            self.assertEqual(self.backend.activation_token, "token")
            raise RuntimeError("action failure")
        self.backend._on_action = fail
        with self.assertRaises(RuntimeError):
            self.activate(transport, options={"activation_token": "token"})
        self.assertEqual(self.backend.activation_token, "")
        self.backend._on_action = lambda _action: self.backend.disable()
        self.activate(transport, options={"activation_token": "token"})
        self.assertEqual(self.backend.activation_token, "")


class Variant:
    def __init__(self, signature, value):
        self.signature, self.value = signature, value

    def unpack(self):
        def unpack(value):
            if isinstance(value, Variant):
                return value.unpack()
            if isinstance(value, dict):
                return {key: unpack(item) for key, item in value.items()}
            if isinstance(value, (tuple, list)):
                return type(value)(unpack(item) for item in value)
            return value
        return unpack(self.value)


class FakeGLib:
    Variant = Variant
    class VariantType:
        @staticmethod
        def new(value):
            return value
    class Error(Exception):
        def __init__(self, message, remote_name=""):
            super().__init__(message)
            self.remote_name = remote_name

    def __init__(self):
        self.timers, self.idle = {}, []
        self.serial = 0

    def timeout_add_seconds(self, seconds, callback, *args):
        self.serial += 1
        self.timers[self.serial] = (seconds, callback, args)
        return self.serial

    def source_remove(self, source):
        self.timers.pop(source, None)

    def fire(self, source):
        _seconds, callback, args = self.timers.pop(source)
        return callback(*args)

    def idle_add(self, callback, *args):
        self.idle.append((callback, args))


class FakeConnection:
    def __init__(self):
        self.calls, self.subscriptions, self.signals = [], {}, {}
        self.serial = 0
        self.closed = False

    def call(self, *args):
        self.calls.append(args)

    def reply(self, index, value=None, error=None):
        call = self.calls[index]
        call[-2](self, error if error else Variant(call[5], value), call[-1])

    def call_finish(self, result):
        if isinstance(result, Exception):
            raise result
        return result

    def signal_subscribe(self, *args):
        self.serial += 1
        self.subscriptions[self.serial] = args
        return self.serial

    def signal_unsubscribe(self, subscription):
        self.subscriptions.pop(subscription)

    def emit(self, sender, interface, member, path, args):
        for source, intf, name, obj, arg0, _flags, callback, data in list(self.subscriptions.values()):
            if ((source is None or source == sender) and (intf is None or intf == interface)
                    and (name is None or name == member) and (obj is None or obj == path)
                    and (arg0 is None or args[0] == arg0)):
                callback(self, sender, path, interface, member, Variant("", args), data)

    def get_unique_name(self):
        return ":1.42"

    def set_exit_on_close(self, value):
        self.exit_on_close = value

    def connect(self, name, callback):
        self.signals[name] = callback

    def is_closed(self):
        return self.closed

    def close(self, *_args):
        self.closed = True


class FakeGio:
    class Cancellable:
        cancelled = False
        def cancel(self):
            self.cancelled = True
    class DBusConnectionFlags:
        AUTHENTICATION_CLIENT = 1
        MESSAGE_BUS_CONNECTION = 2
    class DBusCallFlags:
        NONE = 0
    class DBusSignalFlags:
        NONE = 0
    class BusType:
        SESSION = 2
    class DBusError:
        @staticmethod
        def get_remote_error(error):
            return error.remote_name

    def __init__(self):
        self.connections = []
        owner = self
        class DBusConnection:
            @staticmethod
            def new_for_address(*args):
                owner.connections.append(args)
            @staticmethod
            def new_for_address_finish(result):
                if isinstance(result, Exception):
                    raise result
                return result
        self.DBusConnection = DBusConnection


class TransportTests(unittest.TestCase):
    OWNER = ":1.99"

    def setUp(self):
        self.gio, self.glib = FakeGio(), FakeGLib()
        self.connection = FakeConnection()
        self.ready, self.events, self.errors = [], [], []
        self.portal = P.GioPortal(P.APP_ID, gio=self.gio, glib=self.glib)

    def connect(self):
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/private-test-only"}):
            self.portal.start(self.ready.append, lambda name, args: self.events.append((name, args)), self.errors.append)
        self.assertEqual(len(self.gio.connections), 1)
        self.gio.connections[0][-2](None, self.connection, None)
        return self.connection

    def owner(self):
        connection = self.connect()
        connection.reply(0, (1,))
        connection.reply(1, (self.OWNER,))
        return connection

    def running(self, registry_error=None):
        connection = self.owner()
        connection.reply(2, (), error=registry_error)
        if not self.errors:
            connection.reply(3, (Variant("u", 2),))
        return connection

    def request(self, method="CreateSession", args=()):
        results = []
        self.portal.request(method, args, lambda result, error: results.append((result, error)))
        handle = next(reversed(self.portal._requests))
        return handle, results, len(self.connection.calls) - 1

    def response(self, handle, code, result, sender=None):
        self.connection.emit(sender or self.OWNER, P.REQUEST, "Response", handle, (code, result))

    def session_result(self, handle):
        return {"session_handle": self.portal._requests[handle]["session"]}

    def test_registry_precedes_all_portal_calls_on_owned_async_connection(self):
        connection = self.running()
        self.assertEqual([call[3] for call in connection.calls], ["StartServiceByName", "GetNameOwner", "Register", "Get"])
        self.assertEqual(connection.calls[2][0:4], (self.OWNER, P.PATH, P.REGISTRY, "Register"))
        self.assertEqual(connection.calls[2][4].unpack(), (P.APP_ID, {}))
        self.assertEqual(connection.calls[3][4].unpack(), (P.GLOBAL, "version"))
        self.assertFalse(connection.exit_on_close)
        self.assertEqual(self.ready, [2])
        self.assertEqual(self.glib.timers, {})
        self.assertTrue(all(call[7] == 5000 for call in connection.calls))

    def test_only_absent_registry_interface_allows_legacy_fallback(self):
        for name in P.UNSUPPORTED_ERRORS:
            self.setUp()
            self.running(FakeGLib.Error("legacy", name))
            self.assertEqual(self.ready, [2])
        for name in ("org.freedesktop.DBus.Error.AccessDenied", "org.freedesktop.portal.Error.Failed"):
            self.setUp()
            connection = self.running(FakeGLib.Error("denied", name))
            self.assertEqual(self.errors[-1].state, "identity")
            self.assertEqual(len(connection.calls), 3)
            self.assertTrue(connection.closed)

    def test_missing_global_interface_is_not_reported_available(self):
        connection = self.owner()
        connection.reply(2, ())
        connection.reply(3, error=FakeGLib.Error("missing", "org.freedesktop.DBus.Error.UnknownInterface"))
        self.assertEqual(self.ready, [])
        self.assertEqual(self.errors[-1].state, "unavailable")

    def test_response_before_method_reply_waits_and_is_delivered_once(self):
        self.running()
        handle, results, index = self.request()
        expected = self.session_result(handle)
        self.response(handle, 0, expected)
        self.assertEqual(results, [])
        self.connection.reply(index, (handle,))
        self.response(handle, 0, expected)
        self.assertEqual(results, [(expected, None)])
        self.assertNotIn(handle, self.portal._requests)
        self.assertEqual(self.glib.timers, {})

    def test_subscribe_before_call_and_unpredictable_sender_scoped_handle(self):
        self.running()
        old_call = self.connection.call
        seen = []
        def inspect(*args):
            seen.append(any(subscription[2] == "Response" for subscription in self.connection.subscriptions.values()))
            old_call(*args)
        self.connection.call = inspect
        handle, _results, index = self.request()
        token = self.connection.calls[index][4].unpack()[0]["handle_token"]
        self.assertEqual(handle, P.PATH + "/request/1_42/" + token)
        self.assertRegex(token, r"^floaty_[0-9a-f]{32}$")
        another, _results, _index = self.request()
        self.assertNotEqual(handle, another)
        self.assertEqual(seen, [True, True])

    def test_wrong_request_handle_and_wrong_session_fail_closed(self):
        self.running()
        handle, results, index = self.request()
        self.response(handle, 0, self.session_result(handle))
        self.connection.reply(index, (handle + "wrong",))
        self.assertIn("request handle", str(results[0][1]))
        handle, results, index = self.request()
        self.connection.reply(index, (handle,))
        self.response(handle, 0, {"session_handle": P.PATH + "/session/1_42/unrequested"})
        self.assertIn("session", str(results[0][1]))

    def test_cancellation_denial_invalid_result_and_method_failure_cleanup(self):
        self.running()
        for code, result, state in ((1, {}, "cancelled"), (2, {}, "error"), (0, [], "error")):
            handle, results, index = self.request()
            self.connection.reply(index, (handle,))
            self.response(handle, code, result)
            self.assertEqual(results[0][1].state, state)
            self.assertEqual(self.connection.calls[-1][1:4], (handle, P.REQUEST, "Close"))
            self.assertEqual(self.portal._requests, {})
        handle, results, index = self.request()
        self.connection.reply(index, error=RuntimeError("method failed"))
        self.assertIn("method failed", str(results[0][1]))

    def test_timeout_closes_request_and_rejects_already_queued_callbacks(self):
        self.running()
        handle, results, index = self.request()
        pending = self.portal._requests[handle]
        subscription = self.connection.subscriptions[pending["subscription"]]
        self.assertEqual(self.glib.timers[pending["timer"]][0], 15)
        self.assertFalse(self.glib.fire(pending["timer"]))
        self.assertIn("timed out", str(results[0][1]))
        subscription[-2](self.connection, self.OWNER, handle, P.REQUEST, "Response", Variant("", (0, {})), None)
        self.connection.reply(index, (handle,))
        self.portal._request_timeout(handle)
        self.portal._complete(handle, {}, None)
        self.portal._finish_response(handle)
        self.assertEqual(len(results), 1)

    def test_bind_wire_signature_nested_variants_and_permission_deadline(self):
        self.running()
        session = P.PATH + "/session/1_42/valid"
        handle, results, index = self.request("BindShortcuts", (session, (("hide_overlay", "Hide panel", "CTRL+ALT+h"),), "x11:123"))
        call = self.connection.calls[index]
        self.assertEqual(call[4].signature, "(oa(sa{sv})sa{sv})")
        unpacked = call[4].unpack()
        self.assertEqual(unpacked[:3], (session, [("hide_overlay", {"description": "Hide panel", "preferred_trigger": "CTRL+ALT+h"})], "x11:123"))
        self.assertEqual(self.glib.timers[self.portal._requests[handle]["timer"]][0], 120)
        self.connection.reply(index, (handle,))
        self.response(handle, 0, {"shortcuts": []})
        self.assertEqual(results, [({"shortcuts": []}, None)])

    def test_list_configure_and_closed_transport_wire_contracts(self):
        self.running()
        session = P.PATH + "/session/1_42/valid"
        handle, results, index = self.request("ListShortcuts", (session,))
        self.assertEqual(self.connection.calls[index][4].signature, "(oa{sv})")
        self.assertEqual(self.connection.calls[index][4].unpack()[0], session)
        self.connection.reply(index, (handle,))
        self.response(handle, 0, {"shortcuts": []})
        self.assertEqual(results, [({"shortcuts": []}, None)])
        configured = []
        self.portal.configure(session, "", configured.append)
        index = len(self.connection.calls) - 1
        self.assertEqual(self.connection.calls[index][4].signature, "(osa{sv})")
        self.assertEqual(self.connection.calls[index][4].unpack(), (session, "", {}))
        self.connection.reply(index, ())
        self.assertEqual(configured, [None])
        self.portal.close()
        count = len(self.connection.calls)
        self.portal.configure(session, "", configured.append)
        self.portal.request("CreateSession", (), lambda *_args: self.fail("closed callback"))
        self.assertEqual(len(self.connection.calls), count)

    def test_owner_restart_closes_sessions_without_automatic_reprompt(self):
        self.running()
        session = P.PATH + "/session/1_42/valid"
        self.portal.watch_session(session)
        self.connection.emit(P.DBUS, P.DBUS, "NameOwnerChanged", P.DBUS_PATH, (P.BUS, self.OWNER, ":1.100"))
        self.assertEqual(self.errors[-1].state, "disconnected")
        self.assertTrue(self.connection.closed)
        self.assertEqual(self.connection.calls[-1][1:4], (session, P.SESSION, "Close"))
        self.assertEqual(len(self.gio.connections), 1)

    def test_startup_owner_change_rejects_stale_lookup_before_registry(self):
        connection = self.connect()
        connection.reply(0, (1,))
        connection.emit(P.DBUS, P.DBUS, "NameOwnerChanged", P.DBUS_PATH, (P.BUS, self.OWNER, ":1.100"))
        connection.reply(1, (self.OWNER,))
        self.assertEqual(self.errors[-1].state, "disconnected")
        self.assertEqual([call[3] for call in connection.calls], ["StartServiceByName", "GetNameOwner"])

    def test_startup_matching_activation_owner_is_registered(self):
        connection = self.connect()
        connection.emit(P.DBUS, P.DBUS, "NameOwnerChanged", P.DBUS_PATH, (P.BUS, "", self.OWNER))
        connection.reply(0, (1,))
        connection.reply(1, (self.OWNER,))
        self.assertEqual(connection.calls[-1][3], "Register")
        self.assertEqual(self.errors, [])

    def test_sender_spoofing_cannot_activate_close_or_complete_requests(self):
        self.running()
        session = P.PATH + "/session/1_42/valid"
        self.portal.watch_session(session)
        handle, results, index = self.request()
        pending = self.portal._requests[handle]
        response_callback = self.connection.subscriptions[pending["subscription"]][-2]
        response_callback(self.connection, ":1.666", handle, P.REQUEST, "Response", Variant("", (0, self.session_result(handle))), None)
        self.connection.reply(index, (handle,))
        self.assertEqual(results, [])
        self.portal._global_signal(self.connection, ":1.666", P.PATH, P.GLOBAL, "Activated", Variant("", (session, "hide_overlay", 1, {})))
        self.portal._global_signal(self.connection, self.OWNER, P.PATH, P.GLOBAL, "Unexpected", Variant("", ()))
        self.portal._owner_changed(self.connection, ":1.666", P.DBUS_PATH, P.DBUS, "NameOwnerChanged", Variant("", (P.BUS, self.OWNER, "")))
        self.portal._owner_changed(self.connection, P.DBUS, P.DBUS_PATH, P.DBUS, "NameOwnerChanged", Variant("", ("different.name", self.OWNER, "")))
        for subscription in self.connection.subscriptions.values():
            if subscription[2] == "Closed":
                subscription[-2](self.connection, ":1.666", session, P.SESSION, "Closed", Variant("", ()), None)
        self.assertEqual(self.events, [])
        self.assertEqual(self.errors, [])
        self.connection.emit(self.OWNER, P.GLOBAL, "Activated", P.PATH, (session, "hide_overlay", 1, {}))
        self.assertEqual(self.events, [("Activated", (session, "hide_overlay", 1, {}))])
        self.connection.emit(self.OWNER, P.SESSION, "Closed", session, ())
        self.assertEqual(self.events[-1], ("Closed", (session,)))

    def test_close_cancels_pending_requests_sessions_and_late_replies(self):
        self.running()
        session = P.PATH + "/session/1_42/valid"
        self.portal.watch_session(session)
        handle, results, index = self.request()
        self.portal.close()
        self.portal.close()
        self.connection.reply(index, (handle,))
        self.assertEqual(results, [])
        self.assertEqual(self.portal._requests, {})
        self.assertEqual(self.connection.subscriptions, {})
        self.assertEqual(self.glib.timers, {})
        self.assertTrue(self.portal._cancel.cancelled)
        self.assertTrue(self.connection.closed)
        closes = {(call[1], call[2]) for call in self.connection.calls if call[3] == "Close"}
        self.assertEqual(closes, {(handle, P.REQUEST), (session, P.SESSION)})

    def test_startup_timeout_closes_a_late_connection(self):
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/private-test-only"}):
            self.portal.start(self.ready.append, lambda *_args: None, self.errors.append)
        self.assertEqual(self.glib.timers[self.portal._startup_timer][0], 10)
        self.glib.fire(self.portal._startup_timer)
        self.gio.connections[0][-2](None, self.connection, None)
        self.assertTrue(self.connection.closed)
        self.assertEqual(self.connection.calls, [])
        self.assertEqual(len(self.errors), 1)

    def test_connection_constructor_failure_is_reported_once(self):
        with mock.patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/private-test-only"}):
            self.portal.start(self.ready.append, lambda *_args: None, self.errors.append)
        self.gio.connections[0][-2](None, RuntimeError("connection failed"), None)
        self.assertEqual(len(self.errors), 1)
        self.assertEqual(self.glib.timers, {})
        self.portal._fail(P.PortalError("late"))
        self.assertEqual(len(self.errors), 1)

    def test_service_start_and_owner_lookup_fail_without_registering(self):
        for index in (0, 1):
            self.setUp()
            connection = self.connect()
            if index:
                connection.reply(0, (1,))
            connection.reply(index, error=FakeGLib.Error("service unavailable", "org.freedesktop.DBus.Error.ServiceUnknown"))
            self.assertEqual(len(self.errors), 1)
            self.assertNotIn("Register", [call[3] for call in connection.calls])

    def test_closed_signal_does_not_report_a_second_failure(self):
        self.running()
        self.connection.closed = True
        self.connection.signals["closed"](self.connection, True, None)
        self.connection.signals["closed"](self.connection, True, None)
        self.assertEqual([error.state for error in self.errors], ["disconnected"])

    def test_unknown_request_does_not_create_pending_state(self):
        self.running()
        with self.assertRaises(ValueError):
            self.portal.request("Unexpected", (), lambda *_args: None)
        self.assertEqual(self.portal._requests, {})
        self.assertEqual(self.glib.timers, {})

    def test_sync_call_setup_failure_uses_the_async_error_contract(self):
        self.running()
        callback = []
        self.connection.call = mock.Mock(side_effect=RuntimeError("call setup failed"))
        self.portal.configure(P.PATH + "/session/1_42/a", "", callback.append)
        self.assertEqual(str(callback[0]), "call setup failed")

    def test_address_resolution_happens_on_worker_and_connect_on_dispatch(self):
        completed = threading.Event()
        threads = []
        def resolve(_bus, _cancel):
            threads.append(threading.get_ident())
            return "unix:path=/private-test-only"
        self.gio.dbus_address_get_for_bus_sync = resolve
        def schedule(callback, *args):
            self.glib.idle.append((callback, args))
            completed.set()
        self.glib.idle_add = schedule
        with mock.patch.dict(os.environ, {}, clear=True):
            self.portal.start(self.ready.append, lambda *_args: None, self.errors.append)
        self.assertTrue(completed.wait(2))
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertEqual(self.gio.connections, [])
        callback, args = self.glib.idle.pop()
        self.assertFalse(callback(*args))
        self.assertEqual(self.gio.connections[0][0], "unix:path=/private-test-only")

    def test_address_resolution_error_and_late_closed_result(self):
        self.portal._ready, self.portal._event, self.portal._failed = self.ready.append, lambda *_args: None, self.errors.append
        self.assertFalse(self.portal._resolved(None, P.PortalError("no session bus")))
        self.assertEqual(str(self.errors[0]), "no session bus")
        self.assertFalse(self.portal._resolved("unix:path=/private-test-only", None))
        self.assertEqual(self.gio.connections, [])

    def test_address_connect_error_is_reported_without_throwing_from_idle(self):
        self.portal._ready, self.portal._event, self.portal._failed = self.ready.append, lambda *_args: None, self.errors.append
        self.portal._connect = mock.Mock(side_effect=RuntimeError("could not connect"))
        self.assertFalse(self.portal._resolved("unix:path=/private-test-only", None))
        self.assertEqual(str(self.errors[0]), "could not connect")


class PortalAcceleratorTests(unittest.TestCase):
    def test_xdg_xkb_keys_and_physical_super(self):
        expected = {"enter": "Return", "escape": "Escape", "backspace": "BackSpace", "tab": "Tab",
                    "left": "Left", "right": "Right", "up": "Up", "down": "Down", "equals": "equal",
                    "comma": "comma", "period": "period", "slash": "slash", "semicolon": "semicolon",
                    "apostrophe": "apostrophe", "minus": "minus", "space": "space", "f24": "F24", "s": "s", "1": "1"}
        for key, portal in expected.items():
            self.assertEqual(S.Accelerator.parse("ctrl+alt+shift+meta+" + key).as_portal(), "CTRL+ALT+SHIFT+LOGO+" + portal)
        self.assertEqual(S.Accelerator.parse("meta+q").as_portal(), "LOGO+q")
        self.assertEqual(len([S.Accelerator.parse(value).as_portal() for value in S.DEFAULT_BINDINGS.values()]), 19)

    def test_platform_notes_request_approval_without_claiming_registered_keys(self):
        for platform in ("x11", "wayland", "unknown"):
            note = S.platform_note(platform)
            self.assertIn("approval", note)
            self.assertIn("Enable desktop shortcuts", note)


if __name__ == "__main__":
    unittest.main()
