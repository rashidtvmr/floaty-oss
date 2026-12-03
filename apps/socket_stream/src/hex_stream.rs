//! Optional adapter for the running Hex desktop app's local `/streams` API.
//!
//! Contract: `anomalyco/hex` `docs/streams.md` (dev), local API version `2`.
//! Scope: loopback HTTP only, caller-supplied audio only, no process launch,
//! no `/transcriptions`, no microphone capture. Moonshine stays the default
//! local STT path; this module is inert until a caller explicitly opts in.
//!
//! Deliberate limits: plain `std` sockets (no proxy env, no redirects, no TLS
//! because the API is `http://127.0.0.1`), bounded bodies and events, and a
//! token type that cannot be printed. Callers must run these blocking calls on
//! a blocking executor (`tokio::task::spawn_blocking`).
//!
//! #![allow(dead_code)] stays until the module is wired into `main.rs`.

#![allow(dead_code)]

use serde_json::Value;
use std::fmt;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::{self, JoinHandle};
use std::time::Duration;

/// Spec: 16 kHz mono little-endian, `f32le` or `s16le`.
pub const SAMPLE_RATE: u32 = 16_000;
/// Spec limit for one `POST /streams/{id}/audio` body.
pub const MAX_AUDIO_BYTES: usize = 256 * 1024;
/// `POST /streams` body limit.
const MAX_CREATE_BYTES: usize = 1024;
const MAX_HEADER_BYTES: usize = 16 * 1024;
const MAX_RESPONSE_BYTES: usize = 1024 * 1024;
const MAX_EVENT_BYTES: usize = 64 * 1024;
/// Cumulative SSE budget so a misbehaving peer cannot stream forever.
const MAX_EVENT_STREAM_BYTES: usize = 4 * 1024 * 1024;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(2);
const CONTROL_TIMEOUT: Duration = Duration::from_secs(30);
/// `finish` waits up to 120 s server-side; stay just above it.
const FINISH_TIMEOUT: Duration = Duration::from_secs(130);
/// Keep-alive comments arrive every 15 s; this is the quiet-read bound.
const EVENT_IDLE_TIMEOUT: Duration = Duration::from_secs(20);

const API_VERSION: &str = "2";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SampleFormat {
    F32Le,
    S16Le,
}

impl SampleFormat {
    fn as_str(self) -> &'static str {
        match self {
            Self::F32Le => "f32le",
            Self::S16Le => "s16le",
        }
    }
}

/// Bearer/owner token. Deliberately opaque: `Debug` is redacted and there is
/// no `Display` or `Serialize`, so routine formatting cannot disclose it.
#[derive(Clone, PartialEq, Eq)]
pub struct Secret(String);

impl Secret {
    fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Secret(hex_<redacted>)")
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HexError {
    /// No `local-api.json`: Hex is not running (or never started its API).
    NotRunning,
    /// Discovery file unreadable, malformed, or not owner-only.
    InvalidDiscovery,
    /// A live Hex speaks another API version.
    IncompatibleApi(String),
    /// 401 from the local API.
    Unauthorized,
    /// Any other non-2xx answer, with the spec's short error code.
    Http {
        status: u16,
        code: String,
    },
    /// Refused locally, before any network I/O.
    Refused(&'static str),
    /// Bound exceeded while reading a response or event.
    Bounded(&'static str),
    Transport(String),
    InvalidResponse,
}

impl HexError {
    pub fn code(&self) -> Option<&str> {
        match self {
            Self::Http { code, .. } => Some(code),
            _ => None,
        }
    }

    pub fn is_not_running(&self) -> bool {
        matches!(self, Self::NotRunning)
    }
}

impl fmt::Display for HexError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotRunning => f.write_str("Hex is not running"),
            Self::InvalidDiscovery => f.write_str("Hex's local API discovery file is unusable"),
            Self::IncompatibleApi(version) => {
                write!(
                    f,
                    "Hex speaks local API version {version}, not {API_VERSION}"
                )
            }
            Self::Unauthorized => f.write_str("Hex refused the local API token"),
            Self::Http { status, code } => write!(f, "Hex answered {status} ({code})"),
            Self::Refused(reason) => f.write_str(reason),
            Self::Bounded(what) => write!(f, "Hex's {what} exceeded the local bound"),
            Self::Transport(error) => write!(f, "Hex local API transport error: {error}"),
            Self::InvalidResponse => f.write_str("Hex sent a malformed response"),
        }
    }
}

impl std::error::Error for HexError {}

fn transport(error: std::io::Error) -> HexError {
    // `io::Error` never contains request headers or the token.
    HexError::Transport(error.to_string())
}

/// Owner-only discovery document (`local-api.json`).
#[derive(Clone)]
pub struct HexEndpoint {
    address: SocketAddr,
    token: Secret,
}

impl fmt::Debug for HexEndpoint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HexEndpoint")
            .field("address", &self.address)
            .field("token", &self.token)
            .finish()
    }
}

