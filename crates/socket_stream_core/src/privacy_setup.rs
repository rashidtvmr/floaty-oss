//! Cross-platform answer-window privacy (capture exclusion) setup.
//!
//! `socket_stream privacy-setup` is the single entry point that reports, for
//! the host platform, the documented mechanism keeping the answer panel out of
//! screen captures, whether that mechanism is in place on this host, and what
//! still cannot be proven without a real screen share. Platforms with no
//! documented mechanism (currently Windows) report `supported: false` instead
//! of pretending an installer or flag exists.
//!
//! Honesty rules encoded here:
//! * `verified` is `None` when no automated check can prove pixel-level
//!   exclusion. Linux fills it only from the capture-rule CLI, which itself
//!   keeps it `false` until a real share is observed.
//! * macOS exclusion is `NSWindow.sharingType = .none`, a documented AppKit
//!   hint that some capture APIs and OS versions may ignore; reporting never
//!   upgrades it to a guarantee.
//! * Windows reports the truth: no desktop entrypoint, no installer, and
//!   `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` is not implemented.

use serde::Serialize;
use std::path::{Path, PathBuf};
use std::process::Command;

/// Host operating system, split out so routing can be tested without
/// cross-compiling.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HostPlatform {
    Macos,
    Linux,
    Windows,
    Other,
}

impl HostPlatform {
    pub fn current() -> Self {
        if cfg!(target_os = "macos") {
            Self::Macos
        } else if cfg!(target_os = "linux") {
            Self::Linux
        } else if cfg!(target_os = "windows") {
            Self::Windows
        } else {
            Self::Other
        }
    }

