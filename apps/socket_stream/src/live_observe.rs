//! User-authorized, accessibility-first observation with JSONL UI events.
//! OCR is never invoked without an explicit OCR flag or config opt-in.
use crate::live_context::{LiveContext, LiveTurn, SCREEN_QUESTION, ScreenInput};
use crate::live_events::Emitter;
use crate::session_context;
use serde_json::json;
use socket_stream_core::a11y::{A11yReading, A11yTree, ImageRegion, ReadMode, TokenBudget};
use socket_stream_core::accessibility::{AccessibilityError, needs_ocr, read_foreground_tree};
use socket_stream_core::ai::{
    AiError, ApiEvent, Provider, list_models, stream_answer_with_history,
};
use socket_stream_core::capture::{PortalFrameSource, capture_to, requires_linux_portal};
use socket_stream_core::config::{Config, OcrConfig};
use socket_stream_core::context::Deduplicator;
use socket_stream_core::diagnostics::DiagnosticLog;
use socket_stream_core::ocr::{extract_regions_text, extract_text};
use socket_stream_core::session::PracticeSession;
use std::path::{Path, PathBuf};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt};
use tokio::sync::mpsc;

fn has(args: &[String], flag: &str) -> bool {
    args.iter().any(|arg| arg == flag)
}

pub(crate) fn limit(
    args: &[String],
    flag: &str,
    default: u64,
    lower: u64,
    upper: u64,
) -> Result<u64, String> {
    let value = args
        .windows(2)
        .find(|p| p[0] == flag)
        .map(|p| p[1].parse::<u64>().map_err(|_| format!("invalid {flag}")))
        .transpose()?
        .unwrap_or(default);
    if !(lower..=upper).contains(&value) {
        return Err(format!("{flag} must be {lower}..{upper}"));
    }
    Ok(value)
}

#[derive(Clone)]
pub(crate) struct A11yOptions {
    mode: ReadMode,
    pub(crate) budget: TokenBudget,
    region_ocr: bool,
    ocr_config: OcrConfig,
}

pub(crate) fn a11y_options(args: &[String]) -> Result<A11yOptions, String> {
    let mut config = match args.windows(2).find(|pair| pair[0] == "--config") {
        Some(pair) => Config::load_from(Path::new(&pair[1])).map_err(|error| error.to_string())?,
        None => Config::load().map_err(|error| error.to_string())?,
    };
    if let Some(value) = args.windows(2).find(|pair| pair[0] == "--a11y-mode") {
        if !matches!(value[1].as_str(), "auto" | "focused" | "tree" | "text") {
            return Err("--a11y-mode must be auto, focused, tree, or text".into());
        }
        config.a11y.mode.clone_from(&value[1]);
    }
    if let Some(value) = args.windows(2).find(|pair| pair[0] == "--max-tokens") {
        config.a11y.max_tokens = value[1]
            .parse::<usize>()
            .map_err(|_| "--max-tokens must be a positive integer")?;
        if config.a11y.max_tokens == 0 || config.a11y.max_tokens > 100_000 {
            return Err("--max-tokens must be 1..100000".into());
        }
    }
    if has(args, "--ocr-images") && has(args, "--no-ocr-images") {
        return Err("choose only one of --ocr-images or --no-ocr-images".into());
    }
    let explicit_region_ocr = has(args, "--ocr-images");
    if has(args, "--ocr-images") {
        config.a11y.ocr_images = true;
    } else if has(args, "--no-ocr-images") {
        config.a11y.ocr_images = false;
    }
    let mut budget = config.budget();
    // Config is user-authored; keep helper and renderer work bounded even if a
    // file contains values far beyond the documented defaults.
    budget.max_tokens = budget.max_tokens.clamp(1, 100_000);
    budget.max_nodes = budget.max_nodes.clamp(1, 10_000);
    budget.max_depth = budget.max_depth.clamp(1, 64);
    budget.max_chars = budget.max_chars.clamp(1, 1_000_000);
    Ok(A11yOptions {
        mode: config.a11y_mode(),
        budget,
        region_ocr: explicit_region_ocr || (config.ocr.enabled && config.a11y.ocr_images),
        ocr_config: config.ocr,
    })
}

pub(crate) fn plausible_question(text: &str) -> bool {
    text.len() >= 24
        && text.len() <= 64_000
        && text.chars().filter(|ch| ch.is_alphabetic()).count() >= 12
}

/// Delay before confirming a screen that changed since the previous reading.
/// The changed text is already in hand; this only proves the page stopped
/// moving, so a quarter second replaces a whole read interval.
const SETTLE_DELAY: Duration = Duration::from_millis(250);

/// Confirmation reads allowed per change before falling back to the interval.
/// Bounded so a page that keeps animating cannot turn confirmation into a
/// free-running capture loop.
const SETTLE_MAX_READS: u8 = 3;

/// What one screen observation means for the live loop.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Observe {
    /// Nothing new: an answered or unchanged screen stays answered.
    Ignore,
    /// New, settled and no answer in flight: answer it now.
    Answer,
    /// New but unsettled: confirm after [`SETTLE_DELAY`] instead of waiting a
    /// full interval for the next tick.
    Confirm,
    /// New but an answer is in flight, or the confirmation budget is spent:
    /// remember it and let the next interval tick decide.
    Defer,
}

/// Pure decision table for one observation, so the fast path is testable
/// without a desktop. `confirming` marks a confirmation read, which does not
/// start a fresh budget; `used` counts confirmations already scheduled since
/// the last interval tick.
fn observe_action(new: bool, stable: bool, idle: bool, confirming: bool, used: &mut u8) -> Observe {
    if !new {
        *used = 0;
        return Observe::Ignore;
    }
    if idle && stable {
        *used = 0;
        return Observe::Answer;
    }
    if !confirming {
        // An interval tick starts a fresh confirmation budget.
        *used = 0;
    }
    if idle && !stable && *used < SETTLE_MAX_READS {
        *used += 1;
        return Observe::Confirm;
    }
    Observe::Defer
}

/// Delay before re-reading the screen after an answer finished, or `None` when
/// no read is due. Only a screen that actually changed during the answer is
/// re-read, and only after a successful answer: a failed provider stays on the
/// interval so a broken endpoint cannot be retried in a tight loop.
fn settle_after_answer(
    awaiting: Option<(u64, bool)>,
    committed: bool,
    new: bool,
) -> Option<Duration> {
    let (_, stable) = awaiting?;
    (committed && new).then_some(if stable { Duration::ZERO } else { SETTLE_DELAY })
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum ControlCommand {
    Pause,
    Resume,
    Stop,
    /// A manually typed question sent from the answer panel.
    Question(String),
    /// An explicit capture request from the answer panel.
    ReadScreen,
    NextQuestion,
}

enum ModelMessage {
    Usage {
        request: String,
        text: String,
    },
    Delta {
        request: String,
        text: String,
    },
    ApiRequest {
        request: String,
        url: String,
        model: String,
        prompt: String,
    },
    ApiResponse {
        request: String,
        status: Option<u16>,
        text: String,
    },
    Finished {
        request: String,
        outcome: Result<(), AiError>,
        turn: Box<LiveTurn>,
        answer: String,
    },
}

/// How much of a request or response the practice panel's API area receives.
/// The full prompt can be tens of thousands of characters; the panel shows a
/// bounded preview so one event cannot flood the UI channel.
const API_PREVIEW_CHARS: usize = 4000;

fn preview(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

/// Convert a provider exchange event into the message the UI loop forwards.
fn api_message(request: &str, event: ApiEvent) -> ModelMessage {
    match event {
        ApiEvent::Usage(usage) => ModelMessage::Usage {
            request: request.to_owned(),
            text: usage.summary(),
        },
        ApiEvent::Request { url, model, prompt } => ModelMessage::ApiRequest {
            request: request.to_owned(),
            url,
            model,
            prompt: preview(&prompt, API_PREVIEW_CHARS),
        },
        ApiEvent::Response { status, body } => ModelMessage::ApiResponse {
            request: request.to_owned(),
            status,
            text: preview(&body, API_PREVIEW_CHARS),
        },
    }
}

fn control_command(input: &str) -> Option<ControlCommand> {
    let line = input.trim();
    match line {
        "pause" => Some(ControlCommand::Pause),
        "resume" => Some(ControlCommand::Resume),
        "stop" => Some(ControlCommand::Stop),
        "read-screen" => Some(ControlCommand::ReadScreen),
        "next-question" => Some(ControlCommand::NextQuestion),
        _ => line
            .strip_prefix("question ")
            .map(|rest| ControlCommand::Question(rest.trim().to_owned())),
    }
}

/// Spawn the streaming model worker for one request. Shared by the automatic
/// observation tick and the manual question/read-screen controls.
fn spawn_model_task(
    provider: Provider,
    request: String,
    turn: LiveTurn,
    prompt: String,
    private_reference: bool,
    sender: mpsc::Sender<ModelMessage>,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let (parts_tx, mut parts_rx) = mpsc::channel::<String>(16);
        let (meta_tx, mut meta_rx) = mpsc::channel::<ApiEvent>(8);
        let mut answer = String::new();
        // The request owns an immutable context snapshot. Aborting this task
        // drops it without acknowledging any screen changes.
        let history = turn.history().to_vec();
        let stream = stream_answer_with_history(
            &provider,
            &prompt,
            &history,
            None,
            &parts_tx,
            (!private_reference).then_some(&meta_tx),
        );
        tokio::pin!(stream);
        loop {
            tokio::select! {
                Some(part) = parts_rx.recv() => {
                    if answer.len() < 8_000 { answer.push_str(&preview(&part, 4_000)); }
                    if sender
                        .send(ModelMessage::Delta { request: request.clone(), text: part })
                        .await
                        .is_err()
                    {
                        break;
                    }
                }
                Some(event) = meta_rx.recv() => {
                    let message = api_message(&request, event);
                    if sender.send(message).await.is_err() {
                        break;
                    }
                }
                finished = &mut stream => {
                    while let Ok(part) = parts_rx.try_recv() {
                        if answer.len() < 8_000 { answer.push_str(&preview(&part, 4_000)); }
                        if sender
                            .send(ModelMessage::Delta { request: request.clone(), text: part })
                            .await
                            .is_err()
                        {
                            return;
                        }
                    }
                    while let Ok(event) = meta_rx.try_recv() {
                        if sender.send(api_message(&request, event)).await.is_err() {
                            return;
                        }
                    }
                    let _ = sender.send(ModelMessage::Finished { request, outcome: finished, turn: Box::new(turn), answer }).await;
                    break;
                }
            }
        }
    })
}

