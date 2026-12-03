import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/build-macos-app.sh"


class SigningPreflightTests(unittest.TestCase):
    def run_build(self, *args, identity=None):
        with tempfile.TemporaryDirectory() as tmp:
            tools = Path(tmp)
            for name, script in {
                "security": "printf '0 valid identities found\\n'",
                "cargo": "printf 'cargo reached\\n'; exit 42",
            }.items():
                path = tools / name
                path.write_text(f"#!/bin/sh\n{script}\n")
                path.chmod(0o700)
            env = dict(os.environ, PATH=f"{tmp}:/usr/bin:/bin")
            env.pop("SOCKET_STREAM_SIGNING_IDENTITY", None)
            if identity is not None:
                env["SOCKET_STREAM_SIGNING_IDENTITY"] = identity
            return subprocess.run(["/bin/sh", str(SCRIPT), "--no-install", *args],
                                  env=env, capture_output=True, text=True, timeout=10)

    def test_missing_requested_identity_stops_before_build(self):
        for result in (self.run_build("--sign-identity=Missing"), self.run_build(identity="Missing")):
            self.assertEqual(result.returncode, 1)
            self.assertIn("Requested signing identity not found", result.stderr)
            self.assertNotIn("cargo reached", result.stdout)

    def test_default_missing_identity_allows_development_build(self):
        result = self.run_build()
        self.assertEqual(result.returncode, 42)
        self.assertIn("using ad-hoc signing", result.stderr)

    def test_explicit_ad_hoc_and_empty_are_distinct(self):
        self.assertEqual(self.run_build(identity="-").returncode, 42)
        self.assertEqual(self.run_build(identity="").returncode, 2)

    @unittest.skipUnless(sys.platform == "darwin", "build uses macOS plutil")
    def test_signing_and_verification_failures_prevent_install(self):
        for failure in ("helper", "bundle", "verify"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scripts = root / "scripts"
                tools = root / "bin"
                scripts.mkdir()
                tools.mkdir()
                build = scripts / SCRIPT.name
                build.write_bytes(SCRIPT.read_bytes())
                (scripts / "macos-fixture.swift").touch()
                (root / "target/native-helpers/moonshine").mkdir(parents=True)
                for relative, body in {
                    "scripts/build-macos-helpers.sh": "exit 0",
                    "scripts/build-embedded-transcribe.sh": "exit 0",
                    "bin/cargo": "exit 0",
                    "bin/codesign": (
                        'case "$SIGN_FAILURE:$1:$2" in\n'
                        'helper:--force:--sign|bundle:--force:--deep|verify:--verify:--deep) exit 47 ;;\n'
                        'esac\nexit 0'
                    ),
                    **{f"target/native-helpers/socket_stream_{name}": "exit 0"
                       for name in ("gui", "a11y", "ocr", "system_audio", "audio_stream", "transcribe")},
                    "target/native-helpers/transcribe-model.gguf": "exit 0",
                    "target/native-helpers/transcribe-notices.txt": "exit 0",
                    "target/native-helpers/transcribe-model-license.html": "exit 0",
                    "target/release/socket_stream": "exit 0",
                }.items():
                    path = root / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(f"#!/bin/sh\n{body}\n")
                    path.chmod(0o700)
                destination = root / "install"
                env = dict(os.environ, PATH=f"{tools}:/usr/bin:/bin", SOCKET_STREAM_PROFILE="release",
                           SOCKET_STREAM_SIGNING_IDENTITY="-", SOCKET_STREAM_BUILD_PYTHON="/usr/bin/true",
                           SOCKET_STREAM_INSTALL_DIR=str(destination), SOCKET_STREAM_DIST_DIR=str(root / "dist"),
                           SIGN_FAILURE=failure)
                result = subprocess.run(["/bin/sh", str(build)], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 47, result.stderr)
                self.assertFalse(destination.exists())
                self.assertNotIn("Built ", result.stdout)