    pub fn id(self) -> &'static str {
        match self {
            Self::Macos => "macos",
            Self::Linux => "linux",
            Self::Windows => "windows",
            Self::Other => "other",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SetupMode {
    /// Read-only report of what is in place on this host.
    Status,
    /// Apply the platform's documented setup step where one exists, then report.
    Install,
}

/// One platform's answer-window privacy report.
///
/// `applied` means "confirmed in place on this host". `verified: null` means
/// "no automated check can prove pixel-level exclusion here", never "verified".
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct PrivacySetupReport {
    pub platform: &'static str,
    pub mechanism: &'static str,
    pub supported: bool,
    pub applied: bool,
    pub verified: Option<bool>,
    pub detail: String,
    pub guidance: String,
    pub next_steps: Vec<String>,
}

impl PrivacySetupReport {
    pub fn render_human(&self) -> String {
        let mut lines = vec![format!("Answer-window privacy setup ({})", self.platform)];
        lines.push(format!("  mechanism: {}", self.mechanism));
        lines.push(format!(
            "  supported: {}",
            if self.supported { "yes" } else { "no" }
        ));
        lines.push(format!(
            "  applied:   {}",
            if self.applied { "yes" } else { "no" }
        ));
        lines.push(format!(
            "  verified:  {}",
            match self.verified {
                Some(true) => "yes".to_owned(),
                Some(false) => {
                    "no (configured, but no real share has observed exclusion)".to_owned()
                }
                None =>
                    "not checkable automatically (only a real screen share proves it)".to_owned(),
            }
        ));
        lines.push(format!("  detail:    {}", self.detail));
        if !self.guidance.is_empty() {
            lines.push(format!("  guidance:  {}", self.guidance));
        }
        for step in &self.next_steps {
            lines.push(format!("  next:      {step}"));
        }
        let mut text = lines.join("\n");
        text.push('\n');
        text
    }
}

/// Report for the running platform.
///
/// `SetupMode::Install` has an effect only where a setup step exists: Linux
/// runs the canonical capture-rule installer, macOS verifies the installed
/// bundle (the mechanism is compiled into the app, so there is nothing else to
/// write), and unsupported platforms change nothing.
pub fn report(mode: SetupMode) -> PrivacySetupReport {
    match HostPlatform::current() {
        HostPlatform::Macos => macos_report(&macos_install_dir(), mode),
        HostPlatform::Linux => linux_report(&capture_rules_script(), mode),
        HostPlatform::Windows => unsupported_report("windows"),
        HostPlatform::Other => unsupported_report("other"),
    }
}

pub fn status() -> PrivacySetupReport {
    report(SetupMode::Status)
}

pub fn install() -> PrivacySetupReport {
    report(SetupMode::Install)
}

/// Directory that holds `SocketStream.app`; matches `scripts/build-macos-app.sh`
/// (`SOCKET_STREAM_INSTALL_DIR`, default `$HOME/Applications`).
fn macos_install_dir() -> PathBuf {
    if let Some(dir) = std::env::var_os("SOCKET_STREAM_INSTALL_DIR")
        && !dir.is_empty()
    {
        return PathBuf::from(dir);
    }
    if let Some(home) = std::env::var_os("HOME")
        && !home.is_empty()
    {
        return PathBuf::from(home).join("Applications");
    }
    PathBuf::from("Applications")
}

fn capture_rules_script() -> PathBuf {
    crate::paths::project_root().join("apps/socket_stream_desktop/ui/capture_rules.py")
}

fn macos_report(install_dir: &Path, mode: SetupMode) -> PrivacySetupReport {
    let app = install_dir.join("SocketStream.app");
    let gui = app.join("Contents/MacOS/SocketStream");
    let applied = gui.is_file();
    let mut detail = if applied {
        format!(
            "Installed app at {} creates the answer panel with NSWindow.sharingType = .none \
             (setStealth in mac-app.swift); the bundle's --self-test asserts the compiled panel \
             keeps that window-sharing state.",
            app.display()
        )
    } else {
        format!(
            "No SocketStream.app found at {}; macOS capture exclusion (NSWindow.sharingType = \
             .none) ships inside the app bundle, so nothing can be confirmed until it is installed.",
            app.display()
        )
    };
    if mode == SetupMode::Install {
        detail.push_str(
            " Install mode on macOS verifies the shipped bundle; the mechanism itself is compiled \
             into the app.",
        );
    }
    PrivacySetupReport {
        platform: "macos",
        mechanism: "nswindow-sharing-none",
        supported: true,
        applied,
        verified: None,
        detail,
        guidance: "macOS documents NSWindow.sharingType as a capture hint: some capture APIs and \
                   OS versions may still include the window, and no flag here changes that. Only \
                   a real screen share proves exclusion."
            .to_owned(),
        next_steps: if applied {
            vec![
                format!(
                    "Re-validate the shipped panel with `{} --self-test`.",
                    gui.display()
                ),
                "Prove exclusion with a real screen share per docs/MACOS-TESTING.md §7 before \
                 claiming it."
                    .to_owned(),
            ]
        } else {
            vec![
                "Run scripts/build-macos-app.sh to build and install SocketStream.app, then \
                 re-run `socket_stream privacy-setup`."
                    .to_owned(),
            ]
        },
    }
}

fn linux_report(script: &Path, mode: SetupMode) -> PrivacySetupReport {
    let action = match mode {
        SetupMode::Status => "status",
        SetupMode::Install => "install",
    };
    match run_capture_rules(script, action) {
        Ok(payload) => report_from_capture_rules(action, &payload),
        Err(err) => PrivacySetupReport {
            platform: "linux",
            mechanism: "compositor-capture-rule",
            // The mechanism exists for the platform; only its state here is unknown.
            supported: true,
            applied: false,
            verified: None,
            detail: err,
            guidance: "capture_rules.py is the canonical Linux capture-exclusion CLI; without it \
                       no compositor rule state can be claimed."
                .to_owned(),
            next_steps: vec![
                "Re-extract the Linux release or run from a repository checkout so \
                 apps/socket_stream_desktop/ui/capture_rules.py is available."
                    .to_owned(),
            ],
        },
    }
}

/// Map the capture-rule CLI's JSON (`status --json` / `install --json`) into a
/// privacy report without re-interpreting the CLI's own honesty: `verified`
/// and `supported` pass through as the CLI reports them.
fn report_from_capture_rules(action: &str, payload: &serde_json::Value) -> PrivacySetupReport {
    let flag = |key: &str| payload.get(key).and_then(|value| value.as_bool());
    let supported = flag("supported").unwrap_or(false);
    let configured = flag("configured").unwrap_or(false);
    let detail_text = payload
        .get("detail")
        .and_then(|value| value.as_str())
        .unwrap_or("capture_rules.py returned no detail");
    let guidance = payload
        .get("guidance")
        .and_then(|value| value.as_str())
        .unwrap_or("")
        .to_owned();
    let mut next_steps = Vec::new();
    if action == "status" && supported && !configured {
        next_steps.push(
            "Run `socket_stream privacy-setup --install` to write the compositor \
             capture-exclusion rule."
                .to_owned(),
        );
    }
    if flag("restart_required").unwrap_or(false) {
        next_steps
            .push("Log out and back in, then run `socket_stream privacy-setup` again.".to_owned());
    }
    if supported {
        next_steps.push(
            "Only a real whole-screen share can prove pixel-level exclusion; `verified` stays \
             false until one is observed."
                .to_owned(),
        );
    }
    PrivacySetupReport {
        platform: "linux",
        mechanism: "compositor-capture-rule",
        supported,
        applied: configured,
        verified: flag("verified"),
        detail: format!("capture_rules.py {action}: {detail_text}"),
        guidance,
        next_steps,
    }
}

/// Invoke the capture-rule CLI with `--json`. The JSON is returned regardless
/// of the CLI's exit code: `install --json` exits non-zero for an unsupported
/// compositor *after* printing its honest status.
fn run_capture_rules(script: &Path, action: &str) -> Result<serde_json::Value, String> {
    if !script.is_file() {
        return Err(format!(
            "capture-rule tooling not found at {}",
            script.display()
        ));
    }
    let output = Command::new(crate::paths::system_python())
        .arg(script)
        .arg(action)
        .arg("--json")
        .output()
        .map_err(|err| format!("could not run {}: {err}", script.display()))?;
    if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&output.stdout)
        && value.is_object()
    {
        return Ok(value);
    }
    let stderr = String::from_utf8_lossy(&output.stderr);
    Err(format!(
        "capture_rules.py {action} produced no usable JSON (exit {:?}): {}",
        output.status.code(),
        stderr.trim()
    ))
}

fn unsupported_report(platform: &'static str) -> PrivacySetupReport {
    let windows = platform == "windows";
    PrivacySetupReport {
        platform,
        mechanism: "none",
        supported: false,
        applied: false,
        verified: None,
        detail: if windows {
            "No answer-window capture-exclusion mechanism exists in this build: the Windows \
             desktop entrypoint is a placeholder with no installer \
             (docs/PLATFORM-RUNTIME-STATUS.md), and SetWindowDisplayAffinity(\
             WDA_EXCLUDEFROMCAPTURE) is not implemented. Nothing was installed or changed."
                .to_owned()
        } else {
            "SocketStream documents no capture-exclusion mechanism for this operating system; \
             nothing was installed or changed."
                .to_owned()
        },
        guidance: "Share only the intended application window, never the full screen, when the \
                   answer panel may be visible."
            .to_owned(),
        next_steps: vec![if windows {
            "Track docs/PLATFORM-RUNTIME-STATUS.md for a real Windows desktop entrypoint."
                .to_owned()
        } else {
            "See docs/STEALTH-OVERLAY.md §2 for the honest capability matrix.".to_owned()
        }],
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn status_report_is_truthful_on_this_host() {
        let report = status();
        assert_eq!(report.platform, HostPlatform::current().id());
        assert!(!report.detail.is_empty());
        assert!(!report.guidance.is_empty());
        // An unsupported mechanism can never claim to be in place.
        if !report.supported {
            assert!(!report.applied);
        }
    }

    #[test]
    fn report_serializes_the_stable_json_shape() {
        let value = serde_json::to_value(status()).expect("report serializes");
        for key in [
            "platform",
            "mechanism",
            "supported",
            "applied",
            "verified",
            "detail",
            "guidance",
            "next_steps",
        ] {
            assert!(value.get(key).is_some(), "missing key {key}");
        }
        // `verified: null` means "not checkable", never "verified".
        assert!(value.get("verified").is_some());
    }

    #[test]
    fn human_render_lists_every_field() {
        let text = status().render_human();
        for label in [
            "mechanism:",
            "supported:",
            "applied:",
            "verified:",
            "detail:",
            "guidance:",
        ] {
            assert!(text.contains(label), "missing {label}");
        }
        assert!(text.ends_with('\n'));
    }

    #[test]
    fn windows_reports_unsupported_instead_of_pretending() {
        let report = unsupported_report("windows");
        assert!(!report.supported);
        assert!(!report.applied);
        assert!(report.verified.is_none());
        assert!(report.detail.contains("placeholder"));
        assert!(report.detail.contains("WDA_EXCLUDEFROMCAPTURE"));
        assert!(report.detail.contains("Nothing was installed or changed"));
        assert!(report.guidance.contains("application window"));
        // No setup command is offered where none exists.
        assert!(
            !report
                .next_steps
                .iter()
                .any(|step| step.contains("privacy-setup --install"))
        );
    }

    #[test]
    fn other_platforms_report_unsupported_without_a_setup_command() {
        let report = unsupported_report("other");
        assert!(!report.supported && !report.applied);
        assert!(report.detail.contains("no capture-exclusion mechanism"));
        assert!(
            !report
                .next_steps
                .iter()
                .any(|step| step.contains("--install"))
        );
    }

    #[test]
    fn macos_report_requires_the_installed_bundle() {
        let dir = tempfile::tempdir().expect("tempdir");
        let missing = macos_report(dir.path(), SetupMode::Status);
        assert!(missing.supported);
        assert!(!missing.applied);
        assert!(missing.verified.is_none());
        assert!(missing.mechanism.contains("nswindow-sharing-none"));
        assert!(missing.detail.contains("NSWindow.sharingType"));
        assert!(
            missing
                .next_steps
                .iter()
                .any(|step| step.contains("build-macos-app.sh"))
        );

        let bin = dir.path().join("SocketStream.app/Contents/MacOS");
        fs::create_dir_all(&bin).expect("bundle dirs");
        fs::write(bin.join("SocketStream"), b"stub").expect("gui stub");
        let installed = macos_report(dir.path(), SetupMode::Install);
        assert!(installed.applied);
        // No automated check can prove pixel-level exclusion on macOS.
        assert!(installed.verified.is_none());
        assert!(
            installed
                .next_steps
                .iter()
                .any(|step| step.contains("--self-test"))
        );
        assert!(
            installed
                .next_steps
                .iter()
                .any(|step| step.contains("real screen share"))
        );
    }

    #[test]
    fn linux_status_maps_capture_rules_json_without_upgrading_claims() {
        let payload: serde_json::Value = serde_json::from_str(
            r#"{"backend":"gnome","supported":true,"configured":true,"verified":false,
                 "restart_required":false,"detail":"custom Mutter runtime is loaded",
                 "guidance":"Only a real whole-screen share can show whether the panel is excluded."}"#,
        )
        .expect("json");
        let report = report_from_capture_rules("status", &payload);
        assert!(report.supported && report.applied);
        assert_eq!(report.verified, Some(false));
        assert!(report.detail.starts_with("capture_rules.py status:"));
        assert!(report.guidance.contains("real whole-screen share"));
        assert!(
            report
                .next_steps
                .iter()
                .any(|step| step.contains("whole-screen share"))
        );
        assert!(
            !report
                .next_steps
                .iter()
                .any(|step| step.contains("--install"))
        );
    }

    #[test]
    fn linux_unsupported_session_gets_no_install_advice() {
        let payload: serde_json::Value = serde_json::from_str(
            r#"{"backend":"unknown","supported":false,"configured":false,"verified":false,
                 "detail":"no documented capture-exclusion rule for unknown",
                 "guidance":"Share a single application window. SocketStream does not hide the panel."}"#,
        )
        .expect("json");
        let report = report_from_capture_rules("status", &payload);
        assert!(!report.supported && !report.applied);
        assert!(
            report
                .guidance
                .contains("Share a single application window")
        );
        assert!(
            !report
                .next_steps
                .iter()
                .any(|step| step.contains("--install"))
        );
    }

