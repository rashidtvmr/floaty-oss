//! Explicit, one-shot screenshot capture; caller owns permission/session gate.
use crate::a11y::ImageRegion;
use crate::session::PracticeSession;
use std::path::Path;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

#[derive(Debug, thiserror::Error)]
pub enum CaptureError {
    #[error("session not authorized or is paused")]
    PermissionDenied,
    #[error("capture tool unsupported on this platform or environment")]
    Unsupported,
    #[error("capture command failed: {0}")]
    Process(String),
}

pub fn capture_to(session: &PracticeSession, destination: &Path) -> Result<(), CaptureError> {
    if !session.may_capture() {
        return Err(CaptureError::PermissionDenied);
    }
    if cfg!(target_os = "macos") {
        let mut command = Command::new("screencapture");
        command.arg("-x").arg(destination);
        return finish_capture(command);
    }
    if cfg!(target_os = "linux") && std::env::var_os("WAYLAND_DISPLAY").is_some() {
        let mut command = Command::new("grim");
        command.arg(destination);
        return finish_capture(command);
    }
    #[cfg(target_os = "linux")]
    if std::env::var_os("DISPLAY").is_some() {
        // X11 is a request for the root window, already gated above by the
        // session consent check. Prefer ImageMagick's `import`; fall back to
        // ffmpeg's x11grab only when import is absent or fails, never on
        // Wayland/portal paths where the compositor controls the scope.
        let display = std::env::var_os("DISPLAY").unwrap_or_else(|| ":0".into());
        return x11_capture(destination, &display, None).map_err(CaptureError::Process);
    }
    Err(CaptureError::Unsupported)
}

fn finish_capture(mut command: Command) -> Result<(), CaptureError> {
    let output = command
        .output()
        .map_err(|e| CaptureError::Process(e.to_string()))?;
    if output.status.success() {
        Ok(())
    } else {
        // Unchanged non-X11 behavior: bounded stderr, no backend switching.
        Err(CaptureError::Process(
            String::from_utf8_lossy(&output.stderr)
                .chars()
                .take(300)
                .collect(),
        ))
    }
}

#[cfg_attr(not(target_os = "linux"), allow(dead_code))]
fn capture_reason(stderr: &[u8]) -> String {
    let text: String = String::from_utf8_lossy(stderr).chars().take(300).collect();
    let trimmed = text.trim();
    if trimmed.is_empty() {
        "command exited without diagnostic output".to_owned()
    } else {
        trimmed.to_owned()
    }
}

/// X11 root capture: ImageMagick `import` first, then ffmpeg x11grab.
/// `path` overrides `PATH` for tests only; production passes `None`.
#[cfg(target_os = "linux")]
fn x11_capture(
    destination: &Path,
    display: &std::ffi::OsStr,
    path: Option<&std::ffi::OsStr>,
) -> Result<(), String> {
    let mut import = Command::new("import");
    import.args(["-window", "root"]).arg(destination);
    if let Some(path) = path {
        import.env("PATH", path);
    }
    match import.output() {
        Ok(output) if output.status.success() => Ok(()),
        Ok(output) => {
            let import_error = capture_reason(&output.stderr);
            ffmpeg_x11(destination, display, path).map_err(|ffmpeg_error| {
                format!(
                    "X11 screenshot failed with ImageMagick import ({import_error}) and \
                     ffmpeg x11grab ({ffmpeg_error})"
                )
            })
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            ffmpeg_x11(destination, display, path).map_err(|ffmpeg_error| {
                format!(
                    "X11 screenshot needs ImageMagick import or ffmpeg x11grab ({ffmpeg_error})"
                )
            })
        }
        Err(error) => Err(format!(
            "X11 screenshot could not start ImageMagick import: {error}"
        )),
    }
}

#[cfg(target_os = "linux")]
fn ffmpeg_x11(
    destination: &Path,
    display: &std::ffi::OsStr,
    path: Option<&std::ffi::OsStr>,
) -> Result<(), String> {
    let mut command = Command::new("ffmpeg");
    command
        .args([
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "x11grab",
            "-draw_mouse",
            "0",
        ])
        .arg("-i")
        .arg(display)
        .args(["-frames:v", "1"])
        .arg(destination);
    if let Some(path) = path {
        command.env("PATH", path);
    }
    let output = command.output().map_err(|error| {
        if error.kind() == std::io::ErrorKind::NotFound {
            "ffmpeg is not installed".to_owned()
        } else {
            format!("ffmpeg could not start: {error}")
        }
    })?;
    if output.status.success() {
        Ok(())
    } else {
        Err(capture_reason(&output.stderr))
    }
}

