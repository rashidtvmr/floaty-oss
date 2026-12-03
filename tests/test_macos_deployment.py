import importlib.util
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


CHECKER = Path(__file__).resolve().parents[1] / "scripts/check-macos-deployment.py"
SPEC = importlib.util.spec_from_file_location("check_macos_deployment", CHECKER)
deployment = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deployment)


class MacOSDeploymentTests(unittest.TestCase):
    def test_parses_current_and_legacy_macos_commands_only(self):
        output = """Load command 0
      cmd LC_BUILD_VERSION
 platform IOS
    minos 27.0
Load command 1
      cmd LC_BUILD_VERSION
 platform MACOS
    minos 15.0
      sdk 27.0
Load command 2
      cmd LC_VERSION_MIN_MACOSX
  version 11.0
      sdk 13.0
"""
        self.assertEqual(list(deployment.minimums(output)), ["15.0", "11.0"])

    def test_checks_nested_runtime_even_when_app_target_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            app = bundle / "Contents/MacOS/SocketStream"
            dependency = bundle / "Contents/Resources/moonshine/Python"
            for binary in (app, dependency):
                binary.parent.mkdir(parents=True)
                binary.touch()
            (bundle / "Contents/Info.plist").write_bytes(
                plistlib.dumps({"LSMinimumSystemVersion": "15.0"})
            )

            def inspect(args, **kwargs):
                target = "15.0" if args[-1] == str(app) else "27.0"
                return deployment.subprocess.CompletedProcess(
                    args, 0, f"Load command 0\n cmd LC_BUILD_VERSION\n platform 1\n minos {target}\n"
                )

            with patch.object(deployment.subprocess, "check_output", return_value="Mach-O"), \
                 patch.object(deployment.subprocess, "run", side_effect=inspect):
                with self.assertRaisesRegex(SystemExit, r"moonshine/Python: requires macOS 27.0"):
                    deployment.main(bundle)
