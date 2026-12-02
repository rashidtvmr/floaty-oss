//! Versioned JSONL events consumed by the live practice UI.
//! This module does not write question text to stderr or persist media. A
//! metadata-only diagnostic journal shares the same session ID; see
//! [`socket_stream_core::diagnostics`].
use serde_json::{Value, json};
use socket_stream_core::diagnostics::{
    DiagnosticLog, answer_outcome, classify_error, utc_timestamp,
};
use std::io::{self, BufRead, Write};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

const MAX_EVENT_BYTES: usize = 128 * 1024;
const MAX_REPLAY_BYTES: u64 = 2 * 1024 * 1024;

pub struct Emitter {
    pub session_id: String,
    sequence: u64,
    diagnostics: Option<DiagnosticLog>,
}

impl Emitter {
    pub fn new() -> Self {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        let session_id = format!("practice-{}", now.as_nanos());
        let diagnostics = DiagnosticLog::for_session(&session_id);
        Self {
            session_id,
            sequence: 0,
            diagnostics,
        }
    }

    /// Share the journal with the screen reader so capture/OCR decisions use
    /// the same session ID as the live event stream.
    pub fn diagnostics(&self) -> Option<DiagnosticLog> {
        self.diagnostics.clone()
    }

    fn log_event(
        &self,
        event: &str,
        source: &str,
        request: Option<&str>,
        status: Option<u16>,
        reason: Option<&str>,
    ) {
        if let Some(log) = &self.diagnostics {
            log.record_event(event, source, request, status, reason);
        }
    }

    pub fn send(
        &mut self,
        kind: &str,
        source: &str,
        request: Option<&str>,
        content: Option<&str>,
    ) -> Result<(), String> {
        self.sequence += 1;
        let mut event = json!({
            "schema": 1, "type": kind, "session_id": self.session_id,
            "sequence": self.sequence, "source": source, "timestamp": utc_timestamp(),
        });
        if let Some(id) = request {
            event["request_id"] = json!(id);
        }
        if let Some(text) = content {
            // UI event channel is bounded; never persist raw capture.
            event[if kind == "error" { "message" } else { "text" }] = json!(bounded_text(text));
        }
        self.write(&event)?;
        match kind {
            "error" => {
                let (reason, status) = classify_error(content.unwrap_or_default(), source);
                self.log_event(kind, source, request, status, Some(reason));
            }
            "session_started" | "session_paused" | "session_resumed" | "session_stopped"
            | "question_detected" | "answer_started" | "answer_completed" | "answer_cancelled"
            | "token_usage" | "speech_status" => {
                self.log_event(kind, source, request, None, None);
            }
            _ => {}
        }
        Ok(())
    }

    /// A detected question carries two renderings of the same read: `text`, the
    /// bounded material handed to the model (for accessibility this is the
    /// rendered tree), and `display`, a role-free form for the practice panel.
    /// `display` is omitted when it is identical to `text`.
    pub fn send_question(
        &mut self,
        source: &str,
        request: &str,
        text: &str,
        display: &str,
    ) -> Result<(), String> {
        self.sequence += 1;
        let event = question_event(
            &self.session_id,
            self.sequence,
            source,
            request,
            text,
            display,
        );
        self.write(&event)?;
        self.log_event("question_detected", source, Some(request), None, None);
        Ok(())
    }

    /// The provider request shown in the practice panel's API area. `prompt` is
    /// the user message; the system instructions and the API key are never
    /// included.
    pub fn send_api_request(
        &mut self,
        request: &str,
        url: &str,
        model: &str,
        prompt: &str,
    ) -> Result<(), String> {
        self.sequence += 1;
        let event = api_request_event(&self.session_id, self.sequence, request, url, model, prompt);
        self.write(&event)?;
        self.log_event("api_request", "provider", Some(request), None, None);
        Ok(())
    }

    /// The provider response summary. `status` is absent for local providers
    /// (mock, Codex CLI) that do not make an HTTP call.
    pub fn send_api_response(
        &mut self,
        request: &str,
        status: Option<u16>,
        text: &str,
    ) -> Result<(), String> {
        self.sequence += 1;
        let event = api_response_event(&self.session_id, self.sequence, request, status, text);
        self.write(&event)?;
        self.log_event("api_response", "provider", Some(request), status, None);
        Ok(())
    }

    /// A finished answer. The journal records only a fixed outcome code from
    /// [`answer_outcome`] (`answered`, `refusal`, `empty`, …); the answer text
    /// itself is never written to the log.
    pub fn send_answer_completed(
        &mut self,
        source: &str,
        request: &str,
        answer: &str,
    ) -> Result<(), String> {
        self.sequence += 1;
        let event = json!({
            "schema": 1, "type": "answer_completed", "session_id": self.session_id,
            "sequence": self.sequence, "source": source, "timestamp": utc_timestamp(),
            "request_id": request,
        });
        self.write(&event)?;
        self.log_event(
            "answer_completed",
            source,
            Some(request),
            None,
            Some(answer_outcome(answer)),
        );
        Ok(())
    }