impl HexEndpoint {
    /// Read the running app's discovery file. Never starts, probes, or launches
    /// Hex; absence is reported as [`HexError::NotRunning`].
    pub fn discover() -> Result<Self, HexError> {
        let path = discovery_path().ok_or(HexError::InvalidDiscovery)?;
        Self::discover_in(&path)
    }

    pub fn discover_in(path: &Path) -> Result<Self, HexError> {
        const DISCOVERY_LIMIT: u64 = 16 * 1024;
        let mut options = std::fs::OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
        }
        let file = options.open(path).map_err(|error| match error.kind() {
            std::io::ErrorKind::NotFound => HexError::NotRunning,
            _ => HexError::InvalidDiscovery,
        })?;
        let metadata = file.metadata().map_err(|_| HexError::InvalidDiscovery)?;
        if !metadata.is_file() || metadata.len() > DISCOVERY_LIMIT {
            return Err(HexError::InvalidDiscovery);
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            // The token lets any reader drive Hex: require the 0600 file Hex
            // writes, owned by this user.
            if metadata.mode() & 0o077 != 0 || metadata.uid() != current_uid() {
                return Err(HexError::InvalidDiscovery);
            }
        }
        let mut bytes = Vec::new();
        file.take(DISCOVERY_LIMIT + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| HexError::InvalidDiscovery)?;
        if bytes.len() as u64 > DISCOVERY_LIMIT {
            return Err(HexError::InvalidDiscovery);
        }
        let document: Value =
            serde_json::from_slice(&bytes).map_err(|_| HexError::InvalidDiscovery)?;
        let port = document
            .get("port")
            .and_then(Value::as_u64)
            .and_then(|port| u16::try_from(port).ok())
            .filter(|port| *port != 0)
            .ok_or(HexError::InvalidDiscovery)?;
        let token = document
            .get("token")
            .and_then(Value::as_str)
            .ok_or(HexError::InvalidDiscovery)?;
        if !valid_token(token) {
            return Err(HexError::InvalidDiscovery);
        }
        let version = document
            .get("apiVersion")
            .and_then(Value::as_str)
            .ok_or(HexError::InvalidDiscovery)?;
        if version != API_VERSION {
            return Err(HexError::IncompatibleApi(version.to_owned()));
        }
        Ok(Self {
            // Loopback only, by construction: no hostname, no proxy, no redirect.
            address: SocketAddr::from((Ipv4Addr::LOCALHOST, port)),
            token: Secret(token.to_owned()),
        })
    }

    /// Test/embedding constructor for an explicit loopback endpoint.
    pub fn loopback(port: u16, token: &str) -> Result<Self, HexError> {
        if port == 0 || !valid_token(token) {
            return Err(HexError::Refused("invalid loopback endpoint"));
        }
        Ok(Self {
            address: SocketAddr::from((Ipv4Addr::LOCALHOST, port)),
            token: Secret(token.to_owned()),
        })
    }

    pub fn address(&self) -> SocketAddr {
        self.address
    }

    /// `GET /capabilities`; `streams` is true only for the running desktop app.
    pub fn streams_available(&self) -> Result<bool, HexError> {
        let (status, body) = self.request(
            "GET",
            "/capabilities",
            (None, None),
            &[],
            CONTROL_TIMEOUT,
            MAX_RESPONSE_BYTES,
        )?;
        expect_status(status, &body)?;
        let value: Value = serde_json::from_slice(&body).map_err(|_| HexError::InvalidResponse)?;
        Ok(value.get("streams").and_then(Value::as_bool) == Some(true))
    }

    /// `POST /streams`. `model`/`language` stay `None`: Hex must use whatever
    /// dictation already holds, so this never triggers a model switch.
    pub fn start(&self, format: SampleFormat) -> Result<StreamSession, HexError> {
        let body = serde_json::json!({
            "sampleFormat": format.as_str(),
            "sampleRate": SAMPLE_RATE,
        })
        .to_string();
        if body.len() > MAX_CREATE_BYTES {
            return Err(HexError::Bounded("create request"));
        }
        let (status, response) = self.request(
            "POST",
            "/streams",
            (Some("application/json"), None),
            body.as_bytes(),
            CONTROL_TIMEOUT,
            MAX_RESPONSE_BYTES,
        )?;
        expect_status(status, &response)?;
        let value: Value =
            serde_json::from_slice(&response).map_err(|_| HexError::InvalidResponse)?;
        let id = value
            .get("id")
            .and_then(Value::as_u64)
            .ok_or(HexError::InvalidResponse)?;
        let owner = value
            .get("ownerToken")
            .and_then(Value::as_str)
            .filter(|token| valid_token(token))
            .ok_or(HexError::InvalidResponse)?;
        let sample_rate = value
            .get("sampleRate")
            .and_then(Value::as_u64)
            .unwrap_or(u64::from(SAMPLE_RATE));
        if sample_rate != u64::from(SAMPLE_RATE) {
            return Err(HexError::InvalidResponse);
        }
        Ok(StreamSession {
            endpoint: self.clone(),
            id,
            owner: Secret(owner.to_owned()),
            format,
            info: StreamInfo {
                model: text_field(&value, "model"),
                language: text_field(&value, "language"),
                partials: value.get("partials").and_then(Value::as_bool) == Some(true),
                lease_ms: value
                    .get("leaseMs")
                    .and_then(Value::as_u64)
                    .filter(|ms| (1..=600_000).contains(ms))
                    .unwrap_or(10_000),
            },
        })
    }

    fn request(
        &self,
        method: &str,
        path: &str,
        (content_type, owner): (Option<&str>, Option<&Secret>),
        body: &[u8],
        read_timeout: Duration,
        max_body: usize,
    ) -> Result<(u16, Vec<u8>), HexError> {
        let mut stream =
            TcpStream::connect_timeout(&self.address, CONNECT_TIMEOUT).map_err(transport)?;
        stream
            .set_write_timeout(Some(CONNECT_TIMEOUT))
            .map_err(transport)?;
        stream
            .set_read_timeout(Some(read_timeout))
            .map_err(transport)?;

        let mut head = format!(
            "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\n",
            self.token.as_str()
        );
        if let Some(content_type) = content_type {
            head.push_str(&format!("Content-Type: {content_type}\r\n"));
        }
        if let Some(owner) = owner {
            head.push_str(&format!("X-Hex-Stream-Token: {}\r\n", owner.as_str()));
        }
        head.push_str(&format!(
            "Content-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        ));
        stream.write_all(head.as_bytes()).map_err(transport)?;
        // Hex answers before reading a body it rejects; keep that answer.
        let upload = stream.write_all(body).and_then(|()| stream.flush());

        let mut response = Vec::new();
        (&mut stream)
            .take(max_body as u64 + 1)
            .read_to_end(&mut response)
            .map_err(transport)?;
        if response.is_empty() {
            upload.map_err(transport)?;
            return Err(HexError::InvalidResponse);
        }
        if response.len() > max_body {
            return Err(HexError::Bounded("response"));
        }
        let (status, body) = split_response(&response)?;
        Ok((status, body.to_vec()))
    }
}

fn text_field(value: &Value, key: &str) -> Option<String> {
    value
        .get(key)
        .and_then(Value::as_str)
        .map(|text| text.chars().take(128).collect())
}

/// Spec: `hex_` + 64 lowercase hex digits.
fn valid_token(token: &str) -> bool {
    token.len() == 68
        && token.starts_with("hex_")
        && token[4..]
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
}

#[cfg(unix)]
fn current_uid() -> u32 {
    // SAFETY: `geteuid` takes no arguments and cannot fail.
    unsafe { libc::geteuid() }
}

fn discovery_path() -> Option<PathBuf> {
    #[cfg(target_os = "macos")]
    {
        let home = std::env::var_os("HOME")?;
        Some(PathBuf::from(home).join("Library/Application Support/hex/local-api.json"))
    }
    #[cfg(target_os = "windows")]
    {
        let appdata = std::env::var_os("APPDATA")?;
        Some(PathBuf::from(appdata).join("hex").join("local-api.json"))
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        let base = std::env::var_os("XDG_DATA_HOME")
            .map(PathBuf::from)
            .filter(|path| path.is_absolute())
            .or_else(|| {
                std::env::var_os("HOME").map(|home| PathBuf::from(home).join(".local/share"))
            })?;
        Some(base.join("hex").join("local-api.json"))
    }
}

fn split_response(response: &[u8]) -> Result<(u16, &[u8]), HexError> {
    let header_end = response
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .ok_or(HexError::InvalidResponse)?;
    if header_end > MAX_HEADER_BYTES {
        return Err(HexError::Bounded("response headers"));
    }
    let head =
        std::str::from_utf8(&response[..header_end]).map_err(|_| HexError::InvalidResponse)?;
    let status = head
        .lines()
        .next()
        .and_then(|line| line.split_ascii_whitespace().nth(1))
        .and_then(|status| status.parse::<u16>().ok())
        .ok_or(HexError::InvalidResponse)?;
    Ok((status, &response[header_end + 4..]))
}

/// Sanitizes the spec's `{"code": "..."}` so arbitrary peer text never reaches
/// a caller's log verbatim.
fn error_code(status: u16, body: &[u8]) -> HexError {
    if status == 401 {
        return HexError::Unauthorized;
    }
    let code = serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|value| value.get("code").and_then(Value::as_str).map(str::to_owned))
        .filter(|code| {
            !code.is_empty()
                && code.len() <= 64
                && code
                    .bytes()
                    .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
        })
        .unwrap_or_else(|| format!("http-{status}"));
    HexError::Http { status, code }
}

