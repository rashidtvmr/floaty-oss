//! Bounded, local diagnostic journal for troubleshooting.
//!
//! Records are metadata only. Captured screen text, questions, prompts,
//! answers, provider URLs, credentials, images, audio and raw UI/provider
//! messages are never accepted: the field names are allowlisted and string
//! values are reduced to short identifier tokens. A write failure is silent so
//! diagnostics can never stop a practice session.
use serde_json::{Value, json};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

const SCHEMA: u64 = 1;
const MAX_RECORD_BYTES: usize = 2_048;
const MAX_FIELD_CHARS: usize = 64;
const MAX_FILE_BYTES: u64 = 512 * 1024;
const MAX_BACKUPS: usize = 2;
const FILE_NAME: &str = "engine-diagnostics.jsonl";

/// Fields a caller may attach. Content-bearing names such as `text`, `prompt`,
/// `answer`, `url`, `message` and `api_key` are deliberately absent.
const ALLOWED_FIELDS: &[&str] = &[
    "source",
    "request_id",
    "status",
    "reason",
    "plan",
    "outcome",
    "allow_ocr",
    "force_ocr",
    "fixed_window",
    "portal",
    "keep_frames",
    "region_ocr",
    "a11y_mode",
    "count",
];

pub fn utc_timestamp() -> String {
    // Gregorian calendar conversion; no external process or clock libraries.
    let seconds = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let day = (seconds / 86_400) as i64;
    let z = day + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let date = doy - (153 * mp + 2) / 5 + 1;
    let month = mp + if mp < 10 { 3 } else { -9 };
    year += i64::from(month <= 2);
    let time = seconds % 86_400;
    format!(
        "{year:04}-{month:02}-{date:02}T{:02}:{:02}:{:02}Z",
        time / 3_600,
        (time % 3_600) / 60,
        time % 60
    )
}

/// Optional structured journal sharing the live event stream's session ID.
#[derive(Clone, Debug)]
pub struct DiagnosticLog {
    directory: PathBuf,
    session_id: String,
    max_bytes: u64,
}

impl DiagnosticLog {
    /// Default location, or `None` when diagnostics are explicitly disabled.
    pub fn for_session(session_id: &str) -> Option<Self> {
        if !diagnostics_enabled() {
            return None;
        }
        Self::for_session_in(session_id, default_directory()?)
    }

    /// Explicit directory for tests and embedding. Bypasses the global disable
    /// switch so a caller that asks for a journal always gets one.
    pub fn for_session_in(session_id: &str, directory: impl Into<PathBuf>) -> Option<Self> {
        Some(Self {
            directory: directory.into(),
            session_id: sanitize_token(session_id),
            max_bytes: MAX_FILE_BYTES,
        })
    }

    /// Test hook: shrink the rotation threshold without writing 512 KiB.
    pub fn with_max_bytes(mut self, max_bytes: u64) -> Self {
        self.max_bytes = max_bytes.max(256);
        self
    }

    pub fn session_id(&self) -> &str {
        &self.session_id
    }

    pub fn path(&self) -> PathBuf {
        self.directory.join(FILE_NAME)
    }

    /// Record a bounded event with allowlisted fields.
    pub fn record(&self, event: &str, fields: &[(&str, Value)]) -> std::io::Result<()> {
        let event = sanitize_token(event);
        if event.is_empty() {
            return Ok(());
        }
        let mut record = json!({
            "schema": SCHEMA,
            "timestamp": utc_timestamp(),
            "session_id": self.session_id,
            "process": "engine",
            "event": event,
        });
        let object = record
            .as_object_mut()
            .expect("diagnostic record is an object");
        for (key, value) in fields {
            if !ALLOWED_FIELDS.contains(key) {
                continue;
            }
            let value = match value {
                Value::String(text) => {
                    let token = sanitize_token(text);
                    if token.is_empty() {
                        continue;
                    }
                    Value::String(token)
                }
                Value::Bool(_) | Value::Number(_) => value.clone(),
                _ => continue,
            };
            object.insert((*key).to_owned(), value);
        }
        let mut line = serde_json::to_vec(&record)
            .map_err(|_| std::io::Error::other("cannot serialize diagnostic record"))?;
        if line.len() > MAX_RECORD_BYTES {
            // Fixed allowlisted fields cannot reach this in normal use. Drop
            // rather than emit a truncated, invalid JSON line.
            return Ok(());
        }
        line.push(b'\n');
        self.append(&line)
    }