    /// A screen reading outcome for the practice panel: what was read and from
    /// which source. `status` distinguishes a successful read from a bounded,
    /// control-free reason why nothing could be read.
    pub fn send_screen_read(
        &mut self,
        source: &str,
        status: &str,
        text: &str,
    ) -> Result<(), String> {
        self.sequence += 1;
        let event = screen_read_event(&self.session_id, self.sequence, source, status, text);
        self.write(&event)?;
        let normalized = if status == "ok" { "ok" } else { "unavailable" };
        self.log_event("screen_read", source, None, None, Some(normalized));
        Ok(())
    }

    fn write(&self, event: &Value) -> Result<(), String> {
        let mut stdout = io::stdout().lock();
        serde_json::to_writer(&mut stdout, event).map_err(|_| "cannot serialize live event")?;
        stdout
            .write_all(b"\n")
            .and_then(|_| stdout.flush())
            .map_err(|_| "live UI stream closed".into())
    }
}

/// Build the bounded `question_detected` event. Pure so the shape can be tested
/// without writing to stdout.
fn question_event(
    session_id: &str,
    sequence: u64,
    source: &str,
    request: &str,
    text: &str,
    display: &str,
) -> Value {
    let mut event = json!({
        "schema": 1, "type": "question_detected", "session_id": session_id,
        "sequence": sequence, "source": source, "timestamp": utc_timestamp(),
        "request_id": request, "text": bounded_text(text),
    });
    if display != text {
        event["display"] = json!(bounded_text(display));
    }
    event
}

/// Bound event text so one capture cannot exhaust the UI channel.
fn bounded_text(text: &str) -> String {
    text.chars().take(64_000).collect()
}

/// Build the bounded `api_request` event. Pure so the shape can be tested
/// without writing to stdout.
fn api_request_event(
    session_id: &str,
    sequence: u64,
    request: &str,
    url: &str,
    model: &str,
    prompt: &str,
) -> Value {
    json!({
        "schema": 1, "type": "api_request", "session_id": session_id,
        "sequence": sequence, "source": "provider", "timestamp": utc_timestamp(),
        "request_id": request,
        "url": bounded_text(url),
        "model": bounded_text(model),
        "prompt": bounded_text(prompt),
    })
}

/// Build the bounded `api_response` event. Pure so the shape can be tested
/// without writing to stdout.
fn api_response_event(
    session_id: &str,
    sequence: u64,
    request: &str,
    status: Option<u16>,
    text: &str,
) -> Value {
    let mut event = json!({
        "schema": 1, "type": "api_response", "session_id": session_id,
        "sequence": sequence, "source": "provider", "timestamp": utc_timestamp(),
        "request_id": request,
        "text": bounded_text(text),
    });
    if let Some(status) = status {
        event["status"] = json!(status);
    }
    event
}

/// Build the bounded `screen_read` event. Pure so the shape can be tested
/// without writing to stdout. `status` is normalized to "ok" or
/// "unavailable"; the text is the panel rendering of what was read, or a
/// bounded reason when nothing could be read.
fn screen_read_event(
    session_id: &str,
    sequence: u64,
    source: &str,
    status: &str,
    text: &str,
) -> Value {
    json!({
        "schema": 1, "type": "screen_read", "session_id": session_id,
        "sequence": sequence, "source": source, "timestamp": utc_timestamp(),
        "status": if status == "ok" { "ok" } else { "unavailable" },
        "text": bounded_text(text),
    })
}

