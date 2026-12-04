import importlib.util
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/test-macos-chrome.py"
SPEC = importlib.util.spec_from_file_location("macos_chrome_fixture", SCRIPT)
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)


class BundleReaderTests(unittest.TestCase):
    def test_bundle_reader_uses_packaged_app_only_after_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bundle = root / "SocketStream.app"
            executable = bundle / "Contents/MacOS/SocketStream"
            executable.parent.mkdir(parents=True)
            executable.touch(mode=0o700)
            info = bundle / "Contents/Info.plist"
            info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "dev.socket_stream.app",
                                             "CFBundleExecutable": "SocketStream"}))
            with patch.object(fixture.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as verify:
                self.assertEqual(fixture.accessibility_command(root, bundle),
                                 [str(executable), "--socket_stream_accessibility"])
                self.assertEqual(verify.call_args.args[0],
                                 ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(bundle)])
                verify.return_value.returncode = 1
                with self.assertRaisesRegex(fixture.LabFailure, "socketstream_signature_invalid"):
                    fixture.accessibility_command(root, bundle)

    def test_wrong_bundle_is_rejected_before_signature_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            info = root / "Contents/Info.plist"
            info.parent.mkdir()
            info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "another.app", "CFBundleExecutable": "Other"}))
            with patch.object(fixture.subprocess, "run") as verify:
                with self.assertRaisesRegex(fixture.LabFailure, "not_socketstream_bundle"):
                    fixture.accessibility_command(root, root)
                verify.assert_not_called()

    def test_malformed_plist_is_reported_without_running_codesign(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            info = root / "Contents/Info.plist"
            info.parent.mkdir()
            info.write_bytes(b'<?xml version="1.0"?><plist><dict>')
            with patch.object(fixture.subprocess, "run") as verify:
                with self.assertRaisesRegex(fixture.LabFailure, "invalid_socketstream_plist"):
                    fixture.accessibility_command(root, root)
                verify.assert_not_called()