fn expect_status(status: u16, body: &[u8]) -> Result<(), HexError> {
    if (200..300).contains(&status) {
        Ok(())
    } else {
        Err(error_code(status, body))
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StreamInfo {
    pub model: Option<String>,
    pub language: Option<String>,
    pub partials: bool,
    pub lease_ms: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Segment {
    pub segment: u64,
    pub start_ms: u64,
    pub end_ms: u64,
    pub text: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Transcript {
    pub text: String,
    pub duration_ms: u64,
    pub segments: Vec<Segment>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HexEvent {
    Ready {
        id: u64,
        sample_format: String,
        partials: bool,
    },
    Partial {
        segment: u64,
        stable: String,
        tentative: String,
    },
    Segment(Segment),
    Final(Transcript),
    Error {
        code: String,
        message: Option<String>,
    },
    Cancelled,
}

impl HexEvent {
    fn is_terminal(&self) -> bool {
        matches!(self, Self::Final(_) | Self::Error { .. } | Self::Cancelled)
    }

    /// `Ok(None)` for an event type this build does not know, so a newer Hex
    /// can add events without breaking the stream.
    fn parse(line: &str) -> Result<Option<Self>, HexError> {
        let value: Value = serde_json::from_str(line).map_err(|_| HexError::InvalidResponse)?;
        let kind = value
            .get("type")
            .and_then(Value::as_str)
            .ok_or(HexError::InvalidResponse)?;
        Ok(Some(match kind {
            "ready" => Self::Ready {
                id: value.get("id").and_then(Value::as_u64).unwrap_or(0),
                sample_format: value
                    .get("sampleFormat")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
                partials: value.get("partials").and_then(Value::as_bool) == Some(true),
            },
            "partial" => Self::Partial {
                segment: value.get("segment").and_then(Value::as_u64).unwrap_or(0),
                stable: string_field(&value, "stable"),
                tentative: string_field(&value, "tentative"),
            },
            "segment" => Self::Segment(Segment {
                segment: value.get("segment").and_then(Value::as_u64).unwrap_or(0),
                start_ms: value.get("startMs").and_then(Value::as_u64).unwrap_or(0),
                end_ms: value.get("endMs").and_then(Value::as_u64).unwrap_or(0),
                text: string_field(&value, "text"),
            }),
            "final" => Self::Final(transcript_from(&value)),
            "error" => Self::Error {
                code: string_field(&value, "code"),
                message: value
                    .get("message")
                    .and_then(Value::as_str)
                    .map(|message| message.chars().take(512).collect()),
            },
            "cancelled" => Self::Cancelled,
            _ => return Ok(None),
        }))
    }
}

fn string_field(value: &Value, key: &str) -> String {
    value
        .get(key)
        .and_then(Value::as_str)
        .map(|text| text.chars().take(16_384).collect())
        .unwrap_or_default()
}

fn transcript_from(value: &Value) -> Transcript {
    let segments = value
        .get("segments")
        .and_then(Value::as_array)
        .map(|segments| {
            segments
                .iter()
                .take(4096)
                .map(|segment| Segment {
                    segment: segment.get("segment").and_then(Value::as_u64).unwrap_or(0),
                    start_ms: segment.get("startMs").and_then(Value::as_u64).unwrap_or(0),
                    end_ms: segment.get("endMs").and_then(Value::as_u64).unwrap_or(0),
                    text: string_field(segment, "text"),
                })
                .collect()
        })
        .unwrap_or_default();
    Transcript {
        text: string_field(value, "text"),
        duration_ms: value.get("durationMs").and_then(Value::as_u64).unwrap_or(0),
        segments,
    }
}

/// One live stream. Cloneable so a lease keeper can heartbeat the same stream.
#[derive(Clone, Debug)]
pub struct StreamSession {
    endpoint: HexEndpoint,
    id: u64,
    owner: Secret,
    format: SampleFormat,
    info: StreamInfo,
}

impl StreamSession {
    pub fn id(&self) -> u64 {
        self.id
    }

    pub fn info(&self) -> &StreamInfo {
        &self.info
    }

    /// `POST /streams/{id}/audio`. Rejects locally, before any I/O, when the
    /// chunk is empty, not whole samples, over the 256 KiB spec limit, or
    /// (for `f32le`) contains a non-finite value, which Hex refuses anyway.
    pub fn push_f32le(&self, samples: &[f32]) -> Result<(), HexError> {
        if self.format != SampleFormat::F32Le {
            return Err(HexError::Refused("stream is not f32le"));
        }
        let mut bytes = Vec::with_capacity(samples.len() * 4);
        for sample in samples {
            if !sample.is_finite() {
                return Err(HexError::Refused("non-finite audio sample"));
            }
            bytes.extend_from_slice(&sample.to_le_bytes());
        }
        self.push(&bytes)
    }

    /// `POST /streams/{id}/audio` for `s16le`.
    pub fn push_s16le(&self, samples: &[i16]) -> Result<(), HexError> {
        if self.format != SampleFormat::S16Le {
            return Err(HexError::Refused("stream is not s16le"));
        }
        let mut bytes = Vec::with_capacity(samples.len() * 2);
        for sample in samples {
            bytes.extend_from_slice(&sample.to_le_bytes());
        }
        self.push(&bytes)
    }

    pub(crate) fn push_pcm(&self, bytes: &[u8]) -> Result<(), HexError> {
        self.push(bytes)
    }

    fn push(&self, bytes: &[u8]) -> Result<(), HexError> {
        let width = match self.format {
            SampleFormat::F32Le => 4,
            SampleFormat::S16Le => 2,
        };
        if bytes.is_empty() || !bytes.len().is_multiple_of(width) {
            return Err(HexError::Refused("audio must be whole non-empty samples"));
        }
        if bytes.len() > MAX_AUDIO_BYTES {
            return Err(HexError::Refused("audio chunk exceeds 256 KiB"));
        }
        let path = format!("/streams/{}/audio", self.id);
        let (status, body) = self.endpoint.request(
            "POST",
            &path,
            (Some("application/octet-stream"), Some(&self.owner)),
            bytes,
            CONTROL_TIMEOUT,
            MAX_RESPONSE_BYTES,
        )?;
        expect_status(status, &body)
    }

    /// `POST /streams/{id}/heartbeat`; renews the 10 s lease without audio.
    pub fn heartbeat(&self) -> Result<(), HexError> {
        let path = format!("/streams/{}/heartbeat", self.id);
        let (status, body) = self.endpoint.request(
            "POST",
            &path,
            (None, Some(&self.owner)),
            &[],
            CONTROL_TIMEOUT,
            MAX_RESPONSE_BYTES,
        )?;
        expect_status(status, &body)
    }

    /// `POST /streams/{id}/finish`. Answers `504 stream-finish-timeout` while
    /// the stream keeps going: the caller may call `finish` again or read
    /// `events`.
    pub fn finish(&self) -> Result<Transcript, HexError> {
        let path = format!("/streams/{}/finish", self.id);
        let (status, body) = self.endpoint.request(
            "POST",
            &path,
            (None, Some(&self.owner)),
            &[],
            FINISH_TIMEOUT,
            MAX_RESPONSE_BYTES,
        )?;
        expect_status(status, &body)?;
        let value: Value = serde_json::from_slice(&body).map_err(|_| HexError::InvalidResponse)?;
        Ok(transcript_from(&value))
    }

    /// `POST /streams/{id}/cancel`: discards everything; the stream ends.
    pub fn cancel(&self) -> Result<(), HexError> {
        let path = format!("/streams/{}/cancel", self.id);
        let (status, body) = self.endpoint.request(
            "POST",
            &path,
            (None, Some(&self.owner)),
            &[],
            CONNECT_TIMEOUT,
            MAX_RESPONSE_BYTES,
        )?;
        expect_status(status, &body)
    }

    /// `GET /streams/{id}/events` as server-sent events. Replays every segment
    /// from the start, then live events, and ends after `final`, `error`, or
    /// `cancelled`. `handler` returns `false` to stop reading early.
    ///
    /// Every event is bounded to 64 KiB, the whole stream to 4 MiB, and the
    /// quiet period to 20 s (keep-alive comments arrive every 15 s).
    pub fn events(&self, mut handler: impl FnMut(HexEvent) -> bool) -> Result<(), HexError> {
        let mut stream = TcpStream::connect_timeout(&self.endpoint.address, CONNECT_TIMEOUT)
            .map_err(transport)?;
        stream
            .set_write_timeout(Some(CONNECT_TIMEOUT))
            .map_err(transport)?;
        stream
            .set_read_timeout(Some(EVENT_IDLE_TIMEOUT))
            .map_err(transport)?;
        let request = format!(
            "GET /streams/{}/events HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\nX-Hex-Stream-Token: {}\r\nConnection: close\r\n\r\n",
            self.id,
            self.endpoint.token.as_str(),
            self.owner.as_str(),
        );
        stream.write_all(request.as_bytes()).map_err(transport)?;
        stream.flush().map_err(transport)?;

        let mut reader = BufReader::new(stream);
        let mut line = Vec::new();
        let status = read_line_bounded(&mut reader, &mut line, MAX_HEADER_BYTES)?;
        if status == 0 {
            return Err(HexError::InvalidResponse);
        }
        let status = std::str::from_utf8(&line)
            .ok()
            .and_then(|line| line.split_ascii_whitespace().nth(1))
            .and_then(|status| status.parse::<u16>().ok())
            .ok_or(HexError::InvalidResponse)?;
        loop {
            if read_line_bounded(&mut reader, &mut line, MAX_HEADER_BYTES)? == 0 {
                return Err(HexError::InvalidResponse);
            }
            if line == b"\r\n" || line == b"\n" {
                break;
            }
        }
        if status != 200 {
            let mut body = Vec::new();
            reader
                .by_ref()
                .take(MAX_RESPONSE_BYTES as u64)
                .read_to_end(&mut body)
                .map_err(transport)?;
            return Err(error_code(status, &body));
        }

        let mut total = 0_usize;
        loop {
            let read = read_line_bounded(&mut reader, &mut line, MAX_EVENT_BYTES)?;
            if read == 0 {
                return Ok(());
            }
            total = total.saturating_add(read);
            if total > MAX_EVENT_STREAM_BYTES {
                return Err(HexError::Bounded("event stream"));
            }
            let Some(data) = line.strip_prefix(b"data:") else {
                continue;
            };
            let data = std::str::from_utf8(data).map_err(|_| HexError::InvalidResponse)?;
            let Some(event) = HexEvent::parse(data.trim())? else {
                continue;
            };
            let terminal = event.is_terminal();
            if !handler(event) || terminal {
                return Ok(());
            }
        }
    }

    /// Background heartbeats at a third of the server's lease. Optional: audio
    /// pushes already renew the lease. Dropping the keeper stops and joins it.
    pub fn lease_keeper(&self) -> LeaseKeeper {
        self.lease_keeper_every(Duration::from_millis((self.info.lease_ms / 3).max(1_000)))
    }

    pub fn lease_keeper_every(&self, interval: Duration) -> LeaseKeeper {
        let stop = Arc::new(AtomicBool::new(false));
        let session = self.clone();
        let flag = Arc::clone(&stop);
        let handle = thread::spawn(move || {
            let interval = interval.max(Duration::from_millis(10));
            let slice = Duration::from_millis(100);
            let mut waited = Duration::ZERO;
            while !flag.load(Ordering::Acquire) {
                thread::sleep(slice);
                waited += slice;
                if waited < interval {
                    continue;
                }
                waited = Duration::ZERO;
                // A failed heartbeat (stream ended, Hex quit) ends the keeper.
                if session.heartbeat().is_err() {
                    return;
                }
            }
        });
        LeaseKeeper {
            stop,
            handle: Some(handle),
        }
    }
}

fn read_line_bounded(
    reader: &mut BufReader<TcpStream>,
    line: &mut Vec<u8>,
    max: usize,
) -> Result<usize, HexError> {
    line.clear();
    let read = reader
        .by_ref()
        .take(max as u64 + 1)
        .read_until(b'\n', line)
        .map_err(transport)?;
    if line.len() > max {
        return Err(HexError::Bounded("event"));
    }
    Ok(read)
}

/// Explicit lease/cancellation handle: `stop()` or `Drop` joins the thread.
pub struct LeaseKeeper {
    stop: Arc<AtomicBool>,
    handle: Option<JoinHandle<()>>,
}

impl LeaseKeeper {
    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for LeaseKeeper {
    fn drop(&mut self) {
        self.stop();
    }
}

impl fmt::Debug for LeaseKeeper {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LeaseKeeper").finish_non_exhaustive()
    }
}

/// Cancellation + lease note for callers: the lease is renewed by audio pushes
/// or heartbeats; after 10 s of silence Hex ends the stream with
/// `lease-expired`. Cancelling is explicit (`cancel`), and a dropped session
/// does *not* cancel the stream, so a caller must always finish or cancel.
pub const LEASE_NOTE: &str =
    "Hex ends a stream after 10s without audio or heartbeat; always finish or cancel explicitly.";

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::BufReader;
    use std::net::TcpListener;
    use std::sync::mpsc::{self, Receiver, Sender};

    const TOKEN: &str = "hex_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const OWNER: &str = "hex_ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100";

    struct MockHex {
        address: SocketAddr,
        requests: Receiver<String>,
        shutdown: Arc<AtomicBool>,
        handle: Option<JoinHandle<()>>,
    }

    impl MockHex {
        /// Serves `responses` in order, one connection each, recording every
        /// request (request line + headers + body) it received.
        fn start(responses: Vec<Vec<u8>>) -> Self {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
            let address = listener.local_addr().unwrap();
            let (sender, requests): (Sender<String>, Receiver<String>) = mpsc::channel();
            let shutdown = Arc::new(AtomicBool::new(false));
            let flag = Arc::clone(&shutdown);
            let handle = thread::spawn(move || {
                for response in responses {
                    let Ok((mut stream, _)) = listener.accept() else {
                        return;
                    };
                    let mut reader = BufReader::new(stream.try_clone().unwrap());
                    let mut head = String::new();
                    loop {
                        let mut line = String::new();
                        if reader.read_line(&mut line).unwrap_or(0) <= 2 {
                            break;
                        }
                        head.push_str(&line);
                    }
                    let length = head
                        .lines()
                        .find_map(|line| {
                            line.strip_prefix("Content-Length: ")
                                .and_then(|value| value.trim().parse::<usize>().ok())
                        })
                        .unwrap_or(0);
                    let mut body = vec![0_u8; length];
                    let _ = reader.read_exact(&mut body);
                    let _ = sender.send(format!("{head}\n{}", String::from_utf8_lossy(&body)));
                    let _ = stream.write_all(&response);
                    let _ = stream.flush();
                    if flag.load(Ordering::Acquire) {
                        return;
                    }
                }
            });
            Self {
                address,
                requests,
                shutdown,
                handle: Some(handle),
            }
        }

        fn endpoint(&self) -> HexEndpoint {
            HexEndpoint::loopback(self.address.port(), TOKEN).unwrap()
        }

        fn next(&self) -> String {
            self.requests
                .recv_timeout(Duration::from_secs(5))
                .expect("mock Hex received no request")
        }
    }

    impl Drop for MockHex {
        fn drop(&mut self) {
            self.shutdown.store(true, Ordering::Release);
            // Unblock any accept still waiting for a connection.
            let _ = TcpStream::connect(self.address);
            if let Some(handle) = self.handle.take() {
                let _ = handle.join();
            }
        }
    }

    fn response(status: &str, body: &str) -> Vec<u8> {
        format!(
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
        .into_bytes()
    }

    fn created() -> Vec<u8> {
        response(
            "201 Created",
            &format!(
                r#"{{"id":3,"ownerToken":"{OWNER}","model":"parakeet_v3","language":"auto","sampleRate":16000,"sampleFormat":"f32le","partials":true,"leaseMs":10000}}"#
            ),
        )
    }

    #[test]
    fn discovery_requires_version_two_and_owner_only_files() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("local-api.json");
        std::fs::write(
            &path,
            format!(r#"{{"port":4100,"token":"{TOKEN}","apiVersion":"2","pid":42}}"#),
        )
        .unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
        let endpoint = HexEndpoint::discover_in(&path).unwrap();
        assert_eq!(
            endpoint.address().ip(),
            std::net::IpAddr::from(Ipv4Addr::LOCALHOST)
        );
        assert!(
            !format!("{endpoint:?}").contains(TOKEN),
            "debug must redact"
        );

        std::fs::write(
            &path,
            format!(r#"{{"port":4100,"token":"{TOKEN}","apiVersion":"1","pid":42}}"#),
        )
        .unwrap();
        assert!(matches!(
            HexEndpoint::discover_in(&path),
            Err(HexError::IncompatibleApi(_))
        ));

        std::fs::write(
            &path,
            br#"{"port":4100,"token":"hex_short","apiVersion":"2"}"#,
        )
        .unwrap();
        assert!(matches!(
            HexEndpoint::discover_in(&path),
            Err(HexError::InvalidDiscovery)
        ));

        assert!(matches!(
            HexEndpoint::discover_in(&dir.path().join("missing.json")),
            Err(HexError::NotRunning)
        ));

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
            assert!(matches!(
                HexEndpoint::discover_in(&path),
                Err(HexError::InvalidDiscovery)
            ));
        }
    }

    #[test]
    fn create_audio_finish_round_trip_uses_loopback_and_hides_the_token() {
        let mock = MockHex::start(vec![
            created(),
            response("204 No Content", ""),
            response(
                "200 OK",
                r#"{"text":"hello world","durationMs":500,"segments":[{"segment":0,"startMs":0,"endMs":500,"text":"hello world"}]}"#,
            ),
        ]);
        let endpoint = mock.endpoint();
        let session = endpoint.start(SampleFormat::F32Le).unwrap();
        assert_eq!(session.id(), 3);
        assert!(session.info().partials);
        assert_eq!(session.info().lease_ms, 10_000);
        assert!(!format!("{session:?}").contains(TOKEN));
        assert!(!format!("{session:?}").contains(OWNER));

        let create = mock.next();
        assert!(create.starts_with("POST /streams HTTP/1.1"));
        assert!(create.contains(&format!("Authorization: Bearer {TOKEN}")));
        assert!(create.contains(r#""sampleFormat":"f32le""#));

        session.push_f32le(&[0.0_f32; 800]).unwrap();
        let audio = mock.next();
        assert!(audio.starts_with("POST /streams/3/audio HTTP/1.1"));
        assert!(audio.contains("Content-Type: application/octet-stream"));
        assert!(audio.contains("Content-Length: 3200"));
        assert!(audio.contains(&format!("X-Hex-Stream-Token: {OWNER}")));

        let transcript = session.finish().unwrap();
        assert_eq!(transcript.text, "hello world");
        assert_eq!(transcript.duration_ms, 500);
        assert_eq!(transcript.segments.len(), 1);
        assert!(mock.next().starts_with("POST /streams/3/finish HTTP/1.1"));
    }

    #[test]
    fn audio_bounds_and_non_finite_samples_are_refused_before_any_request() {
        let mock = MockHex::start(vec![created()]);
        let session = mock.endpoint().start(SampleFormat::F32Le).unwrap();
        let _ = mock.next();
        assert!(matches!(
            session.push_f32le(&[f32::NAN]),
            Err(HexError::Refused(_))
        ));
        assert!(matches!(
            session.push_f32le(&[f32::INFINITY]),
            Err(HexError::Refused(_))
        ));
        let too_many = vec![0.0_f32; MAX_AUDIO_BYTES / 4 + 1];
        assert!(matches!(
            session.push_f32le(&too_many),
            Err(HexError::Refused(_))
        ));
        assert!(matches!(
            session.push_s16le(&[0_i16; 4]),
            Err(HexError::Refused(_))
        ));
        assert!(
            mock.requests.try_recv().is_err(),
            "refused audio must not reach the socket"
        );
    }

    #[test]
    fn events_replay_partials_segments_and_final_with_keep_alives_ignored() {
        let sse = concat!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n",
            ": keep-alive\n\n",
            "data: {\"type\":\"ready\",\"id\":3,\"model\":\"parakeet_v3\",\"language\":\"auto\",\"sampleFormat\":\"f32le\",\"partials\":true}\n\n",
            "data: {\"type\":\"partial\",\"segment\":0,\"stable\":\"so the plan\",\"tentative\":\" for\"}\n\n",
            "data: {\"type\":\"segment\",\"segment\":0,\"startMs\":0,\"endMs\":7420,\"text\":\"So the plan for today.\"}\n\n",
            "data: {\"type\":\"final\",\"text\":\"So the plan for today.\",\"segments\":[{\"segment\":0,\"startMs\":0,\"endMs\":7420,\"text\":\"So the plan for today.\"}],\"durationMs\":7420}\n\n",
        )
        .as_bytes()
        .to_vec();
        let mock = MockHex::start(vec![created(), sse]);
        let session = mock.endpoint().start(SampleFormat::F32Le).unwrap();
        let _ = mock.next();
        let mut seen = Vec::new();
        session
            .events(|event| {
                seen.push(event);
                true
            })
            .unwrap();
        let events = mock.next();
        assert!(events.starts_with("GET /streams/3/events HTTP/1.1"));
        assert!(events.contains(&format!("X-Hex-Stream-Token: {OWNER}")));
        assert_eq!(seen.len(), 4);
        assert!(matches!(seen[0], HexEvent::Ready { id: 3, .. }));
        assert!(matches!(&seen[1], HexEvent::Partial { stable, .. } if stable == "so the plan"));
        assert!(matches!(&seen[2], HexEvent::Segment(segment) if segment.end_ms == 7420));
        assert!(matches!(&seen[3], HexEvent::Final(t) if t.duration_ms == 7420));
    }

    #[test]
    fn oversized_events_are_bounded_and_cancel_maps_error_codes() {
        let mut oversized = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n".to_vec();
        oversized.extend(std::iter::repeat_n(b'x', MAX_EVENT_BYTES + 16));
        oversized.extend_from_slice(b"\n\n");
        let mock = MockHex::start(vec![
            created(),
            oversized,
            response("204 No Content", ""),
            response("409 Conflict", r#"{"code":"stream-cancelled"}"#),
        ]);
        let session = mock.endpoint().start(SampleFormat::F32Le).unwrap();
        let _ = mock.next();
        assert!(matches!(
            session.events(|_| true),
            Err(HexError::Bounded("event"))
        ));
        session.cancel().unwrap();
        let _events_request = mock.next();
        assert!(mock.next().starts_with("POST /streams/3/cancel HTTP/1.1"));
        let error = session.finish().unwrap_err();
        assert_eq!(error.code(), Some("stream-cancelled"));
        assert_eq!(error.to_string(), "Hex answered 409 (stream-cancelled)");
    }

    #[test]
    fn unauthorized_and_busy_are_reported_without_the_token() {
        let mock = MockHex::start(vec![
            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n".to_vec(),
            response("409 Conflict", r#"{"code":"stream-busy"}"#),
        ]);
        let endpoint = mock.endpoint();
        let error = endpoint.start(SampleFormat::S16Le).unwrap_err();
        assert!(matches!(error, HexError::Unauthorized));
        assert!(!error.to_string().contains(TOKEN));
        let error = endpoint.start(SampleFormat::S16Le).unwrap_err();
        assert_eq!(error.code(), Some("stream-busy"));
    }

    #[test]
    fn the_lease_keeper_heartbeats_and_stops_explicitly() {
        let mut responses = vec![created()];
        for _ in 0..8 {
            responses.push(response("204 No Content", ""));
        }
        let mock = MockHex::start(responses);
        let session = mock.endpoint().start(SampleFormat::F32Le).unwrap();
        let _ = mock.next();
        let mut keeper = session.lease_keeper_every(Duration::from_millis(100));
        let mut beats = 0;
        while beats < 2 {
            let request = mock.next();
            if request.starts_with("POST /streams/3/heartbeat HTTP/1.1") {
                beats += 1;
            }
        }
        keeper.stop();
        assert!(beats >= 2);
    }

    #[test]
    fn capabilities_reports_streams_and_error_codes_are_sanitized() {
        let mock = MockHex::start(vec![
            response("200 OK", r#"{"streams":true,"outputProcessing":false}"#),
            response(
                "503 Service Unavailable",
                r#"{"code":"engine-unavailable"}"#,
            ),
            response("400 Bad Request", r#"{"code":"<script>alert(1)</script>"}"#),
        ]);
        let endpoint = mock.endpoint();
        assert!(endpoint.streams_available().unwrap());
        assert!(mock.next().starts_with("GET /capabilities HTTP/1.1"));
        let error = endpoint.start(SampleFormat::F32Le).unwrap_err();
        assert_eq!(error.code(), Some("engine-unavailable"));
        let error = endpoint.start(SampleFormat::F32Le).unwrap_err();
        assert_eq!(error.code(), Some("http-400"));
    }
}