    /// Common metadata-only record for event-stream lifecycle and provider
    /// outcomes. `reason` must be a fixed code chosen by the caller.
    pub fn record_event(
        &self,
        event: &str,
        source: &str,
        request_id: Option<&str>,
        status: Option<u16>,
        reason: Option<&str>,
    ) {
        let mut fields = vec![("source", json!(source))];
        if let Some(request_id) = request_id {
            fields.push(("request_id", json!(request_id)));
        }
        if let Some(status) = status {
            fields.push(("status", json!(status)));
        }
        if let Some(reason) = reason {
            fields.push(("reason", json!(reason)));
        }
        let _ = self.record(event, &fields);
    }

    fn append(&self, line: &[u8]) -> std::io::Result<()> {
        ensure_private_directory(&self.directory)?;
        let path = self.path();
        rotate_if_needed(&path, self.max_bytes)?;
        let mut options = OpenOptions::new();
        options.create(true).append(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
            options.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC);
        }
        let mut file = options.open(&path)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = file.set_permissions(fs::Permissions::from_mode(0o600));
        }
        file.write_all(line)
    }
}

/// Reduce any string to a short identifier token. This is the last line of
/// defence: arbitrary messages, URLs and captured text cannot survive it.
fn sanitize_token(value: &str) -> String {
    value
        .chars()
        .filter(|character| {
            character.is_ascii_alphanumeric() || matches!(character, '-' | '_' | '.')
        })
        .take(MAX_FIELD_CHARS)
        .collect()
}

fn diagnostics_enabled() -> bool {
    !matches!(
        std::env::var("SOCKET_STREAM_DIAGNOSTICS")
            .unwrap_or_default()
            .trim()
            .to_ascii_lowercase()
            .as_str(),
        "0" | "false" | "off" | "no"
    )
}

fn default_directory() -> Option<PathBuf> {
    if let Some(directory) = std::env::var_os("SOCKET_STREAM_DIAGNOSTIC_DIR") {
        return Some(PathBuf::from(directory));
    }
    let home = std::env::var_os("HOME").map(PathBuf::from)?;
    if cfg!(target_os = "macos") {
        return Some(home.join("Library/Logs/SocketStream"));
    }
    let state = std::env::var_os("XDG_STATE_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join(".local/state"));
    Some(state.join("socket-stream/logs"))
}

fn ensure_private_directory(directory: &Path) -> std::io::Result<()> {
    fs::create_dir_all(directory)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(directory, fs::Permissions::from_mode(0o700));
    }
    Ok(())
}

fn backup_path(path: &Path, index: usize) -> PathBuf {
    path.with_file_name(format!("{FILE_NAME}.{index}"))
}

/// Keep at most `MAX_BACKUPS` previous files. Rotation is best effort; a
/// concurrent reader can observe a rename but never unbounded growth.
fn rotate_if_needed(path: &Path, max_bytes: u64) -> std::io::Result<()> {
    let size = fs::metadata(path).map(|meta| meta.len()).unwrap_or(0);
    if size < max_bytes {
        return Ok(());
    }
    let _ = fs::remove_file(backup_path(path, MAX_BACKUPS));
    for index in (1..MAX_BACKUPS).rev() {
        let _ = fs::rename(backup_path(path, index), backup_path(path, index + 1));
    }
    let _ = fs::rename(path, backup_path(path, 1));
    Ok(())
}

/// Turn a bounded, caller-supplied error message into a fixed reason code.
/// The message itself is never stored.
pub fn classify_error(message: &str, source: &str) -> (&'static str, Option<u16>) {
    let lower = message.to_ascii_lowercase();
    let status = http_status(&lower);
    let reason = match status {
        Some(401 | 403) => "provider_auth",
        Some(429) => "provider_rate_limit",
        Some(500..=599) => "provider_unavailable",
        Some(_) => "provider_http",
        None if lower.contains("authentication")
            || lower.contains("unauthorized")
            || lower.contains("signed out")
            || lower.contains("login") =>
        {
            "provider_auth"
        }
        None if lower.contains("rate limit")
            || lower.contains("quota")
            || lower.contains("credits") =>
        {
            "provider_rate_limit"
        }
        None if lower.contains("permission") || lower.contains("denied") => "capture_permission",
        None if lower.contains("accessibility") || lower.contains("at-spi") => {
            "accessibility_unavailable"
        }
        None if lower.contains("ocr") || lower.contains("tesseract") => "ocr_unavailable",
        None if lower.contains("timeout") || lower.contains("timed out") => "timeout",
        None => match source {
            "provider" => "provider_error",
            "ocr" => "ocr_unavailable",
            "accessibility" => "accessibility_unavailable",
            "capture" => "capture_error",
            "ui" => "ui_error",
            _ => "app_error",
        },
    };
    (reason, status)
}

