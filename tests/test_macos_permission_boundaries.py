"""Foreground refusal and reset fixtures; never invoke real tccutil or read AX."""
import os
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AX = (ROOT / "scripts/macos-accessibility.swift").read_text()
GUI = (ROOT / "apps/socket_stream_desktop/ui/mac-app.swift").read_text()
PACKAGING = (ROOT / "scripts/build-macos-app.sh").read_text()
PLIST = PACKAGING[PACKAGING.index("<plist "):PACKAGING.index("</plist>") + 8]
BUNDLE_ID = plistlib.loads(PLIST.encode())["CFBundleIdentifier"]


class MacPermissionBoundaries(unittest.TestCase):
    def test_identity_precedes_trust_and_ax(self):
        reader = AX.split("func runMacOSAccessibility", 1)[1]
        refusal = reader.index("return 4")
        self.assertLess(reader.index("if isSocketStreamWindow("), refusal)
        self.assertLess(refusal, reader.index("AXIsProcessTrusted()"))
        self.assertLess(refusal, reader.index("AXUIElementCreateApplication"))
        self.assertIn(f'bundleID == "{BUNDLE_ID}"', AX)
        self.assertIn('environment["SOCKET_STREAM_GUI_PID"] = String(ProcessInfo.processInfo.processIdentifier)', GUI)

    def test_reset_script_reports_partial_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "tccutil"
            stub.write_text('#!/bin/sh\n[ "$2" != Accessibility ] || exit 17\n')
            stub.chmod(0o700)
            result = subprocess.run(
                ["/bin/sh", str(ROOT / "scripts/reset-macos-permissions.sh")],
                env={"PATH": directory}, capture_output=True, text=True, timeout=5,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reset ScreenCapture", result.stdout)
        self.assertIn("Accessibility", result.stderr)
        self.assertIn("status 17", result.stderr)

    @unittest.skipUnless(shutil.which("swift"), "Swift toolchain unavailable")
    def test_native_decisions_with_fake_processes(self):
        # Both functions depend only on Foundation; exercise production bodies
        # without loading the GUI entry point or requiring AppKit or TCC grants.
        def function(source, name):
            start = source.index("func " + name + "(")
            return source[start:source.index("\n}", start) + 2]

        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / "tccutil"
            stub.write_text('#!/bin/sh\n[ "$2" != Accessibility ] || exit 17\n')
            stub.chmod(0o700)
            fixture = Path(directory) / "check.swift"
            fixture.write_text("\n".join([
                "import Foundation",
                function(AX, "isSocketStreamWindow"),
                function(GUI, "resetPermissionEntries"),
                """
let id = CommandLine.arguments[1]
let tool = URL(fileURLWithPath: CommandLine.arguments[2])
precondition(isSocketStreamWindow(bundleID: id, pid: 20, guiPID: nil))
precondition(isSocketStreamWindow(bundleID: nil, pid: 20, guiPID: "20"))
for value in [nil, "2", "0", "bad"] as [String?] {
    precondition(!isSocketStreamWindow(bundleID: id + ".other", pid: 20, guiPID: value))
}
var reports: [String] = []
func reset(_ url: URL) -> Bool {
    reports.removeAll()
    return resetPermissionEntries(bundleID: id, tool: url) { reports.append($0) }
}
precondition(!reset(tool))
precondition(reports.count == 2 && reports[0].contains("status 17") && reports[1].contains("Reset ScreenCapture"))
precondition(!reset(tool.appendingPathExtension("missing")))
precondition(reports.count == 2 && reports.allSatisfy { $0.contains("Could not launch") })
precondition(reset(URL(fileURLWithPath: "/usr/bin/true")))
""",
            ]))
            subprocess.run(["swift", str(fixture), BUNDLE_ID, os.fspath(stub)],
                           check=True, timeout=120)