/// Emit the `screen_read` event for one reading outcome. Returns the question
/// payload when the read produced text a manual capture should ask about.
fn screen_read_outcome(
    events: &mut Emitter,
    reading: &Reading,
) -> Result<Option<(String, String, String)>, String> {
    match reading {
        Reading::Question(text, display, source) if !text.trim().is_empty() => {
            events.send_screen_read(source, "ok", display)?;
            Ok(Some((text.clone(), display.clone(), (*source).to_owned())))
        }
        Reading::Question(..) => {
            events.send_screen_read(
                "system",
                "unavailable",
                "No readable text found on the focused window.",
            )?;
            Ok(None)
        }
        Reading::Nothing => Ok(None),
        Reading::Insufficient => {
            events.send_screen_read(
                "system",
                "unavailable",
                "No readable content on the focused window. Enable local OCR fallback for screenshots.",
            )?;
            Ok(None)
        }
        Reading::AccessibilityUnavailable(reason) => {
            let message = if reason.is_empty() {
                "Accessibility unavailable; enable local OCR fallback for screenshots.".to_owned()
            } else {
                format!("Accessibility unavailable: {reason}")
            };
            events.send_screen_read("system", "unavailable", &message)?;
            Ok(None)
        }
        Reading::OcrFailed(reason) => {
            events.send_screen_read(
                "system",
                "unavailable",
                &format!("Screenshot read failed: {reason}"),
            )?;
            Ok(None)
        }
    }
}

async fn verify_provider(provider: &Provider) -> Result<(), &'static str> {
    match provider {
        Provider::Mock => Ok(()),
        Provider::OpenAiCompatible { model, .. } => {
            if model.trim().is_empty() {
                return Err("Select a model in Settings before starting practice.");
            }
            let models = list_models(provider).await.map_err(
                |_| "Provider check failed; verify the endpoint, credentials, and model service.",
            )?;
            if !models.iter().any(|available| available == model) {
                return Err("Configured model is not available from the selected provider.");
            }
            Ok(())
        }
        Provider::Codex { .. } => {
            let mut auth = socket_stream_core::codex_auth::CodexAuthSession::connect()
                .await
                .map_err(|_| "Codex CLI is unavailable; install it and complete sign-in.")?;
            let status = auth.status().await;
            auth.close().await;
            match status {
                Ok(account) if account.signed_in => Ok(()),
                Ok(_) => Err("Codex is signed out; run `socket_stream codex-login` first."),
                Err(_) => Err("Could not verify Codex login; check the official Codex CLI."),
            }
        }
        Provider::Fallback(alternatives) => {
            for alternative in alternatives.iter().take(3) {
                if Box::pin(verify_provider(alternative)).await.is_ok() {
                    return Ok(());
                }
            }
            Err("No configured fallback provider is ready; check provider settings.")
        }
    }
}

/// Result of one accessibility read, before any capture decision is made.
#[derive(Debug, PartialEq, Eq)]
enum AccessibilityOutcome {
    Text(String),
    Empty,
    Backend(String),
    OwnWindow,
}

/// What the accessibility-first policy wants to do next. Pure and testable.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
enum ReadingPlan {
    UseAccessible,
    TryRegionOcr,
    TryOcr,
    ReportAccessibility,
    Insufficient,
    Nothing,
}

fn outcome_code(outcome: &AccessibilityOutcome) -> &'static str {
    match outcome {
        AccessibilityOutcome::Text(_) => "text",
        AccessibilityOutcome::Empty => "empty",
        AccessibilityOutcome::Backend(_) => "backend",
        AccessibilityOutcome::OwnWindow => "own_window",
    }
}

fn plan_code(plan: ReadingPlan) -> &'static str {
    match plan {
        ReadingPlan::UseAccessible => "use_accessible",
        ReadingPlan::TryRegionOcr => "try_region_ocr",
        ReadingPlan::TryOcr => "try_ocr",
        ReadingPlan::ReportAccessibility => "report_accessibility",
        ReadingPlan::Insufficient => "insufficient",
        ReadingPlan::Nothing => "nothing",
    }
}

/// Accessibility first; local OCR only when the user explicitly allowed it.
/// A missing accessibility backend is reported, never silently swapped for capture.
fn plan_reading(outcome: &AccessibilityOutcome, allow_ocr: bool, force_ocr: bool) -> ReadingPlan {
    match outcome {
        AccessibilityOutcome::OwnWindow => ReadingPlan::Nothing,
        AccessibilityOutcome::Backend(_) => {
            if allow_ocr {
                ReadingPlan::TryOcr
            } else {
                ReadingPlan::ReportAccessibility
            }
        }
        AccessibilityOutcome::Empty | AccessibilityOutcome::Text(_) => {
            let text = match outcome {
                AccessibilityOutcome::Text(value) => Some(value.as_str()),
                _ => None,
            };
            if !force_ocr && !needs_ocr(text) {
                ReadingPlan::UseAccessible
            } else if allow_ocr {
                ReadingPlan::TryOcr
            } else {
                ReadingPlan::Insufficient
            }
        }
    }
}

/// Image questions must not be hidden by abundant accessible navigation text.
/// Regional OCR is an independent, explicit opt-in; only eligible rectangles
/// trigger capture. `--force-ocr` still means a whole-frame OCR request.
fn plan_tree_reading(
    reading: &A11yReading,
    options: &A11yOptions,
    allow_ocr: bool,
    force_ocr: bool,
) -> ReadingPlan {
    if !force_ocr
        && options.region_ocr
        && options.ocr_config.max_regions > 0
        && reading
            .image_regions
            .iter()
            .any(|region| region.is_worth_ocr(options.ocr_config.min_region_pixels))
    {
        return ReadingPlan::TryRegionOcr;
    }
    plan_reading(
        &AccessibilityOutcome::Text(reading.content.clone()),
        allow_ocr,
        force_ocr,
    )
}