fn http_status(text: &str) -> Option<u16> {
    let start = text.find("http ")? + 5;
    let digits: String = text[start..]
        .chars()
        .skip_while(|character| character.is_whitespace())
        .take_while(char::is_ascii_digit)
        .take(3)
        .collect();
    digits
        .parse::<u16>()
        .ok()
        .filter(|code| (100..=599).contains(code))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn record_drops_content_bearing_fields_and_unknown_keys() {
        let directory = tempfile::tempdir().expect("tempdir");
        let log = DiagnosticLog::for_session_in("practice-1", directory.path()).expect("log");
        log.record(
            "provider_error",
            &[
                ("source", json!("provider")),
                ("status", json!(503)),
                ("reason", json!("provider_unavailable")),
                ("prompt", json!("What is the private interview answer?")),
                ("text", json!("captured screen text")),
                ("url", json!("https://private.example/v1")),
                ("api_key", json!("sk-live-secret")),
                ("message", json!("raw provider body")),
            ],
        )
        .expect("record");
        let line = fs::read_to_string(log.path()).expect("read log");
        assert!(line.contains("\"session_id\":\"practice-1\""));
        assert!(line.contains("\"source\":\"provider\""));
        assert!(line.contains("\"status\":503"));
        assert!(!line.contains("private"));
        assert!(!line.contains("captured"));
        assert!(!line.contains("sk-live-secret"));
        assert!(!line.contains("\"prompt\""));
        assert!(!line.contains("\"text\""));
        assert!(!line.contains("\"url\""));
        assert!(!line.contains("\"message\""));
    }

    #[test]
    fn rotation_keeps_a_bounded_number_of_files() {
        let directory = tempfile::tempdir().expect("tempdir");
        let log = DiagnosticLog::for_session_in("practice-2", directory.path())
            .expect("log")
            .with_max_bytes(400);
        for index in 0..20 {
            log.record("session_started", &[("count", json!(index))])
                .expect("record");
        }
        let files: Vec<_> = fs::read_dir(directory.path())
            .expect("read dir")
            .filter_map(Result::ok)
            .collect();
        assert!(files.len() <= MAX_BACKUPS + 1, "found {}", files.len());
        assert!(files.iter().any(|entry| entry.path() == log.path()));
    }

    #[cfg(unix)]
    #[test]
    fn files_and_directory_are_private() {
        use std::os::unix::fs::PermissionsExt;
        let directory = tempfile::tempdir().expect("tempdir");
        let nested = directory.path().join("logs");
        let log = DiagnosticLog::for_session_in("practice-3", &nested).expect("log");
        log.record("session_started", &[]).expect("record");
        let file_mode = fs::metadata(log.path())
            .expect("stat file")
            .permissions()
            .mode();
        let dir_mode = fs::metadata(&nested)
            .expect("stat dir")
            .permissions()
            .mode();
        assert_eq!(file_mode & 0o777, 0o600);
        assert_eq!(dir_mode & 0o777, 0o700);
    }

    #[test]
    fn classifier_returns_fixed_codes_and_http_status() {
        assert_eq!(
            classify_error("stream rejected (HTTP 429)", "provider"),
            ("provider_rate_limit", Some(429))
        );
        assert_eq!(
            classify_error("API authentication rejected (HTTP 401)", "provider"),
            ("provider_auth", Some(401))
        );
        assert_eq!(
            classify_error(
                "cannot reach provider at https://private.example",
                "provider"
            ),
            ("provider_error", None)
        );
        assert_eq!(
            classify_error("permission denied", "system"),
            ("capture_permission", None)
        );
        assert_eq!(
            classify_error("Local OCR failed", "ocr"),
            ("ocr_unavailable", None)
        );
    }

    #[test]
    fn tokens_are_bounded_and_control_free() {
        let token = sanitize_token("abc\nhttps://example.test/?secret=1");
        assert!(token.len() <= MAX_FIELD_CHARS);
        assert!(!token.contains('/'));
        assert!(!token.contains('\n'));
    }
}