pub fn replay(path: &Path) -> Result<(), String> {
    // Deliberately no provider calls, OS screen reading or audio capture.
    let file = std::fs::File::open(path).map_err(|_| "cannot open replay fixture")?;
    if file
        .metadata()
        .map_err(|_| "cannot stat replay fixture")?
        .len()
        > MAX_REPLAY_BYTES
    {
        return Err("replay fixture exceeds 2MiB".into());
    }
    let mut stdout = io::stdout().lock();
    let mut previous = 0_u64;
    for line in io::BufReader::new(file).split(b'\n') {
        let bytes = line.map_err(|_| "failed to read replay fixture")?;
        if bytes.is_empty() {
            continue;
        }
        if bytes.len() > MAX_EVENT_BYTES {
            return Err("replay event too large".into());
        }
        let value: Value = serde_json::from_slice(&bytes).map_err(|_| "invalid JSON event")?;
        if value.get("schema").and_then(Value::as_u64) != Some(1)
            || value.get("type").and_then(Value::as_str).is_none()
            || value.get("session_id").and_then(Value::as_str).is_none()
        {
            return Err("invalid replay event schema".into());
        }
        let seq = value
            .get("sequence")
            .and_then(Value::as_u64)
            .ok_or("event missing sequence")?;
        if seq <= previous {
            return Err("replay sequence must increase".into());
        }
        previous = seq;
        serde_json::to_writer(&mut stdout, &value).map_err(|_| "cannot write replay event")?;
        stdout
            .write_all(b"\n")
            .map_err(|_| "replay output pipe closed")?;
    }
    stdout
        .flush()
        .map_err(|_| "replay output pipe closed".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn timestamp_is_rfc3339_utc_compatible() {
        let timestamp = utc_timestamp();
        assert_eq!(timestamp.len(), 20);
        assert_eq!(&timestamp[4..5], "-");
        assert_eq!(&timestamp[10..11], "T");
        assert_eq!(&timestamp[19..20], "Z");
    }
    #[test]
    fn versioned_emitter_produces_unique_session_id() {
        assert!(Emitter::new().session_id.starts_with("practice-"));
    }

    #[test]
    fn emitter_diagnostics_keep_metadata_only() {
        let directory = tempfile::tempdir().expect("tempdir");
        let mut emitter = Emitter::new();
        emitter.diagnostics = DiagnosticLog::for_session_in(&emitter.session_id, directory.path());
        emitter
            .send("session_started", "system", None, None)
            .expect("session");
        emitter
            .send_question(
                "ocr",
                "q1",
                "private captured question",
                "private captured question",
            )
            .expect("question");
        emitter
            .send_api_request(
                "q1",
                "https://private.example/v1/chat/completions",
                "private-model",
                "private prompt",
            )
            .expect("request");
        emitter
            .send_api_response("q1", Some(503), "private response body")
            .expect("response");
        emitter
            .send(
                "error",
                "provider",
                Some("q1"),
                Some("provider temporarily unavailable (HTTP 503)"),
            )
            .expect("error");
        let line = std::fs::read_to_string(directory.path().join("engine-diagnostics.jsonl"))
            .expect("read diagnostics");
        assert!(line.contains("\"event\":\"session_started\""));
        assert!(line.contains("\"event\":\"question_detected\""));
        assert!(line.contains("\"event\":\"api_response\""));
        assert!(line.contains("\"status\":503"));
        assert!(line.contains("\"reason\":\"provider_unavailable\""));
        for forbidden in [
            "private captured question",
            "private.example",
            "private-model",
            "private prompt",
            "private response body",
        ] {
            assert!(!line.contains(forbidden), "diagnostics leaked {forbidden}");
        }
    }

    #[test]
    fn question_event_carries_display_only_when_it_differs() {
        let with_display = question_event(
            "s1",
            3,
            "accessibility",
            "q1",
            "window Q\n  textarea Q",
            "Q",
        );
        assert_eq!(with_display["type"], "question_detected");
        assert_eq!(with_display["schema"], 1);
        assert_eq!(with_display["text"], "window Q\n  textarea Q");
        assert_eq!(with_display["display"], "Q");
        assert_eq!(with_display["request_id"], "q1");

        let identical = question_event("s1", 4, "ocr", "q2", "same", "same");
        assert!(identical.get("display").is_none());

        let bounded = question_event("s1", 5, "ocr", "q3", &"x".repeat(70_000), "y");
        assert_eq!(bounded["text"].as_str().unwrap().chars().count(), 64_000);
    }

    #[test]
    fn screen_read_event_normalizes_status_and_bounds_text() {
        let ok = screen_read_event("s1", 8, "accessibility", "ok", "What is binary search?");
        assert_eq!(ok["type"], "screen_read");
        assert_eq!(ok["schema"], 1);
        assert_eq!(ok["source"], "accessibility");
        assert_eq!(ok["status"], "ok");
        assert_eq!(ok["text"], "What is binary search?");
        assert!(ok.get("request_id").is_none());

        let unavailable = screen_read_event("s1", 9, "system", "weird-value", "Portal denied");
        assert_eq!(unavailable["status"], "unavailable");

        let bounded = screen_read_event("s1", 10, "ocr", "ok", &"y".repeat(70_000));
        assert_eq!(bounded["text"].as_str().unwrap().chars().count(), 64_000);
    }

    #[test]
    fn api_events_carry_endpoint_model_and_bounded_prompt() {
        let request = api_request_event(
            "s1",
            6,
            "q1",
            "https://api.example.com/v1/chat/completions",
            "test-model",
            &"p".repeat(70_000),
        );
        assert_eq!(request["type"], "api_request");
        assert_eq!(request["schema"], 1);
        assert_eq!(request["source"], "provider");
        assert_eq!(request["request_id"], "q1");
        assert_eq!(request["model"], "test-model");
        assert_eq!(request["prompt"].as_str().unwrap().chars().count(), 64_000);

        let response = api_response_event("s1", 7, "q1", Some(200), "hello");
        assert_eq!(response["type"], "api_response");
        assert_eq!(response["status"], 200);
        assert_eq!(response["text"], "hello");

        let local = api_response_event("s1", 8, "q1", None, "mock answer");
        assert!(local.get("status").is_none());
        assert_eq!(local["text"], "mock answer");
    }
}