/// Wayland compositors such as GNOME/KDE commonly require a persistent portal
/// session, rather than a wlroots-only 'grim' screenshot command.
pub fn needs_portal(desktop: &str, is_wayland: bool, grim_present: bool) -> bool {
    if !is_wayland {
        return false;
    }
    let desktop = desktop.to_ascii_lowercase();
    desktop.contains("gnome")
        || desktop.contains("kde")
        || desktop.contains("plasma")
        || !grim_present
}

pub fn requires_linux_portal() -> bool {
    if !cfg!(target_os = "linux") {
        return false;
    }
    let desktop = std::env::var("XDG_CURRENT_DESKTOP").unwrap_or_default();
    let is_wayland = std::env::var_os("WAYLAND_DISPLAY").is_some();
    let grim_present = Command::new("grim").arg("--help").output().is_ok();
    needs_portal(&desktop, is_wayland, grim_present)
}

/// Image cropping backends, in preference order.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum CropTool {
    Magick,
    Convert,
    Sips,
}

/// First available crop tool: `magick`, then `convert`, then `sips` on macOS.
/// Spawning the tool is enough to consider it present; a non-zero exit is fine.
pub(crate) fn crop_tool() -> Option<CropTool> {
    if command_available("magick") {
        Some(CropTool::Magick)
    } else if command_available("convert") {
        Some(CropTool::Convert)
    } else if cfg!(target_os = "macos") && command_available("sips") {
        Some(CropTool::Sips)
    } else {
        None
    }
}

fn command_available(name: &str) -> bool {
    Command::new(name).arg("--version").output().is_ok()
}

/// Crop `source` to `region` and write it to `destination`.
/// Returns `CaptureError::Unsupported` when no crop tool exists.
pub fn crop_to(source: &Path, region: ImageRegion, destination: &Path) -> Result<(), CaptureError> {
    if !source.is_file() {
        return Err(CaptureError::Process("source image does not exist".into()));
    }
    let tool = crop_tool().ok_or(CaptureError::Unsupported)?;
    let output = match tool {
        CropTool::Magick | CropTool::Convert => {
            let name = if tool == CropTool::Magick {
                "magick"
            } else {
                "convert"
            };
            Command::new(name)
                .arg(source)
                .arg("-crop")
                .arg(format!(
                    "{}x{}+{}+{}",
                    region.width, region.height, region.x, region.y
                ))
                .arg("+repage")
                .arg(destination)
                .output()
        }
        CropTool::Sips => Command::new("sips")
            .args(["-c", &region.height.to_string(), &region.width.to_string()])
            .args(["--cropOffset", &region.y.to_string(), &region.x.to_string()])
            .arg(source)
            .arg("--out")
            .arg(destination)
            .output(),
    }
    .map_err(|e| CaptureError::Process(e.to_string()))?;
    if !output.status.success() {
        return Err(CaptureError::Process(
            String::from_utf8_lossy(&output.stderr)
                .chars()
                .take(300)
                .collect(),
        ));
    }
    Ok(())
}

/// Owns a single approved portal screen stream and terminates it on drop.
/// The child writes one latest PNG atomically; no frame history is retained.
pub struct PortalFrameSource {
    child: Child,
    path: PathBuf,
}