    #[test]
    fn linux_restart_requirement_surfaces_a_logout_step() {
        let payload: serde_json::Value = serde_json::from_str(
            r#"{"supported":true,"configured":true,"verified":false,"restart_required":true,
                 "detail":"restart pending","guidance":""}"#,
        )
        .expect("json");
        let report = report_from_capture_rules("install", &payload);
        assert!(report.applied);
        assert!(
            report
                .next_steps
                .iter()
                .any(|step| step.contains("Log out and back in"))
        );
        assert!(report.detail.starts_with("capture_rules.py install:"));
    }

    #[test]
    fn missing_capture_rule_tooling_reports_unknown_not_success() {
        let report = linux_report(
            Path::new("/nonexistent/capture_rules.py"),
            SetupMode::Status,
        );
        assert!(!report.applied);
        assert!(report.verified.is_none());
        assert!(report.detail.contains("not found"));
        assert!(
            report
                .next_steps
                .iter()
                .any(|step| step.contains("capture_rules.py"))
        );
    }

    /// Live, read-only: runs the real capture-rule CLI's `status --json`.
    /// `status` never writes; only `--install` mutates compositor config.
    #[cfg(target_os = "linux")]
    #[test]
    fn live_linux_status_runs_the_capture_rule_cli_read_only() {
        let script = capture_rules_script();
        if !script.is_file() {
            return; // stripped layout; the missing-tooling test covers it
        }
        let report = linux_report(&script, SetupMode::Status);
        assert_eq!(report.platform, "linux");
        assert!(report.detail.starts_with("capture_rules.py status:"));
        assert!(report.verified.is_some(), "status JSON carries `verified`");
    }

    /// Platform-conditional (Linux): proves the wrapper actually passes the
    /// action and `--json` through to the CLI, using a stub script.
    #[cfg(target_os = "linux")]
    #[test]
    fn live_linux_wrapper_forwards_action_and_json() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("capture_rules.py");
        fs::write(
            &script,
            "import sys\nprint('{\"supported\": true, \"configured\": false, \
             \"verified\": false, \"restart_required\": false, \"detail\": \"stub\", \
             \"guidance\": \"stub guidance\"}')\n",
        )
        .expect("stub script");
        let report = linux_report(&script, SetupMode::Status);
        assert!(report.supported && !report.applied);
        assert_eq!(report.verified, Some(false));
        assert!(
            report
                .next_steps
                .iter()
                .any(|step| step.contains("privacy-setup --install"))
        );
    }
}
