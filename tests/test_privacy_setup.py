"""Cross-platform answer-window privacy setup entry point.

Every test here reads repository files only, so they are platform-neutral and
run on all CI operating systems. Live behavior (the CLI subcommand, the
capture-rule delegation) is covered by the Rust tests in
`crates/socket_stream_core/src/privacy_setup.rs`, which are labelled per
platform (`live_linux_*` runs only on Linux and never mutates the host).
"""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def read(relative: str) -> str:
    return (ROOT / relative).read_text()


class PrivacySetupEntryPointTests(unittest.TestCase):
    def test_cli_dispatches_and_documents_privacy_setup(self):
        main = read("apps/socket_stream/src/main.rs")
        self.assertIn('"privacy-setup"', main)
        self.assertIn("privacy-setup [--install] [--json]", main)
        self.assertIn("SetupMode::Install", main)
        self.assertIn("privacy_setup::report(mode)", main)

    def test_core_module_routes_linux_to_the_capture_rule_cli(self):
        src = read("crates/socket_stream_core/src/privacy_setup.rs")
        self.assertIn("capture_rules.py", src)
        self.assertIn('"--json"', src)
        self.assertIn("system_python()", src)
        # Both canonical actions of the Linux CLI are reachable.
        self.assertIn('SetupMode::Status => "status"', src)
        self.assertIn('SetupMode::Install => "install"', src)

    def test_windows_and_other_platforms_report_truthful_unsupported(self):
        src = read("crates/socket_stream_core/src/privacy_setup.rs")
        self.assertIn("WDA_EXCLUDEFROMCAPTURE", src)
        self.assertIn("docs/PLATFORM-RUNTIME-STATUS.md", src)
        self.assertIn("Nothing was installed or changed", src)
        # Unsupported platforms must never be offered a setup command.
        self.assertIn('HostPlatform::Windows => unsupported_report("windows")', src)
        self.assertIn("supported: false", src)

    def test_verified_null_means_not_checkable_not_verified(self):
        src = read("crates/socket_stream_core/src/privacy_setup.rs")
        self.assertIn('never "verified"', src)
        # macOS exclusion can only be proven by a real share.
        self.assertIn("verified: None", src)

    def test_macos_install_script_reports_privacy_after_install(self):
        build = read("scripts/build-macos-app.sh")
        self.assertIn('privacy-setup --install', build)
        self.assertIn(
            '"$INSTALL_DIR/$APP_NAME.app/Contents/MacOS/socket_stream" privacy-setup --install',
            build,
        )
        package = read("scripts/package-macos.sh")
        self.assertIn("privacy-setup --install", package)
        self.assertIn('SOCKET_STREAM_INSTALL_DIR="$STAGING"', package)
        # The packaging gate keeps the existing GUI self-test first.
        self.assertLess(package.index("--self-test"), package.index("privacy-setup"))

    def test_macos_self_test_asserts_the_shipped_sharing_type(self):
        swift = read("apps/socket_stream_desktop/ui/mac-app.swift")
        self.assertIn(
            "stealthAnswer.panel.sharingType == NSWindow.SharingType.none", swift
        )
        self.assertIn(
            "AnswerPanel().panel.sharingType == NSWindow.SharingType.none", swift
        )
        # The runtime mechanism itself is unchanged: setStealth still maps to .none.
        self.assertIn("panel.sharingType = value ? .none : .readOnly", swift)

    def test_docs_and_readme_describe_the_setup_entry_point(self):
        stealth = read("docs/STEALTH-OVERLAY.md")
        self.assertIn("## 8. Cross-platform setup entry point", stealth)
        self.assertIn("privacy-setup", stealth)
        self.assertIn("real screen share", stealth)
        readme = read("README.md")
        self.assertIn("privacy-setup", readme)

    def test_linux_install_scripts_are_not_touched_by_this_feature(self):
        # Linux capture-rule tooling belongs to the parallel agent; the entry
        # point only invokes its documented CLI instead of editing it.
        src = read("crates/socket_stream_core/src/privacy_setup.rs")
        self.assertNotIn("install-linux-desktop.sh", src)
        self.assertNotIn("overlay_guard.py", src)


if __name__ == "__main__":
    unittest.main()