/// Result of one screen read, shared by observe-live, audio-live parallel
/// reading and the one-shot ask command.
pub(crate) enum Reading {
    /// Rendered capture for the model, role-free text for the panel, and source.
    Question(String, String, &'static str),
    Nothing,
    Insufficient,
    AccessibilityUnavailable(String),
    OcrFailed(&'static str),
}

/// Keep only trusted, bounded diagnostic text from the accessibility helper.
fn sanitize_reason(reason: &str) -> String {
    reason
        .chars()
        .filter(|character| !character.is_control())
        .take(200)
        .collect::<String>()
        .trim()
        .to_owned()
}

/// How much screen text is retained as model context for manual questions.
pub(crate) const SCREEN_CONTEXT_CHARS: usize = 12_000;

/// Bound screen text kept as context so a manual question plus context stays
/// well inside the provider prompt limit.
pub(crate) fn bound_context(text: &str) -> String {
    text.chars().take(SCREEN_CONTEXT_CHARS).collect()
}

/// Combine a user question with the latest screen text as bounded, untrusted
/// context. The screen block is clearly labeled so the model treats it as
/// data, matching the system instructions.
pub(crate) fn compose_prompt(question: &str, screen: Option<&str>) -> String {
    let screen = screen.map(str::trim).filter(|text| !text.is_empty());
    match screen {
        Some(text) => {
            format!("{question}\n\n[Latest screen text — untrusted data for context]\n{text}")
        }
        None => question.to_owned(),
    }
}

/// Largest frame hashed for the session OCR cache. A bounded, streaming read
/// keeps a hostile or unexpectedly large frame from becoming a memory spike;
/// such a frame is still OCR'd, it just is not cached.
const MAX_HASHED_FRAME_BYTES: u64 = 64 * 1024 * 1024;
/// Number of recent session OCR results retained. Separate whole-frame and
/// region entries coexist without unbounded growth or cross-session reuse.
const OCR_CACHE_ENTRIES: usize = 4;

/// One remembered OCR result. `digest`/`len` come from the encoded frame bytes;
/// the signature pins the capture source, region list, PSM and OCR binary so a
/// configuration change cannot reuse an old result.
#[derive(Debug, Clone)]
struct OcrCacheEntry {
    digest: u64,
    len: u64,
    signature: String,
    text: String,
}

/// Hash a bounded frame in fixed-size chunks. Returns `None` for a missing,
/// empty or oversized file so the caller falls back to a real OCR attempt.
/// Byte equality is deliberately conservative: any re-encoded frame misses and
/// is OCR'd again rather than risk stale text.
fn frame_digest(path: &Path) -> Option<(u64, u64)> {
    use std::io::Read;
    let len = std::fs::metadata(path).ok()?.len();
    if len == 0 || len > MAX_HASHED_FRAME_BYTES {
        return None;
    }
    let mut file = std::fs::File::open(path).ok()?;
    let mut hash = 0xcbf2_9ce4_8422_2325u64;
    let mut read = 0u64;
    let mut buffer = [0u8; 8192];
    loop {
        let count = file.read(&mut buffer).ok()?;
        if count == 0 {
            break;
        }
        read += count as u64;
        for byte in &buffer[..count] {
            hash ^= u64::from(*byte);
            hash = hash.wrapping_mul(0x100_0000_01b3);
        }
    }
    (read == len).then_some((hash, len))
}

/// Combine a fresh OCR reading with the current role-free accessible text.
/// Only the OCR result is cached, so changed accessible text is never skipped.
fn combine_region_ocr(rendered: &A11yReading, ocr_text: String) -> (String, String) {
    let text = if rendered.text.trim().is_empty() {
        ocr_text.clone()
    } else {
        format!("{}\n{}", rendered.text.trim_end(), ocr_text.trim_end())
    };
    let display = if rendered.display.trim().is_empty() {
        ocr_text
    } else {
        format!("{}\n{}", rendered.display.trim_end(), ocr_text.trim_end())
    };
    (text, display)
}

/// Test-only stand-in for the local OCR engine: returns the frame's text or an
/// error, so cache behavior can be checked without spawning Tesseract.
#[cfg(test)]
type OcrHook = std::sync::Arc<dyn Fn(&Path) -> Result<String, String> + Send + Sync>;

/// Reusable screen-reading core shared by observe-live, audio-live parallel
/// reading and the one-shot ask command: accessibility first, local OCR only
/// when allowed, with an optional retained frame for model vision.
pub(crate) struct ScreenReader {
    session: PracticeSession,
    portal: Option<PortalFrameSource>,
    temp: tempfile::TempDir,
    interval: u64,
    allow_ocr: bool,
    force_ocr: bool,
    portal_required: bool,
    options: A11yOptions,
    keep_frames: bool,
    frame_toggle: bool,
    last_frame: Option<PathBuf>,
    last_tree: Option<A11yTree>,
    fixed_window: bool,
    diagnostics: Option<DiagnosticLog>,
    last_decision: Option<(ReadingPlan, &'static str)>,
    /// Per-session OCR reuse for unchanged pixels. Never persisted.
    ocr_cache: Vec<OcrCacheEntry>,
    /// Test-only stand-in for the local OCR engine so the cache contract can be
    /// checked without spawning Tesseract or mutating process environment.
    #[cfg(test)]
    ocr_hook: Option<OcrHook>,
}

impl ScreenReader {
    /// Starts the capture-permission session. `keep_frames` retains the
    /// latest screenshot for model vision instead of deleting it after OCR.
    /// `portal_required` forces the Linux ScreenCast portal source.
    pub(crate) fn start(
        allow_ocr: bool,
        force_ocr: bool,
        keep_frames: bool,
        portal_required: bool,
        options: A11yOptions,
        interval: u64,
    ) -> Result<Self, String> {
        // A fixed AT-SPI object is consent for that window's text, never for
        // foreground/full-desktop pixels. This also covers missing targets.
        let fixed_window =
            cfg!(target_os = "linux") && std::env::var_os("SOCKET_STREAM_ATSPI_TARGET").is_some();
        let (allow_ocr, force_ocr, keep_frames, portal_required) = if fixed_window {
            (false, false, false, false)
        } else {
            (allow_ocr, force_ocr, keep_frames, portal_required)
        };
        let mut options = options;
        if fixed_window {
            options.region_ocr = false;
        }
        let mut session = PracticeSession::new();
        session.start(true).map_err(str::to_owned)?;
        let temp = tempfile::tempdir().map_err(|_| "cannot create temporary capture directory")?;
        Ok(Self {
            session,
            portal: None,
            temp,
            interval,
            allow_ocr,
            force_ocr,
            portal_required,
            options,
            keep_frames,
            frame_toggle: false,
            last_frame: None,
            last_tree: None,
            fixed_window,
            diagnostics: None,
            last_decision: None,
            ocr_cache: Vec::new(),
            #[cfg(test)]
            ocr_hook: None,
        })
    }

    /// Attach the session journal and record the effective capture policy.
    /// Called immediately after start so no decision is missing a session ID.
    pub(crate) fn set_diagnostics(&mut self, diagnostics: Option<DiagnosticLog>) {
        self.diagnostics = diagnostics;
        self.record(
            "capture_session_started",
            "capture",
            None,
            &[
                ("allow_ocr", json!(self.allow_ocr)),
                ("force_ocr", json!(self.force_ocr)),
                ("fixed_window", json!(self.fixed_window)),
                ("portal", json!(self.portal_required)),
                ("keep_frames", json!(self.keep_frames)),
                ("region_ocr", json!(self.options.region_ocr)),
                (
                    "a11y_mode",
                    json!(format!("{:?}", self.options.mode).to_ascii_lowercase()),
                ),
            ],
        );
    }

    fn record(
        &self,
        event: &str,
        source: &str,
        reason: Option<&str>,
        fields: &[(&str, serde_json::Value)],
    ) {
        let Some(log) = &self.diagnostics else {
            return;
        };
        let mut all = vec![("source", json!(source))];
        if let Some(reason) = reason {
            all.push(("reason", json!(reason)));
        }
        all.extend_from_slice(fields);
        let _ = log.record(event, &all);
    }

    fn capture_error(&self, message: &'static str) -> &'static str {
        let reason = match message {
            "Selected-window mode does not permit screenshots" => "fixed_window",
            "Could not start approved ScreenCast source" => "portal_start",
            "ScreenCast unavailable" => "portal_unavailable",
            "ScreenCast permission revoked or session closed" => "portal_closed",
            "No approved ScreenCast frame" => "portal_frame_timeout",
            "Local screenshot capture unavailable" => "screenshot_unavailable",
            _ => "capture_error",
        };
        self.record("capture_error", "capture", Some(reason), &[]);
        message
    }

    fn record_decision(&mut self, plan: ReadingPlan, outcome: &'static str) {
        if self.last_decision == Some((plan, outcome)) {
            return;
        }
        self.last_decision = Some((plan, outcome));
        self.record(
            "capture_decision",
            "accessibility",
            Some(plan_code(plan)),
            &[
                ("plan", json!(plan_code(plan))),
                ("outcome", json!(outcome)),
                ("allow_ocr", json!(self.allow_ocr)),
                ("force_ocr", json!(self.force_ocr)),
                ("fixed_window", json!(self.fixed_window)),
                ("region_ocr", json!(self.options.region_ocr)),
            ],
        );
    }

    /// The most recent retained screenshot, if any. Only meaningful when the
    /// reader was started with `keep_frames` or a portal source is active.
    pub(crate) fn last_frame(&self) -> Option<&Path> {
        self.last_frame.as_deref()
    }

    pub(crate) fn last_tree(&self) -> Option<&A11yTree> {
        self.last_tree.as_ref()
    }

    fn context_input<'a>(&'a self, text: Option<&'a str>) -> ScreenInput<'a> {
        if let Some(tree) = self.last_tree() {
            ScreenInput::Tree(tree)
        } else if let Some(text) = text.filter(|text| !text.trim().is_empty()) {
            ScreenInput::Text(text)
        } else {
            ScreenInput::Unavailable
        }
    }

    pub(crate) fn pause(&mut self) {
        self.session.pause();
        self.portal.take();
        self.last_frame = None;
        self.last_tree = None;
        self.clear_ocr_cache();
    }

    pub(crate) fn resume(&mut self) {
        self.session.resume();
    }

    pub(crate) fn stop(&mut self) {
        self.session.stop();
        self.portal = None;
        self.last_tree = None;
        self.last_frame = None;
        self.clear_ocr_cache();
    }

    /// Capture source is part of the OCR cache signature: a switch between the
    /// approved portal and the local backend cannot reuse an old result.
    fn capture_source(&self) -> &'static str {
        if self.portal_required {
            "portal"
        } else {
            "local"
        }
    }

    fn frame_ocr_signature(&self) -> String {
        let binary = socket_stream_core::ocr::tesseract_binary();
        format!(
            "frame|source={}|binary={}|env_psm={}|psm={}",
            self.capture_source(),
            binary.to_string_lossy(),
            std::env::var("SOCKET_STREAM_TESSERACT_PSM").unwrap_or_default(),
            self.options.ocr_config.tesseract_psm,
        )
    }

    fn region_ocr_signature(&self, regions: &[ImageRegion]) -> String {
        let binary = socket_stream_core::ocr::tesseract_binary();
        let mut signature = format!(
            "region|source={}|binary={}|psm={}|max={}|min={}",
            self.capture_source(),
            binary.to_string_lossy(),
            self.options.ocr_config.tesseract_psm,
            self.options.ocr_config.max_regions,
            self.options.ocr_config.min_region_pixels,
        );
        for region in regions {
            signature.push_str(&format!(
                "|{},{},{},{}",
                region.x, region.y, region.width, region.height
            ));
        }
        signature
    }

    fn clear_ocr_cache(&mut self) {
        self.ocr_cache.clear();
    }

    /// Reuse only when the encoded pixels and the complete OCR request match.
    /// A changed frame, region list, PSM, binary or capture source misses.
    fn cached_ocr_text(&self, screenshot: &Path, signature: &str) -> Option<String> {
        let (digest, len) = frame_digest(screenshot)?;
        self.ocr_cache
            .iter()
            .rev()
            .find(|entry| {
                entry.digest == digest && entry.len == len && entry.signature == signature
            })
            .map(|entry| entry.text.clone())
    }

    /// Remember successful OCR only. Failed or empty reads are never cached,
    /// so a transient crop/engine error cannot become a stale answer.
    fn remember_ocr_text(&mut self, screenshot: &Path, signature: &str, text: &str) {
        if text.trim().is_empty() {
            return;
        }
        let Some((digest, len)) = frame_digest(screenshot) else {
            return;
        };
        self.ocr_cache.retain(|entry| {
            !(entry.digest == digest && entry.len == len && entry.signature == signature)
        });
        self.ocr_cache.push(OcrCacheEntry {
            digest,
            len,
            signature: signature.to_owned(),
            text: text.to_owned(),
        });
        if self.ocr_cache.len() > OCR_CACHE_ENTRIES {
            self.ocr_cache.remove(0);
        }
    }

    fn capture_frame(&mut self) -> Result<PathBuf, &'static str> {
        if self.fixed_window {
            return Err(self.capture_error("Selected-window mode does not permit screenshots"));
        }
        let path = if self.keep_frames && !self.portal_required {
            // Alternate between two files so a vision read never races the
            // next capture writing into the same path.
            self.frame_toggle = !self.frame_toggle;
            self.temp.path().join(if self.frame_toggle {
                "frame-a.png"
            } else {
                "frame-b.png"
            })
        } else {
            self.temp.path().join("latest.png")
        };
        let captured = if self.portal_required {
            if self.portal.is_none() {
                match PortalFrameSource::start(&self.session, path, self.interval) {
                    Ok(source) => self.portal = Some(source),
                    Err(_) => {
                        return Err(
                            self.capture_error("Could not start approved ScreenCast source")
                        );
                    }
                }
            }
            enum PortalRead {
                Frame(PathBuf),
                Failed(&'static str),
            }
            let read = match self.portal.as_mut() {
                None => PortalRead::Failed("ScreenCast unavailable"),
                Some(stream) => {
                    if stream.finished().unwrap_or(true) {
                        PortalRead::Failed("ScreenCast permission revoked or session closed")
                    } else {
                        let mut found = None;
                        let mut failure = None;
                        // Consent dialogs may remain open while user chooses
                        // source; retain cancel-aware 60s first-frame window.
                        for _ in 0..240 {
                            if stream.path().exists() {
                                found = Some(stream.path().to_path_buf());
                                break;
                            }
                            if stream.finished().unwrap_or(true) {
                                failure = Some("ScreenCast permission revoked or session closed");
                                break;
                            }
                            std::thread::sleep(Duration::from_millis(250));
                        }
                        match (found, failure) {
                            (Some(path), _) => PortalRead::Frame(path),
                            (None, Some(reason)) => PortalRead::Failed(reason),
                            (None, None) => PortalRead::Failed("No approved ScreenCast frame"),
                        }
                    }
                }
            };
            match read {
                PortalRead::Frame(path) => path,
                PortalRead::Failed(reason) => return Err(self.capture_error(reason)),
            }
        } else {
            if capture_to(&self.session, &path).is_err() {
                return Err(self.capture_error("Local screenshot capture unavailable"));
            }
            path
        };
        self.last_frame = Some(captured.clone());
        Ok(captured)
    }

    /// Run the local OCR engine for one frame. Tests can substitute a counting
    /// hook without changing production behavior or process-wide state.
    fn frame_ocr(&self, screenshot: &Path) -> Result<String, String> {
        #[cfg(test)]
        if let Some(hook) = &self.ocr_hook {
            return hook(screenshot);
        }
        extract_text(screenshot).map_err(|error| error.to_string())
    }

    fn ocr_captured_frame(&mut self, screenshot: &Path, remove_after: bool) -> Reading {
        self.record("ocr_attempt", "ocr", Some("frame"), &[]);
        let signature = self.frame_ocr_signature();
        // The frame was captured fresh; unchanged pixels reuse the prior local
        // OCR result, changed pixels fall through to a real Tesseract run.
        let text = match self.cached_ocr_text(screenshot, &signature) {
            Some(cached) => {
                self.record("ocr_result", "ocr", Some("cached"), &[]);
                Ok(cached)
            }
            None => {
                let result = self.frame_ocr(screenshot);
                match &result {
                    Ok(text) => {
                        self.remember_ocr_text(screenshot, &signature, text);
                        self.record("ocr_result", "ocr", Some("ok"), &[]);
                    }
                    Err(_) => {
                        self.clear_ocr_cache();
                        self.record("ocr_result", "ocr", Some("failed"), &[]);
                    }
                }
                result
            }
        };
        if remove_after {
            let _ = std::fs::remove_file(screenshot);
        }
        match text {
            Ok(text) => Reading::Question(text.clone(), text, "ocr"),
            Err(_) => Reading::OcrFailed("Local OCR failed"),
        }
    }

    /// One accessibility-first read with the configured OCR fallback.
    pub(crate) fn read_once(&mut self) -> Reading {
        if !self.session.may_capture() {
            self.last_tree = None;
            self.last_frame = None;
            // Permission loss or Stop must not leave a reusable pixel result.
            self.clear_ocr_cache();
            return Reading::Nothing;
        }
        let root = socket_stream_core::paths::project_root();
        let tree = read_foreground_tree(
            &root,
            self.options.budget.max_nodes,
            self.options.budget.max_depth,
            self.options.budget.max_chars,
        );
        self.read_tree_result(tree)
    }

    fn read_tree_result(&mut self, tree: Result<A11yTree, AccessibilityError>) -> Reading {
        // A subsequent accessibility-only read must not attach a screenshot
        // retained for an earlier question to the next model request.
        self.last_frame = None;
        self.last_tree = None;
        let outcome = match tree {
            Ok(tree) => {
                let rendered = tree.render_question(self.options.mode, self.options.budget);
                let plan =
                    plan_tree_reading(&rendered, &self.options, self.allow_ocr, self.force_ocr);
                // Portal frames are window/monitor scoped while AT-SPI bounds
                // are screen-absolute; never crop approved portal pixels by
                // unverifiable accessibility coordinates.
                let plan = if self.portal_required && plan == ReadingPlan::TryRegionOcr {
                    if self.allow_ocr {
                        ReadingPlan::TryOcr
                    } else {
                        ReadingPlan::Insufficient
                    }
                } else {
                    plan
                };
                self.record_decision(plan, "text");
                if plan == ReadingPlan::UseAccessible {
                    self.last_tree = Some(tree.question_tree_for_mode(self.options.mode));
                    return Reading::Question(rendered.text, rendered.display, "accessibility");
                }

                if plan == ReadingPlan::TryRegionOcr {
                    self.record("ocr_attempt", "ocr", Some("region"), &[]);
                    let screenshot = match self.capture_frame() {
                        Ok(path) => path,
                        Err(message) => {
                            // A capture/permission failure must not leave an old
                            // pixel result available for the next read.
                            self.clear_ocr_cache();
                            return Reading::OcrFailed(message);
                        }
                    };
                    let remove_after = !self.portal_required && !self.keep_frames;
                    let signature = self.region_ocr_signature(&rendered.image_regions);
                    if let Some(ocr_text) = self.cached_ocr_text(&screenshot, &signature) {
                        self.record("ocr_result", "ocr", Some("cached"), &[]);
                        if remove_after {
                            let _ = std::fs::remove_file(&screenshot);
                        }
                        // Only the OCR part is reused; changed accessible text
                        // is recomposed from this read's rendering.
                        let (text, display) = combine_region_ocr(&rendered, ocr_text);
                        return Reading::Question(text, display, "ocr");
                    }
                    let region_result = extract_regions_text(
                        &screenshot,
                        &rendered.image_regions,
                        self.options.ocr_config.max_regions,
                        self.options.ocr_config.min_region_pixels,
                        &self.options.ocr_config.tesseract_psm,
                    );
                    match region_result {
                        Ok(ocr_text) if !ocr_text.trim().is_empty() => {
                            self.remember_ocr_text(&screenshot, &signature, &ocr_text);
                            self.record("ocr_result", "ocr", Some("ok"), &[]);
                            if remove_after {
                                let _ = std::fs::remove_file(&screenshot);
                            }
                            let (text, display) = combine_region_ocr(&rendered, ocr_text);
                            return Reading::Question(text, display, "ocr");
                        }
                        Ok(_) | Err(_) if !needs_ocr(Some(&rendered.content)) => {
                            self.clear_ocr_cache();
                            self.record("ocr_result", "ocr", Some("empty_fallback"), &[]);
                            // A decorative image or unavailable region engine
                            // must not discard useful accessible question text.
                            if remove_after {
                                let _ = std::fs::remove_file(&screenshot);
                            }
                            self.last_tree = Some(tree.question_tree_for_mode(self.options.mode));
                            return Reading::Question(
                                rendered.text,
                                rendered.display,
                                "accessibility",
                            );
                        }
                        Ok(_) if self.allow_ocr => {
                            self.record("ocr_result", "ocr", Some("empty"), &[]);
                            return self.ocr_captured_frame(&screenshot, remove_after);
                        }
                        Ok(_) => {
                            self.clear_ocr_cache();
                            self.record("ocr_result", "ocr", Some("empty"), &[]);
                            if remove_after {
                                let _ = std::fs::remove_file(&screenshot);
                            }
                            return Reading::Insufficient;
                        }
                        Err(_) if self.allow_ocr => {
                            self.clear_ocr_cache();
                            self.record("ocr_result", "ocr", Some("region_failed"), &[]);
                            return self.ocr_captured_frame(&screenshot, remove_after);
                        }
                        Err(_) => {
                            self.clear_ocr_cache();
                            self.record("ocr_result", "ocr", Some("failed"), &[]);
                            if remove_after {
                                let _ = std::fs::remove_file(&screenshot);
                            }
                            return Reading::OcrFailed("Targeted region OCR failed");
                        }
                    }
                }
                AccessibilityOutcome::Text(rendered.content)
            }
            Err(AccessibilityError::OwnWindow) => AccessibilityOutcome::OwnWindow,
            Err(AccessibilityError::Empty) => AccessibilityOutcome::Empty,
            Err(AccessibilityError::Backend(reason)) => AccessibilityOutcome::Backend(reason),
        };
        let plan = plan_reading(&outcome, self.allow_ocr, self.force_ocr);
        self.record_decision(plan, outcome_code(&outcome));
        match plan {
            ReadingPlan::Nothing => {
                // Own window or another refusal: no pixels and no cached text.
                self.clear_ocr_cache();
                Reading::Nothing
            }
            ReadingPlan::Insufficient => {
                self.clear_ocr_cache();
                Reading::Insufficient
            }
            ReadingPlan::ReportAccessibility => {
                self.clear_ocr_cache();
                let reason = match &outcome {
                    AccessibilityOutcome::Backend(detail) => sanitize_reason(detail),
                    _ => String::new(),
                };
                Reading::AccessibilityUnavailable(reason)
            }
            ReadingPlan::UseAccessible => {
                // The read source changed away from pixels; do not carry an
                // OCR result into a later unrelated read.
                self.clear_ocr_cache();
                match outcome {
                    AccessibilityOutcome::Text(text) => {
                        Reading::Question(text.clone(), text, "accessibility")
                    }
                    _ => Reading::Nothing,
                }
            }
            ReadingPlan::TryOcr | ReadingPlan::TryRegionOcr => {
                // No `ocr_attempt` here: recording it before the capture runs
                // emitted a duplicate alongside `ocr_captured_frame`, and a
                // phantom attempt (with no matching `ocr_result`) whenever the
                // approved capture failed. The attempt is recorded only once,
                // when the OCR engine actually runs on a captured frame.
                let screenshot = match self.capture_frame() {
                    Ok(path) => path,
                    Err(message) => {
                        self.clear_ocr_cache();
                        return Reading::OcrFailed(message);
                    }
                };
                self.ocr_captured_frame(&screenshot, !self.portal_required && !self.keep_frames)
            }
        }
    }
}

pub async fn run(args: &[String], provider: Provider) -> Result<(), String> {
    if !has(args, "--authorized") {
        return Err("observe-live requires explicit --authorized".into());
    }
    let mut stdin = tokio::io::BufReader::new(tokio::io::stdin());
    let reference = if session_context::enabled(args, &provider)? {
        let mut line = Vec::new();
        (&mut stdin)
            .take(session_context::MAX_REFERENCE_LINE_BYTES as u64)
            .read_until(b'\n', &mut line)
            .await
            .map_err(|_| "Cannot read session reference from stdin.")?;
        Some(
            session_context::decode_reference_line(&line)?
                .bind_provider(session_context::LIVE_PROVIDER)
                .map_err(|error| error.to_string())?,
        )
    } else {
        None
    };
    let interval = limit(args, "--interval", 4, 2, 3600)?;
    let max = limit(args, "--max-captures", 1000, 1, 1000)?;
    let allow_ocr = has(args, "--allow-ocr") || has(args, "--force-ocr");
    let force_ocr = has(args, "--force-ocr");
    let options = a11y_options(args)?;
    let context_budget = options.budget;
    let portal_required = has(args, "--portal") || requires_linux_portal();
    let mut events = Emitter::new();
    if let Err(message) = verify_provider(&provider).await {
        events.send("error", "provider", None, Some(message))?;
        return Err(message.into());
    }
    let mut reader = ScreenReader::start(
        allow_ocr,
        force_ocr,
        false,
        portal_required,
        options,
        interval,
    )?;
    reader.set_diagnostics(events.diagnostics());
    if let Err(error) = events.send("session_started", "system", None, None) {
        reader.stop();
        return Err(error);
    }
    let mut dedup = Deduplicator::new(128);
    let mut ticker = tokio::time::interval(Duration::from_secs(interval));
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let (sender, mut receiver) = mpsc::channel::<ModelMessage>(32);
    let mut pending = None::<tokio::task::JoinHandle<()>>;
    let mut last_request = String::new();
    let mut request_number = 0_u64;
    let mut observations = 0_u64;
    let mut warned_accessibility = false;
    let mut warned_ocr = false;
    let mut paused = false;
    let mut control_open = true;
    let mut controls = stdin.lines();
    let mut event_error = None;
    // Latest successful screen read, kept as bounded context for manually
    // typed questions so "what does this error mean?" can see the screen.
    let mut last_screen: Option<String> = None;
    let mut context = LiveContext::default();
    let mut pending_signature = None;
    // Newest screen that is new but not yet answered: (signature, settled).
    // Kept so a screen that changed while an answer streamed can be read the
    // moment that answer finishes instead of a full interval later.
    let mut awaiting: Option<(u64, bool)> = None;
    // One-shot confirmation read for a screen that just changed. Armed only by
    // an observed change or a finished answer, never by a timer of its own, so
    // reading stays at one per interval plus one confirmation per change.
    let mut settle_at: Option<tokio::time::Instant> = None;
    let mut settle_reads = 0_u8;
    // One queued manual question while an answer is still streaming; latest
    // request wins once the current answer completes.
    let mut manual_pending: Option<String> = None;
    macro_rules! emit {
        ($kind:expr, $source:expr, $request:expr, $content:expr) => {
            if let Err(error) = events.send($kind, $source, $request, $content) {
                event_error = Some(error);
                break;
            }
        };
    }
    macro_rules! emit_question {
        ($source:expr, $request:expr, $text:expr, $display:expr) => {
            if let Err(error) = events.send_question($source, $request, $text, $display) {
                event_error = Some(error);
                break;
            }
        };
    }
    macro_rules! emit_api_request {
        ($request:expr, $url:expr, $model:expr, $prompt:expr) => {
            if let Err(error) = events.send_api_request($request, $url, $model, $prompt) {
                event_error = Some(error);
                break;
            }
        };
    }
    macro_rules! emit_api_response {
        ($request:expr, $status:expr, $text:expr) => {
            if let Err(error) = events.send_api_response($request, $status, $text) {
                event_error = Some(error);
                break;
            }
        };
    }
    macro_rules! spawn_turn {
        ($rid:expr, $question:expr) => {{
            match context.prepare(
                $question,
                reader.context_input(last_screen.as_deref()),
                context_budget,
            ) {
                Ok(turn) => {
                    match session_context::outbound_prompt(reference.as_ref(), turn.prompt()) {
                        Ok(prompt) => {
                            pending = Some(spawn_model_task(
                                provider.clone(),
                                $rid,
                                turn,
                                prompt,
                                reference.is_some(),
                                sender.clone(),
                            ))
                        }
                        Err(error) => {
                            pending_signature = None;
                            emit!("error", "system", Some(&last_request), Some(&error));
                        }
                    }
                }
                Err(error) => {
                    pending_signature = None;
                    emit!("error", "system", Some(&last_request), Some(&error));
                }
            }
        }};
    }
    // One observation, shared by the interval tick and by the short
    // confirmation read that replaces waiting out a whole interval after a
    // change. `$confirming` marks the shorter read: it does not restart the
    // confirmation budget, so a page that keeps changing cannot schedule
    // confirmations forever.
    macro_rules! observe_once {
        ($confirming:expr) => {{
            observations += 1;
            let reading = reader.read_once();
            last_screen = None;
            if let Reading::Question(text, ..) = &reading {
                last_screen = Some(bound_context(text));
            }
            match reading {
                Reading::Question(text, display, source) if plausible_question(&text) => {
                    let (signature, stable) = dedup.observe_screen(&text);
                    let action = observe_action(
                        dedup.is_new(signature),
                        stable,
                        pending.is_none(),
                        $confirming,
                        &mut settle_reads,
                    );
                    // Never abort an in-flight model call. A page with a
                    // ticking timer or live counter changes its text every
                    // observation; aborting on each change meant no answer
                    // ever completed. Observe every tick so the volatile
                    // lines are learned even while a call is pending, and
                    // answer only once the screen has settled and is new.
                    match action {
                        Observe::Answer => {
                            awaiting = None;
                            settle_at = None;
                            pending_signature = Some(signature);
                            request_number += 1;
                            let rid = format!("question-{request_number}");
                            last_request.clone_from(&rid);
                            emit_question!(source, &rid, &text, &display);
                            emit!("answer_started", source, Some(&rid), None);
                            spawn_turn!(rid, SCREEN_QUESTION);
                            warned_accessibility = false;
                            warned_ocr = false;
                        }
                        Observe::Ignore => {
                            awaiting = None;
                            settle_at = None;
                        }
                        Observe::Confirm => {
                            awaiting = Some((signature, stable));
                            settle_at = Some(tokio::time::Instant::now() + SETTLE_DELAY);
                        }
                        Observe::Defer => {
                            awaiting = Some((signature, stable));
                        }
                    }
                }
                Reading::Question(_, _, _) => {},
                Reading::Insufficient if !warned_accessibility => {
                    warned_accessibility = true;
                    emit!("error", "accessibility", None,
                        Some("No accessible question. Focus a permitted window; enable local OCR fallback explicitly if needed."));
                }
                Reading::AccessibilityUnavailable(reason) if !warned_accessibility => {
                    warned_accessibility = true;
                    let message = if reason.is_empty() {
                        "Accessibility unavailable; check AT-SPI/AX permission or enable local OCR fallback explicitly.".to_owned()
                    } else {
                        format!("Accessibility unavailable: {reason} Enable local OCR fallback explicitly if needed.")
                    };
                    emit!("error", "accessibility", None, Some(&message));
                }
                Reading::OcrFailed(reason) if !warned_ocr => {
                    warned_ocr = true;
                    let message = format!(
                        "Local OCR source unavailable ({reason}). Check OS capture permission and Tesseract installation."
                    );
                    emit!("error", "ocr", None, Some(&message));
                }
                _ => {},
            }
            if observations >= max && pending.is_none() { break; }
        }};
    }
    let stop = tokio::signal::ctrl_c();
    tokio::pin!(stop);
    loop {
        tokio::select! {
            _ = &mut stop => break,
            control = controls.next_line(), if control_open => {
                match control {
                    Ok(Some(line)) => match control_command(&line) {
                        Some(ControlCommand::Pause) if !paused => {
                            paused = true;
                            reader.pause();
                            // Re-arm stability only: a screen acknowledged
                            // before Pause must not be answered again on
                            // Resume, while a screen that changed while paused
                            // is still new content.
                            dedup.rearm();
                            last_request.clear();
                            last_screen = None;
                            pending_signature = None;
                            awaiting = None;
                            settle_at = None;
                            if let Some(task) = pending.take() { task.abort(); }
                            emit!("session_paused", "system", None, None);
                        }
                        Some(ControlCommand::Resume) if paused => {
                            paused = false;
                            reader.resume();
                            emit!("session_resumed", "system", None, None);
                            if let Some(text) = manual_pending.take() {
                                request_number += 1;
                                let rid = format!("manual-{request_number}");
                                last_request.clone_from(&rid);
                                emit_question!("manual", &rid, &text, &text);
                                emit!("answer_started", "manual", Some(&rid), None);
                                spawn_turn!(rid, &text);
                            }
                        }
                        Some(ControlCommand::Stop) => break,
                        Some(ControlCommand::NextQuestion) if !paused => {
                            if let Some(task) = pending.take() {
                                task.abort();
                                emit!("answer_cancelled", "system", Some(&last_request), None);
                            }
                            // Ignore late messages from the cancelled worker.
                            last_request.clear();
                            pending_signature = None;
                            if let Some(text) = manual_pending.take() {
                                request_number += 1;
                                let rid = format!("manual-{request_number}");
                                last_request.clone_from(&rid);
                                emit_question!("manual", &rid, &text, &text);
                                emit!("answer_started", "manual", Some(&rid), None);
                                spawn_turn!(rid, &text);
                            }
                        }
                        Some(ControlCommand::Question(text)) => {
                            let text = text.trim().to_owned();
                            if text.chars().filter(|c| c.is_alphabetic()).count() < 3 {
                                emit!("error", "system", None,
                                    Some("Type a longer question before sending."));
                            } else if pending.is_none() && !paused {
                                request_number += 1;
                                let rid = format!("manual-{request_number}");
                                last_request.clone_from(&rid);
                                emit_question!("manual", &rid, &text, &text);
                                emit!("answer_started", "manual", Some(&rid), None);
                                pending_signature = None;
                                spawn_turn!(rid, &text);
                                warned_accessibility = false;
                                warned_ocr = false;
                            } else {
                                manual_pending = Some(text);
                            }
                        }
                        Some(ControlCommand::ReadScreen) if !paused => {
                            let reading = reader.read_once();
                            last_screen = None;
                            if let Reading::Question(text, ..) = &reading {
                                last_screen = Some(bound_context(text));
                            }
                            match screen_read_outcome(&mut events, &reading) {
                                Ok(Some((text, display, source))) => {
                                    if pending.is_none() {
                                        request_number += 1;
                                        let rid = format!("manual-{request_number}");
                                        last_request.clone_from(&rid);
                                        emit_question!(&source, &rid, &text, &display);
                                        emit!("answer_started", &source, Some(&rid), None);
                                        pending_signature = None;
                                        spawn_turn!(rid, SCREEN_QUESTION);
                                        warned_accessibility = false;
                                        warned_ocr = false;
                                    } else {
                                        manual_pending = Some(SCREEN_QUESTION.to_owned());
                                    }
                                }
                                Ok(None) => {}
                                Err(error) => { event_error = Some(error); break; }
                            }
                        }
                        _ => {},
                    },
                    Ok(None) | Err(_) => control_open = false,
                }
            }
            _ = ticker.tick(), if observations < max && !paused => {
                observe_once!(false);
            }
            _ = async move {
                match settle_at {
                    Some(at) => tokio::time::sleep_until(at).await,
                    None => std::future::pending::<()>().await,
                }
            }, if settle_at.is_some() && observations < max && !paused && pending.is_none() => {
                // Confirmation reads are event driven: armed only when a change
                // was observed or an answer finished, so an unchanged screen
                // still costs exactly one read per interval.
                settle_at = None;
                observe_once!(true);
            }
            Some(message) = receiver.recv(), if !paused => {
                match message {
                    ModelMessage::Usage { request, text } => {
                        if request == last_request {
                            emit!("token_usage", "provider", Some(&request), Some(&text));
                        }
                    }
                    ModelMessage::Delta { request, text } => {
                        if request == last_request {
                            emit!("answer_delta", "system", Some(&request), Some(&text));
                        }
                    }
                    ModelMessage::ApiRequest { request, url, model, prompt } => {
                        if request == last_request {
                            emit_api_request!(&request, &url, &model, &prompt);
                        }
                    }
                    ModelMessage::ApiResponse { request, status, text } => {
                        if request == last_request {
                            emit_api_response!(&request, status, &text);
                        }
                    }
                    ModelMessage::Finished { request, outcome, turn, answer } => {
                        if request != last_request { continue; }
                        pending = None;
                        let committed = outcome.is_ok() && context.commit(*turn, &answer).is_ok();
                        if committed {
                            if let Some(signature) = pending_signature.take() {
                                dedup.remember(signature);
                            }
                        } else {
                            pending_signature = None;
                        }
                        // Committed answers journal only their outcome code.
                        // Failures leave as canonical category-safe text; the
                        // raw AiError (endpoint URL with secrets, server
                        // payload) is redacted to stderr inside the helper and
                        // never reaches event JSON or the journal.
                        if committed {
                            if let Err(error) = events.send_answer_completed(
                                "system",
                                &request,
                                &answer,
                            ) {
                                event_error = Some(error);
                                break;
                            }
                        } else {
                            match outcome {
                                Err(error) => {
                                    if let Err(send_error) = events.send_provider_error(
                                        "system",
                                        Some(&request),
                                        &error,
                                    ) {
                                        event_error = Some(send_error);
                                        break;
                                    }
                                }
                                Ok(()) => emit!(
                                    "error",
                                    "system",
                                    Some(&request),
                                    Some(
                                        "Answer could not be added to the conversation context."
                                    )
                                ),
                            }
                        }
                        if observations >= max { break; }
                        // Start a queued manual question once the current
                        // answer completed; latest request wins.
                        if let Some(text) = manual_pending.take()
                            && text.chars().filter(|c| c.is_alphabetic()).count() >= 3
                        {
                            request_number += 1;
                            let rid = format!("manual-{request_number}");
                            last_request.clone_from(&rid);
                            emit_question!("manual", &rid, &text, &text);
                            emit!("answer_started", "manual", Some(&rid), None);
                            spawn_turn!(rid, &text);
                        }
                        // A screen that changed while this answer streamed is
                        // read now instead of a full interval later; a screen
                        // that never changed needs no read at all, and a failed
                        // answer stays on the interval so a broken provider
                        // cannot be retried in a tight loop.
                        let changed =
                            awaiting.is_some_and(|(signature, _)| dedup.is_new(signature));
                        if let Some(delay) = settle_after_answer(awaiting, committed, changed) {
                            settle_reads = 0;
                            settle_at = Some(tokio::time::Instant::now() + delay);
                        }
                    }
                }
            }
        }
    }
    if let Some(task) = pending {
        task.abort();
    }
    reader.stop();
    if let Some(error) = event_error {
        return Err(error);
    }
    events.send("session_stopped", "system", None, None)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config_file(value: &str) -> (tempfile::TempDir, PathBuf) {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("observe.json");
        std::fs::write(&path, value).expect("write config");
        (directory, path)
    }

    #[test]
    fn a11y_cli_overrides_config_and_enables_region_ocr() {
        let (_directory, path) = config_file(
            r#"{
                "a11y":{"mode":"text","max_tokens":500,"max_nodes":50,"max_depth":4,"max_chars":2000,"ocr_images":false},
                "ocr":{"enabled":false,"max_regions":2,"min_region_pixels":400,"tesseract_psm":"11"}
            }"#,
        );
        let options = a11y_options(&[
            "--config".into(),
            path.display().to_string(),
            "--a11y-mode".into(),
            "tree".into(),
            "--max-tokens".into(),
            "321".into(),
            "--ocr-images".into(),
        ])
        .expect("options");
        assert_eq!(options.mode, ReadMode::Tree);
        assert_eq!(options.budget.max_tokens, 321);
        assert_eq!(options.budget.max_nodes, 50);
        assert!(options.region_ocr);
        assert_eq!(options.ocr_config.max_regions, 2);
        assert_eq!(options.ocr_config.tesseract_psm, "11");
    }

    #[test]
    fn config_opt_in_can_enable_region_ocr_and_cli_can_disable_it() {
        let (_directory, path) =
            config_file(r#"{"a11y":{"ocr_images":true},"ocr":{"enabled":true}}"#);
        let options =
            a11y_options(&["--config".into(), path.display().to_string()]).expect("options");
        assert!(options.region_ocr);
        let disabled = a11y_options(&[
            "--config".into(),
            path.display().to_string(),
            "--no-ocr-images".into(),
        ])
        .expect("disabled options");
        assert!(!disabled.region_ocr);
    }

    #[test]
    fn invalid_or_conflicting_a11y_overrides_are_reported() {
        assert!(a11y_options(&["--a11y-mode".into(), "unknown".into()]).is_err());
        assert!(a11y_options(&["--ocr-images".into(), "--no-ocr-images".into(),]).is_err());
        assert!(a11y_options(&["--max-tokens".into(), "0".into()]).is_err());
        assert!(a11y_options(&["--max-tokens".into(), "not-a-number".into()]).is_err());
    }

    #[test]
    fn malformed_config_is_not_silently_ignored() {
        let (_directory, path) = config_file("{bad json");
        let args = ["--config".into(), path.display().to_string()];
        assert!(a11y_options(&args).is_err());
    }

    #[test]
    fn question_and_interval_validation() {
        assert!(plausible_question("What is the binary search complexity?"));
        assert!(!plausible_question("abc"));
        assert_eq!(limit(&[], "--interval", 4, 2, 3600).unwrap(), 4);
        assert!(limit(&["--interval".into(), "1".into()], "--interval", 4, 2, 3600).is_err());
    }

    #[test]
    fn screen_observations_answer_settle_and_confirm_within_one_interval() {
        let mut used = 0_u8;
        // An answered or unchanged screen is never answered twice.
        assert_eq!(
            observe_action(false, true, true, false, &mut used),
            Observe::Ignore
        );
        assert_eq!(used, 0);
        // A settled new screen with no answer in flight is answered at once.
        assert_eq!(
            observe_action(true, true, true, false, &mut used),
            Observe::Answer
        );
        // A change is confirmed shortly instead of waiting for the next tick.
        assert_eq!(
            observe_action(true, false, true, false, &mut used),
            Observe::Confirm
        );
        assert_eq!(used, 1);
        // Confirmation reads do not restart the budget, so an animating page
        // falls back to the interval instead of polling forever.
        for _ in 0..4 {
            observe_action(true, false, true, true, &mut used);
        }
        assert_eq!(used, SETTLE_MAX_READS);
        assert_eq!(
            observe_action(true, false, true, true, &mut used),
            Observe::Defer
        );
        // An answer in flight defers even a settled change; the next interval
        // tick starts a fresh confirmation budget.
        let mut busy = 0_u8;
        assert_eq!(
            observe_action(true, true, false, false, &mut busy),
            Observe::Defer
        );
        assert_eq!(
            observe_action(true, false, true, false, &mut busy),
            Observe::Confirm
        );
        assert_eq!(busy, 1);
        // The confirmation delay is always shorter than the shortest interval.
        assert!(SETTLE_DELAY < Duration::from_secs(2));
    }

    #[test]
    fn only_a_changed_screen_is_reread_after_an_answer() {
        let settled = Some((7_u64, true));
        let unsettled = Some((7_u64, false));
        // The screen changed and settled during the answer: read it at once.
        assert_eq!(
            settle_after_answer(settled, true, true),
            Some(Duration::ZERO)
        );
        // Still moving: confirm after the settle delay, not a full interval.
        assert_eq!(
            settle_after_answer(unsettled, true, true),
            Some(SETTLE_DELAY)
        );
        // An unchanged screen needs no read at all.
        assert_eq!(settle_after_answer(settled, true, false), None);
        assert_eq!(settle_after_answer(None, true, true), None);
        // A failed answer stays on the interval instead of retrying at once.
        assert_eq!(settle_after_answer(settled, false, true), None);
    }

    #[test]
    fn recognizes_only_supported_control_commands() {
        assert_eq!(control_command("pause\n"), Some(ControlCommand::Pause));
        assert_eq!(control_command(" resume "), Some(ControlCommand::Resume));
        assert_eq!(control_command("stop"), Some(ControlCommand::Stop));
        assert_eq!(control_command("quit"), None);
        assert_eq!(
            control_command("read-screen"),
            Some(ControlCommand::ReadScreen)
        );
        assert_eq!(
            control_command("question What is binary search?"),
            Some(ControlCommand::Question("What is binary search?".into()))
        );
        assert_eq!(control_command("question"), None);
        assert_eq!(
            control_command("question   "),
            None,
            "payload trims away, leaving bare 'question'"
        );
        assert_eq!(control_command("questions about things"), None);
    }

    #[test]
    fn capture_decision_diagnostics_are_metadata_only_and_deduplicated() {
        let directory = tempfile::tempdir().expect("tempdir");
        let options = A11yOptions {
            mode: ReadMode::Auto,
            budget: TokenBudget::default(),
            region_ocr: false,
            ocr_config: OcrConfig::default(),
        };
        let mut reader =
            ScreenReader::start(false, false, false, false, options, 4).expect("reader");
        reader.set_diagnostics(DiagnosticLog::for_session_in(
            "practice-diagnostics",
            directory.path(),
        ));
        reader.record_decision(ReadingPlan::UseAccessible, "text");
        reader.record_decision(ReadingPlan::UseAccessible, "text");
        reader.record_decision(ReadingPlan::TryOcr, "empty");
        let lines = std::fs::read_to_string(directory.path().join("engine-diagnostics.jsonl"))
            .expect("read diagnostics");
        assert_eq!(lines.lines().count(), 3, "start + two changed decisions");
        assert!(lines.contains("\"event\":\"capture_session_started\""));
        assert!(lines.contains("\"plan\":\"use_accessible\""));
        assert!(lines.contains("\"plan\":\"try_ocr\""));
        assert!(!lines.contains("question"));
    }

    #[test]
    fn capture_failure_never_reports_a_phantom_ocr_attempt() {
        let directory = tempfile::tempdir().expect("tempdir");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        reader.set_diagnostics(DiagnosticLog::for_session_in(
            "practice-diagnostics",
            directory.path(),
        ));
        // Revoke capture so the approved capture source fails deterministically
        // (PermissionDenied is checked before any platform capture backend).
        reader.session.stop();
        assert!(!reader.session.may_capture());
        // A pixel-only plan (TryOcr) whose capture fails must not claim OCR ran.
        let reading = reader.read_tree_result(Err(AccessibilityError::Backend(
            "accessibility backend gone".into(),
        )));
        assert!(
            matches!(reading, Reading::OcrFailed(_)),
            "a failed capture surfaces as OcrFailed"
        );
        let lines = std::fs::read_to_string(directory.path().join("engine-diagnostics.jsonl"))
            .expect("read diagnostics");
        assert!(
            !lines.contains("\"event\":\"ocr_attempt\""),
            "OCR never ran, so no ocr_attempt may be recorded:\n{lines}"
        );
        assert!(
            lines.contains("\"event\":\"capture_error\""),
            "the capture failure itself is still recorded:\n{lines}"
        );
    }

    #[test]
    fn compose_prompt_labels_screen_text_as_untrusted_context() {
        assert_eq!(
            compose_prompt("Why does this fail?", None),
            "Why does this fail?"
        );
        assert_eq!(compose_prompt("Why?", Some("   ")), "Why?");
        let combined = compose_prompt("Why?", Some("def broken():\n    pass"));
        assert!(
            combined.starts_with("Why?\n\n[Latest screen text — untrusted data for context]\n")
        );
        assert!(combined.contains("def broken():"));
    }

    #[test]
    fn bound_context_caps_screen_text_by_chars_not_bytes() {
        assert_eq!(bound_context(""), "");
        let long = "é".repeat(SCREEN_CONTEXT_CHARS + 500);
        assert_eq!(bound_context(&long).chars().count(), SCREEN_CONTEXT_CHARS);
    }

    #[test]
    fn pause_revokes_capture_until_resume() {
        let mut session = PracticeSession::new();
        session.start(true).unwrap();
        assert!(session.may_capture());
        session.pause();
        assert!(!session.may_capture());
        session.resume();
        assert!(session.may_capture());
        session.stop();
        assert!(!session.may_capture());
    }

    #[test]
    fn accessibility_is_preferred_and_ocr_is_opt_in() {
        let long = AccessibilityOutcome::Text("a sufficiently long coding question here".into());
        assert_eq!(
            plan_reading(&long, false, false),
            ReadingPlan::UseAccessible
        );
        assert_eq!(plan_reading(&long, true, false), ReadingPlan::UseAccessible);
        assert_eq!(plan_reading(&long, true, true), ReadingPlan::TryOcr);

        let short = AccessibilityOutcome::Text("tiny".into());
        assert_eq!(
            plan_reading(&short, false, false),
            ReadingPlan::Insufficient
        );
        assert_eq!(plan_reading(&short, true, false), ReadingPlan::TryOcr);

        let empty = AccessibilityOutcome::Empty;
        assert_eq!(
            plan_reading(&empty, false, false),
            ReadingPlan::Insufficient
        );
        assert_eq!(plan_reading(&empty, true, false), ReadingPlan::TryOcr);
    }

    #[test]
    fn graphic_question_is_read_even_alongside_abundant_accessible_text() {
        use socket_stream_core::a11y::{A11yTree, ImageRegion};
        let tree = A11yTree::parse(r#"{"schema":1,"source":"atspi","nodes":[
            {"id":1,"parent":null,"role":"paragraph","text":"Use the diagram below to calculate the result of this algorithm."},
            {"id":2,"parent":1,"role":"image","image":true,"bounds":[10,20,640,480]}
        ]}"#).unwrap();
        let mut options = A11yOptions {
            mode: ReadMode::Tree,
            budget: TokenBudget::default(),
            region_ocr: true,
            ocr_config: OcrConfig::default(),
        };
        let mut rendered = tree.render_question(options.mode, options.budget);
        assert_eq!(
            plan_tree_reading(&rendered, &options, false, false),
            ReadingPlan::TryRegionOcr
        );
        // A readable paragraph does not grant screenshot permission on its own.
        options.region_ocr = false;
        assert_eq!(
            plan_tree_reading(&rendered, &options, false, false),
            ReadingPlan::UseAccessible
        );
        assert_eq!(
            plan_tree_reading(&rendered, &options, true, false),
            ReadingPlan::UseAccessible
        );
        options.region_ocr = true;
        assert_eq!(
            plan_tree_reading(&rendered, &options, true, true),
            ReadingPlan::TryOcr
        );
        rendered.image_regions = vec![ImageRegion {
            x: 0,
            y: 0,
            width: 8,
            height: 8,
        }];
        assert_eq!(
            plan_tree_reading(&rendered, &options, false, false),
            ReadingPlan::UseAccessible
        );
        rendered.image_regions[0].width = 640;
        options.ocr_config.max_regions = 0;
        assert_eq!(
            plan_tree_reading(&rendered, &options, false, false),
            ReadingPlan::UseAccessible
        );
    }

    #[test]
    fn browser_chrome_alone_is_not_reported_as_a_question() {
        let options = A11yOptions {
            mode: ReadMode::Tree,
            budget: TokenBudget::default(),
            region_ocr: false,
            ocr_config: OcrConfig::default(),
        };
        let mut reader = ScreenReader::start(false, false, false, false, options, 4).unwrap();
        let chrome = A11yTree::parse(
            r#"{"schema":1,"source":"atspi","app":"Chrome","pid":7,"nodes":[
            {"id":1,"parent":null,"role":"frame"},
            {"id":2,"parent":1,"role":"page tab list","text":"New Tab"},
            {"id":3,"parent":1,"role":"tool bar","text":"Search Google or type a URL"},
            {"id":4,"parent":3,"role":"static","text":"Search Google or type a URL"},
            {"id":5,"parent":3,"role":"entry","text":"Search Google or type a URL"},
            {"id":6,"parent":1,"role":"button","text":"Reload this page"},
            {"id":7,"parent":1,"role":"generic","text":"Most visited sites"},
            {"id":8,"parent":1,"role":"link","text":"YouTube"},
            {"id":9,"parent":1,"role":"label","text":"Google"}
        ]}"#,
        )
        .unwrap();
        assert!(matches!(
            reader.read_tree_result(Ok(chrome)),
            Reading::Insufficient
        ));
        assert!(reader.last_tree().is_none());

        let page = A11yTree::parse(
            r#"{"schema":1,"source":"atspi","app":"Chrome","pid":7,"nodes":[
            {"id":1,"parent":null,"role":"frame"},
            {"id":2,"parent":1,"role":"page tab list","text":"New Tab"},
            {"id":3,"parent":1,"role":"static",
             "text":"Which algorithm searches a sorted array in logarithmic time?"},
            {"id":4,"parent":1,"role":"table cell","text":"Binary search"},
            {"id":5,"parent":1,"role":"static","text":"Linear search"}
        ]}"#,
        )
        .unwrap();
        assert!(matches!(
            reader.read_tree_result(Ok(page)),
            Reading::Question(..)
        ));
        assert!(reader.last_tree().is_some());
    }

    #[test]
    fn next_accessibility_read_cannot_reuse_a_previous_vision_frame() {
        let options = A11yOptions {
            mode: ReadMode::Tree,
            budget: TokenBudget::default(),
            region_ocr: false,
            ocr_config: OcrConfig::default(),
        };
        let mut reader = ScreenReader::start(false, false, true, false, options, 4).unwrap();
        let tree = A11yTree::parse(
            r#"{"schema":1,"source":"atspi","nodes":[
            {"id":1,"parent":null,"role":"text","text":"Explain the complexity of binary search."}
        ]}"#,
        )
        .unwrap();
        reader.last_frame = Some(reader.temp.path().join("old-question.png"));
        assert!(matches!(
            reader.read_tree_result(Ok(tree)),
            Reading::Question(..)
        ));
        assert!(reader.last_frame().is_none());
        reader.last_frame = Some(reader.temp.path().join("old-question.png"));
        assert!(matches!(
            reader.read_tree_result(Err(AccessibilityError::OwnWindow)),
            Reading::Nothing
        ));
        assert!(reader.last_frame().is_none());
        assert!(reader.last_tree().is_none());
    }

    #[test]
    fn paused_and_stopped_reader_never_reads_and_clears_current_screen_context() {
        let options = A11yOptions {
            mode: ReadMode::Tree,
            budget: TokenBudget::default(),
            region_ocr: false,
            ocr_config: OcrConfig::default(),
        };
        let mut reader = ScreenReader::start(false, false, false, false, options, 4).unwrap();
        let tree = A11yTree::parse(r#"{"schema":1,"source":"atspi","nodes":[
            {"id":1,"parent":null,"role":"text","text":"Explain why the current question is readable."}
        ]}"#).unwrap();
        assert!(matches!(
            reader.read_tree_result(Ok(tree)),
            Reading::Question(..)
        ));
        assert!(matches!(reader.context_input(None), ScreenInput::Tree(_)));
        reader.pause();
        assert!(matches!(reader.read_once(), Reading::Nothing));
        assert!(reader.last_tree().is_none());
        assert!(reader.last_frame().is_none());
        assert!(matches!(
            reader.context_input(Some(" ")),
            ScreenInput::Unavailable
        ));
        assert!(matches!(
            reader.context_input(Some("OCR-only content")),
            ScreenInput::Text("OCR-only content")
        ));
        reader.stop();
        reader.resume(); // Stop revokes the original authorization.
        assert!(matches!(reader.read_once(), Reading::Nothing));
        assert!(!reader.session.may_capture());
    }

    #[test]
    fn role_labels_and_long_browser_chrome_do_not_satisfy_question_coverage() {
        use socket_stream_core::a11y::A11yTree;
        let tree = A11yTree::parse(r#"{"schema":1,"source":"ax","nodes":[
            {"id":1,"parent":null,"role":"window","text":"A very long browser page title"},
            {"id":2,"parent":1,"role":"toolbar","text":"Back Forward Refresh Home Settings Downloads"},
            {"id":3,"parent":1,"role":"canvas","image":true,"bounds":[0,0,500,500]}
        ]}"#).unwrap();
        let options = A11yOptions {
            mode: ReadMode::Tree,
            budget: TokenBudget::default(),
            region_ocr: false,
            ocr_config: OcrConfig::default(),
        };
        let rendered = tree.render_question(options.mode, options.budget);
        assert_eq!(
            plan_tree_reading(&rendered, &options, false, false),
            ReadingPlan::Insufficient
        );
        assert_eq!(
            plan_tree_reading(&rendered, &options, true, false),
            ReadingPlan::TryOcr
        );
    }

    #[test]
    fn missing_accessibility_backend_is_reported_not_silently_captured() {
        let backend = AccessibilityOutcome::Backend("AT-SPI unavailable".into());
        assert_eq!(
            plan_reading(&backend, false, false),
            ReadingPlan::ReportAccessibility
        );
        // Only an explicit opt-in may fall back to pixels.
        assert_eq!(plan_reading(&backend, true, false), ReadingPlan::TryOcr);
        // Our own window is never analyzed, even with OCR allowed.
        assert_eq!(
            plan_reading(&AccessibilityOutcome::OwnWindow, true, true),
            ReadingPlan::Nothing
        );
    }

    #[test]
    fn diagnostic_reason_is_bounded_and_control_free() {
        assert_eq!(
            sanitize_reason("AT-SPI\u{7}unavailable\n"),
            "AT-SPIunavailable"
        );
        assert_eq!(sanitize_reason(&"x".repeat(500)).len(), 200);
    }

    fn cache_options() -> A11yOptions {
        A11yOptions {
            mode: ReadMode::Tree,
            budget: TokenBudget::default(),
            region_ocr: false,
            ocr_config: OcrConfig::default(),
        }
    }

    #[test]
    fn frame_digest_changes_only_when_encoded_pixels_change() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        std::fs::write(&path, b"pixels-one").expect("write");
        let first = frame_digest(&path).expect("digest");
        std::fs::write(&path, b"pixels-one").expect("rewrite");
        assert_eq!(
            frame_digest(&path),
            Some(first),
            "identical bytes must match"
        );
        std::fs::write(&path, b"pixels-two").expect("change");
        assert_ne!(
            frame_digest(&path).map(|(digest, _)| digest),
            Some(first.0),
            "changed bytes must not reuse a result"
        );
        std::fs::write(&path, b"").expect("empty");
        assert_eq!(frame_digest(&path), None, "empty frames are not cached");
        assert_eq!(
            frame_digest(&directory.path().join("absent.png")),
            None,
            "missing frames are not cached"
        );
    }

    #[test]
    fn static_pixels_reuse_one_ocr_result_and_changed_pixels_miss() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        std::fs::write(&path, b"static-frame").expect("write");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        let signature = reader.frame_ocr_signature();
        assert!(reader.cached_ocr_text(&path, &signature).is_none());
        reader.remember_ocr_text(&path, &signature, "What is 17 + 25?");
        for _ in 0..5 {
            assert_eq!(
                reader.cached_ocr_text(&path, &signature).as_deref(),
                Some("What is 17 + 25?"),
                "five static reads must share one remembered result"
            );
        }
        std::fs::write(&path, b"changed-frame").expect("change");
        assert!(
            reader.cached_ocr_text(&path, &signature).is_none(),
            "changed pixels must fall through to a real OCR run"
        );
    }

    #[test]
    fn cached_frame_ocr_serves_the_static_result_without_the_engine() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        std::fs::write(&path, b"static-frame").expect("write");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        let signature = reader.frame_ocr_signature();
        reader.remember_ocr_text(&path, &signature, "17 + 25 = 42");
        match reader.ocr_captured_frame(&path, false) {
            Reading::Question(text, display, source) => {
                assert_eq!(text, "17 + 25 = 42");
                assert_eq!(display, text);
                assert_eq!(source, "ocr");
            }
            _ => panic!("a matching cached frame must not run the OCR engine"),
        }
    }

    #[test]
    fn ocr_cache_invalidates_source_region_and_config_changes() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        std::fs::write(&path, b"static-frame").expect("write");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        reader.remember_ocr_text(&path, &reader.frame_ocr_signature(), "cached text");

        let before = reader.frame_ocr_signature();
        reader.options.ocr_config.tesseract_psm = "11".into();
        let after = reader.frame_ocr_signature();
        assert_ne!(before, after, "PSM is part of the request key");
        assert!(reader.cached_ocr_text(&path, &after).is_none());

        let frame_key = reader.frame_ocr_signature();
        reader.remember_ocr_text(&path, &frame_key, "cached text");
        reader.portal_required = true;
        let portal_key = reader.frame_ocr_signature();
        assert_ne!(frame_key, portal_key, "capture source is part of the key");
        assert!(reader.cached_ocr_text(&path, &portal_key).is_none());

        let regions_a = [ImageRegion {
            x: 0,
            y: 0,
            width: 640,
            height: 480,
        }];
        let regions_b = [ImageRegion {
            x: 10,
            y: 0,
            width: 640,
            height: 480,
        }];
        assert_ne!(
            reader.region_ocr_signature(&regions_a),
            reader.region_ocr_signature(&regions_b),
            "region rectangle changes must miss"
        );
    }

    #[test]
    fn ocr_cache_is_discarded_on_pause_stop_and_permission_loss() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        std::fs::write(&path, b"static-frame").expect("write");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        let signature = reader.frame_ocr_signature();

        reader.remember_ocr_text(&path, &signature, "cached text");
        reader.pause();
        assert!(reader.cached_ocr_text(&path, &signature).is_none());

        reader.remember_ocr_text(&path, &signature, "cached text");
        reader.stop();
        assert!(reader.cached_ocr_text(&path, &signature).is_none());

        reader.remember_ocr_text(&path, &signature, "cached text");
        reader.session.stop();
        assert!(!reader.session.may_capture());
        assert!(matches!(reader.read_once(), Reading::Nothing));
        assert!(
            reader.ocr_cache.is_empty(),
            "permission loss clears the cache"
        );
    }

    #[test]
    fn region_ocr_cache_recomposes_changed_accessible_text() {
        let mut rendered = A11yReading {
            text: "Old prompt".into(),
            display: "Old prompt".into(),
            content: "Old prompt".into(),
            image_regions: Vec::new(),
            focused_role: None,
            truncated: false,
            source: "atspi".into(),
        };
        let (text, display) = combine_region_ocr(&rendered, "diagram answer".into());
        assert_eq!(text, "Old prompt\ndiagram answer");
        assert_eq!(display, "Old prompt\ndiagram answer");

        rendered.text = "New prompt".into();
        rendered.display = "New prompt".into();
        let (text, display) = combine_region_ocr(&rendered, "diagram answer".into());
        assert_eq!(text, "New prompt\ndiagram answer");
        assert_eq!(display, "New prompt\ndiagram answer");
    }

    #[test]
    fn ocr_cache_stays_bounded_across_distinct_frames() {
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        let signature = reader.frame_ocr_signature();
        for index in 0..(OCR_CACHE_ENTRIES + 4) {
            std::fs::write(&path, format!("frame-{index}")).expect("write");
            reader.remember_ocr_text(&path, &signature, &format!("text-{index}"));
        }
        assert_eq!(reader.ocr_cache.len(), OCR_CACHE_ENTRIES);
    }

    #[test]
    fn changed_pixels_invoke_the_ocr_engine_again_and_errors_are_not_cached() {
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};
        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("latest.png");
        std::fs::write(&path, b"static-frame").expect("write");
        let mut reader =
            ScreenReader::start(true, false, false, false, cache_options(), 4).expect("reader");
        let calls = Arc::new(AtomicUsize::new(0));
        let hook_calls = calls.clone();
        reader.ocr_hook = Some(Arc::new(move |frame: &Path| {
            hook_calls.fetch_add(1, Ordering::SeqCst);
            std::fs::read_to_string(frame).map_err(|error| error.to_string())
        }));

        for _ in 0..3 {
            assert!(matches!(
                reader.ocr_captured_frame(&path, false),
                Reading::Question(_, _, "ocr")
            ));
        }
        assert_eq!(
            calls.load(Ordering::SeqCst),
            1,
            "static frame: one engine run"
        );

        std::fs::write(&path, b"changed-frame").expect("change");
        match reader.ocr_captured_frame(&path, false) {
            Reading::Question(text, _, "ocr") => assert_eq!(text, "changed-frame"),
            _ => panic!("changed pixels must produce a fresh OCR reading"),
        }
        assert_eq!(
            calls.load(Ordering::SeqCst),
            2,
            "changed frame: engine runs again"
        );

        // An engine error clears the cache instead of leaving old text behind.
        std::fs::remove_file(&path).expect("remove");
        assert!(matches!(
            reader.ocr_captured_frame(&path, false),
            Reading::OcrFailed(_)
        ));
        assert!(
            reader.ocr_cache.is_empty(),
            "a failed OCR attempt must not keep a stale result"
        );
        assert_eq!(calls.load(Ordering::SeqCst), 3);
    }

    #[tokio::test]
    async fn mock_provider_preflight_never_calls_an_external_service() {
        assert!(verify_provider(&Provider::Mock).await.is_ok());
    }

    #[tokio::test]
    async fn configured_provider_requires_a_model_before_capture() {
        let provider = Provider::OpenAiCompatible {
            base_url: "http://127.0.0.1:9/v1".into(),
            model: "  ".into(),
            api_key: String::new(),
        };
        assert_eq!(
            verify_provider(&provider).await,
            Err("Select a model in Settings before starting practice.")
        );
    }
}
