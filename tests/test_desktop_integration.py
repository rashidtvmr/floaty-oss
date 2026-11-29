"""Managed desktop identity and opt-in storage; no desktop capture is launched."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

UI = Path(__file__).resolve().parents[1] / "apps/socket_stream_desktop/ui"
with mock.patch.object(sys, "path", [str(UI), *sys.path]):
    import desktop_integration as D
    import shortcuts as S


class DesktopEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "app root"
        self.root.mkdir()
        self.script = self.root / "linux-gtk.py"
        self.script.write_text("# harmless fixture\n", encoding="utf-8")
        self.cli = self.root / "socket_stream"
        self.cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.cli.chmod(0o700)
        self.python = self.base / "venv-python"
        self.python.symlink_to(sys.executable)
        self.applications = self.base / "applications"
        self.config = self.base / "config.json"

    def ensure(self, **kwargs):
        return D.ensure_desktop_entry(kwargs.pop("python", self.python), kwargs.pop("script", self.script),
                                      kwargs.pop("root", self.root), kwargs.pop("cli", self.cli),
                                      applications_dir=kwargs.pop("applications_dir", self.applications), **kwargs)

    def test_entry_is_idempotent_private_and_preserves_venv_interpreter_path(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "should-never-be-saved"}):
            target = self.ensure()
        self.assertEqual(target.name, D.APP_ID + ".desktop")
        before = target.stat()
        text = target.read_text(encoding="utf-8")
        self.assertIn('"' + str(self.python) + '"', text)
        self.assertNotIn("should-never-be-saved", text)
        self.assertIn("SOCKET_STREAM_HOME=", text)
        self.assertIn("SOCKET_STREAM_CLI=", text)
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o600)
        self.assertEqual(self.ensure(), target)
        self.assertEqual(target.stat().st_ino, before.st_ino)

    def test_valid_unmanaged_user_entry_is_preserved(self):
        self.applications.mkdir()
        target = self.applications / (D.APP_ID + ".desktop")
        text = "[Desktop Entry]\nType=Application\nName=My Floaty\nExec=/custom/launcher\n"
        target.write_text(text, encoding="utf-8")
        self.assertEqual(self.ensure(), target)
        self.assertEqual(target.read_text(), text)

    def test_only_matching_managed_entry_is_updated(self):
        target = self.ensure()
        other = self.applications / "other.desktop"
        other.write_text("keep", encoding="utf-8")
        new_script = self.root / "new.py"
        new_script.write_text("# new fixture\n", encoding="utf-8")
        self.ensure(script=new_script)
        self.assertIn(str(new_script), target.read_text())
        self.assertEqual(other.read_text(), "keep")

    def test_symlink_nonregular_invalid_and_oversize_targets_are_refused(self):
        self.applications.mkdir()
        target = self.applications / (D.APP_ID + ".desktop")
        target.symlink_to(self.script)
        with self.assertRaises(S.ShortcutError):
            self.ensure()
        self.assertTrue(target.is_symlink())
        target.unlink()
        target.mkdir()
        with self.assertRaises(S.ShortcutError):
            self.ensure()
        target.rmdir()
        for data in (b"not-a-desktop-entry", b"x" * 65537, b"\xff"):
            target.write_bytes(data)
            with self.assertRaises((ValueError, UnicodeDecodeError)):
                self.ensure()
            self.assertEqual(target.read_bytes(), data)

    def test_relative_missing_nonexecutable_and_control_paths_are_refused(self):
        for kwargs in ({"python": "relative"}, {"script": self.base / "absent"},
                       {"root": self.base / "absent"}, {"cli": self.script},
                       {"applications_dir": "relative"}):
            with self.assertRaises(ValueError):
                self.ensure(**kwargs)
        for value in ("/path\nnext", "/path\x7fnext", "/path\x85next"):
            with self.assertRaises(ValueError):
                D._exec_argument(value)

    def test_default_directory_obeys_xdg_data_home(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.base / "data")}):
            target = D.ensure_desktop_entry(self.python, self.script, self.root, self.cli)
        self.assertEqual(target.parent, self.base / "data" / "applications")

    def test_opt_in_merges_with_shortcuts_and_unrelated_preferences(self):
        self.assertFalse(D.load_desktop_shortcuts_enabled(self.config))
        before = {"desktop": {"appearance": {"opacity": 0.8}}, "shortcuts": {
            "bindings": {"hide_overlay": "ctrl+h"}, "future": "preserve", "enabled": True}}
        self.config.write_text(json.dumps(before), encoding="utf-8")
        self.assertEqual(D.save_desktop_shortcuts_enabled(True, path=self.config), self.config)
        self.assertTrue(D.load_desktop_shortcuts_enabled(self.config))
        after = json.loads(self.config.read_text())
        expected = json.loads(json.dumps(before))
        expected["shortcuts"]["desktop_enabled"] = True
        self.assertEqual(after, expected)
        D.save_desktop_shortcuts_enabled(False, path=self.config)
        self.assertFalse(D.load_desktop_shortcuts_enabled(self.config))
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        with mock.patch.dict(os.environ, {"SOCKET_STREAM_CONFIG": str(self.base / "default.json")}):
            D.save_desktop_shortcuts_enabled(True)
            self.assertTrue(D.load_desktop_shortcuts_enabled())

    def test_invalid_config_and_nonboolean_opt_in_are_never_replaced(self):
        for data in ("invalid", "[]", '{"shortcuts": []}', '{"shortcuts":{"desktop_enabled":1}}'):
            self.config.write_text(data, encoding="utf-8")
            with self.assertRaises((ValueError, S.ShortcutError)):
                D.load_desktop_shortcuts_enabled(self.config)
            if "desktop_enabled" not in data:
                with self.assertRaises((ValueError, S.ShortcutError)):
                    D.save_desktop_shortcuts_enabled(False, path=self.config)
            self.assertEqual(self.config.read_text(), data)
        for enabled in (1, 0, None, "true"):
            with self.assertRaises(ValueError):
                D.save_desktop_shortcuts_enabled(enabled, path=self.config)

    def gio_python(self):
        python = Path("/usr/bin/python3")
        if not python.is_file():
            self.skipTest("System Python with Gio is unavailable")
        result = subprocess.run([str(python), "-c", "from gi.repository import Gio"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode:
            self.skipTest("System Python Gio is unavailable")
        return python

    def test_real_gio_parses_managed_application_identity(self):
        python = self.gio_python()
        target = self.ensure()
        code = ("import json,sys; from gi.repository import Gio; "
                "app=Gio.DesktopAppInfo.new_from_filename(sys.argv[1]); "
                "assert app is not None; print(json.dumps([app.get_id(),app.get_name(),app.get_executable()]))")
        result = subprocess.run([str(python), "-c", code, str(target)], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [D.APP_ID + ".desktop", "Floaty OSS", "/usr/bin/env"])

    def test_real_gio_launch_round_trip_preserves_literal_paths_without_a_shell(self):
        system_python = self.gio_python()
        special = ' app "quote" $dollar `tick` \\back %percent '
        root = self.base / special
        root.mkdir()
        script = root / (special + ".py")
        cli = root / (special + "cli")
        cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cli.chmod(0o700)
        python = self.base / (special + "python")
        python.symlink_to(system_python)
        output = root / "result.json"
        script.write_text("import json,os,pathlib,sys\npathlib.Path(__file__).with_name('result.json').write_text("
                          "json.dumps([os.environ.get('SOCKET_STREAM_HOME'),os.environ.get('SOCKET_STREAM_CLI'),"
                          "sys.argv,sys.executable]))\n", encoding="utf-8")
        target = self.ensure(root=root, python=python, script=script, cli=cli)
        code = ("import sys; from gi.repository import Gio; "
                "app=Gio.DesktopAppInfo.new_from_filename(sys.argv[1]); "
                "assert app is not None; assert app.launch([],None)")
        env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(self.base / "no-desktop-bus"))
        result = subprocess.run([str(system_python), "-c", code, str(target)], capture_output=True,
                                text=True, timeout=5, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Gio waits for exec, not process exit. Bound the harmless fixture's output wait.
        import time
        deadline = time.monotonic() + 3
        while not output.is_file() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(output.is_file(), "Harmless launch fixture did not produce output")
        payload = json.loads(output.read_text())
        self.assertEqual(payload, [str(root), str(cli), [str(script)], str(python)])


if __name__ == "__main__":
    unittest.main()
