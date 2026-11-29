"""Owned-window metadata is the only source of panel identity evidence."""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

UI = Path(__file__).resolve().parents[1] / "apps/socket_stream_desktop/ui"
if str(UI) not in sys.path:
    sys.path.insert(0, str(UI))
import panel_identity as identity


class PanelIdentityTests(unittest.TestCase):
    def response(self, text, code=0):
        return SimpleNamespace(returncode=code, stdout=text)

    def valid(self, instance="instance", wm_class="socket_stream_overlay", pid=123):
        return f'_NET_WM_PID(CARDINAL) = {pid}\nWM_CLASS(STRING) = "{instance}", "{wm_class}"\n'

    def test_only_owned_xid_is_queried_with_a_short_deadline(self):
        run = Mock(return_value=self.response(self.valid()))
        self.assertTrue(identity.read_panel_identity(0xABC, 123, run=run, which=lambda _: "/fixture/xprop"))
        run.assert_called_once_with(
            ["/fixture/xprop", "-id", "0xabc", "_NET_WM_PID", "WM_CLASS"], timeout=0.4)

    def test_instance_does_not_substitute_for_the_compositor_class(self):
        run = Mock(return_value=self.response(self.valid(instance="socket_stream_overlay", wm_class="Other")))
        self.assertFalse(identity.read_panel_identity(7, 123, run=run, which=lambda _: "/fixture/xprop"))

    def test_missing_native_handle_or_pid_never_launches_a_probe(self):
        for xid, pid in ((None, 123), (True, 123), (0, 123), (-1, 123), (2**32, 123),
                         (7, None), (7, True), (7, 0), (7, 2**31)):
            with self.subTest(xid=xid, pid=pid):
                run, which = Mock(), Mock()
                self.assertIsNone(identity.read_panel_identity(xid, pid, run=run, which=which))
                run.assert_not_called()
                which.assert_not_called()

    def test_unowned_ambiguous_and_malformed_properties_remain_unknown(self):
        values = (
            self.valid(pid=456), "", self.valid() + '_NET_WM_PID(CARDINAL) = 123\n',
            self.valid() + 'WM_CLASS(STRING) = "other", "Other"\n',
            '_NET_WM_PID(CARDINAL) = 123\nWM_CLASS(STRING) = "one"\n',
            '_NET_WM_PID(CARDINAL) = 123\nWM_CLASS(STRING) = __import__("os")\n',
            self.valid() + "x" * 4096, None,
        )
        for text in values:
            with self.subTest(text_type=type(text).__name__):
                run = Mock(return_value=self.response(text))
                self.assertIsNone(identity.read_panel_identity(7, 123, run=run, which=lambda _: "/fixture/xprop"))

    def test_missing_tool_process_failure_and_timeout_remain_unknown(self):
        run = Mock()
        self.assertIsNone(identity.read_panel_identity(7, 123, run=run, which=lambda _: None))
        run.assert_not_called()
        self.assertIsNone(identity.read_panel_identity(7, 123, run=Mock(return_value=self.response(self.valid(), 1)),
                                                     which=lambda _: "/fixture/xprop"))
        for error in (OSError("fixture"), subprocess.TimeoutExpired("fixture", 0.4)):
            self.assertIsNone(identity.read_panel_identity(7, 123, run=Mock(side_effect=error),
                                                         which=lambda _: "/fixture/xprop"))


if __name__ == "__main__":
    unittest.main()