impl PortalFrameSource {
    pub fn start(
        session: &PracticeSession,
        path: PathBuf,
        interval: u64,
    ) -> Result<Self, CaptureError> {
        if !session.may_capture() {
            return Err(CaptureError::PermissionDenied);
        }
        if !(2..=3600).contains(&interval) {
            return Err(CaptureError::Unsupported);
        }
        if !cfg!(target_os = "linux") {
            return Err(CaptureError::Unsupported);
        }
        let helper = crate::paths::project_root().join("scripts/linux-portal-capture.py");
        let child = Command::new(crate::paths::system_python())
            .arg(helper)
            .args(["--authorized", "--output"])
            .arg(&path)
            .args(["--interval", &interval.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::inherit())
            .stderr(Stdio::inherit())
            .spawn()
            .map_err(|e| CaptureError::Process(e.to_string()))?;
        Ok(Self { child, path })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn finished(&mut self) -> Result<bool, CaptureError> {
        self.child
            .try_wait()
            .map(|status| status.is_some())
            .map_err(|e| CaptureError::Process(e.to_string()))
    }
}

impl Drop for PortalFrameSource {
    fn drop(&mut self) {
        if self.child.try_wait().ok().flatten().is_some() {
            return;
        }
        // SIGTERM lets the helper close the portal session cleanly. Avoid
        // leaving a recording active after a practice session ends.
        let _ = Command::new("kill")
            .arg("-TERM")
            .arg(self.child.id().to_string())
            .status();
        for _ in 0..5 {
            if self.child.try_wait().ok().flatten().is_some() {
                return;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    fn fake_tool(directory: &Path, name: &str, body: &str) {
        use std::os::unix::fs::PermissionsExt;
        let path = directory.join(name);
        std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        let mut permissions = std::fs::metadata(&path).unwrap().permissions();
        permissions.set_mode(0o755);
        std::fs::set_permissions(&path, permissions).unwrap();
    }

    #[test]
    fn denied_before_capture_command_invoked() {
        let session = PracticeSession::new();
        let destination = Path::new("/tmp/socket_stream_test-denied.png");
        let _ = std::fs::remove_file(destination);
        assert!(matches!(
            capture_to(&session, destination),
            Err(CaptureError::PermissionDenied)
        ));
        assert!(!destination.exists());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn x11_capture_prefers_import_when_it_succeeds() {
        let directory = tempfile::tempdir().unwrap();
        let destination = directory.path().join("frame.png");
        fake_tool(
            directory.path(),
            "import",
            "printf import-preferred > \"$3\"",
        );
        fake_tool(
            directory.path(),
            "ffmpeg",
            "for last; do :; done; printf ffmpeg-fallback > \"$last\"",
        );
        x11_capture(
            &destination,
            std::ffi::OsStr::new(":qa"),
            Some(directory.path().as_os_str()),
        )
        .unwrap();
        assert_eq!(
            std::fs::read_to_string(&destination).unwrap(),
            "import-preferred"
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn missing_import_falls_back_to_ffmpeg_x11grab() {
        let directory = tempfile::tempdir().unwrap();
        let destination = directory.path().join("frame.png");
        fake_tool(
            directory.path(),
            "ffmpeg",
            "for last; do :; done; printf ffmpeg-fallback > \"$last\"",
        );
        x11_capture(
            &destination,
            std::ffi::OsStr::new(":qa"),
            Some(directory.path().as_os_str()),
        )
        .unwrap();
        assert_eq!(
            std::fs::read_to_string(&destination).unwrap(),
            "ffmpeg-fallback"
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn failing_import_falls_back_to_ffmpeg_x11grab() {
        let directory = tempfile::tempdir().unwrap();
        let destination = directory.path().join("frame.png");
        fake_tool(directory.path(), "import", "echo import-broken >&2; exit 7");
        fake_tool(
            directory.path(),
            "ffmpeg",
            "for last; do :; done; printf ffmpeg-fallback > \"$last\"",
        );
        x11_capture(
            &destination,
            std::ffi::OsStr::new(":qa"),
            Some(directory.path().as_os_str()),
        )
        .unwrap();
        assert_eq!(
            std::fs::read_to_string(&destination).unwrap(),
            "ffmpeg-fallback"
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn both_x11_backends_failing_is_a_bounded_actionable_error() {
        let directory = tempfile::tempdir().unwrap();
        let destination = directory.path().join("frame.png");
        fake_tool(directory.path(), "import", "echo import-broken >&2; exit 7");
        fake_tool(directory.path(), "ffmpeg", "echo ffmpeg-broken >&2; exit 8");
        let error = x11_capture(
            &destination,
            std::ffi::OsStr::new(":qa"),
            Some(directory.path().as_os_str()),
        )
        .unwrap_err();
        assert!(error.contains("ImageMagick import"), "{error}");
        assert!(error.contains("ffmpeg x11grab"), "{error}");
        assert!(!destination.exists());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn missing_x11_backends_report_both_options() {
        let directory = tempfile::tempdir().unwrap();
        let destination = directory.path().join("frame.png");
        let error = x11_capture(
            &destination,
            std::ffi::OsStr::new(":qa"),
            Some(directory.path().as_os_str()),
        )
        .unwrap_err();
        assert!(
            error.contains("needs ImageMagick import or ffmpeg x11grab"),
            "{error}"
        );
    }

    #[test]
    fn selects_portal_on_supported_wayland_desktops() {
        assert!(needs_portal("GNOME", true, true));
        assert!(needs_portal("KDE", true, true));
        assert!(needs_portal("sway", true, false));
        assert!(!needs_portal("sway", true, true));
        assert!(!needs_portal("GNOME", false, false));
    }

    #[test]
    fn crop_to_missing_source_is_process_error() {
        let region = ImageRegion {
            x: 0,
            y: 0,
            width: 10,
            height: 10,
        };
        let result = crop_to(
            Path::new("/does/not/exist.png"),
            region,
            Path::new("/tmp/socket_stream_crop-out.png"),
        );
        assert!(matches!(result, Err(CaptureError::Process(_))));
    }
}
