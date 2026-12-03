//! Continuous, local Moonshine STT feeding the normal streaming answer UI.
//! Capture and inference are separate owned children. Pause destroys both and
//! discards pending speech; Resume starts a fresh audio stream. With
//! --read-screen, a parallel reader keeps the latest screen text (and, for
//! OpenAI-compatible providers, a screenshot for model vision) so spoken and
//! manually typed questions are answered with on-screen context.
use crate::hex_stream::{HexEndpoint, HexEvent, SampleFormat, StreamSession};
use crate::live_context::{LiveContext, LiveTurn, SCREEN_QUESTION, ScreenInput};
use crate::live_events::Emitter;
use crate::live_observe::{ScreenReader, a11y_options, bound_context, plausible_question};
use crate::session_context;
use crate::turn_gate::{
    SpeechRole, SpokenTranscript, TurnGate, clean_spoken_segment_bounded, with_spoken_context,
};
use socket_stream_core::a11y::{A11yTree, TokenBudget};
use socket_stream_core::ai::{ApiEvent, MAX_IMAGE_BYTES, Provider, TokenUsage};
use socket_stream_core::context::Deduplicator;
use socket_stream_core::conversation::ConversationMessage;
use socket_stream_core::diagnostics::{redact_error_detail, ui_error_message};
use std::io::BufRead;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::{mpsc, watch};
use tokio::task::JoinHandle;
use tokio::time::{Duration, Instant};

const MAX_EVENT: u64 = 128 * 1024;
const MAX_TEXT: usize = 8000;
/// Longest stdin control line: "question " plus a bounded manual question.
const MAX_CONTROL_LINE: usize = 9_000;
/// Longest manual question accepted over stdin after the "question " prefix.
const MAX_MANUAL_QUESTION: usize = 8_000;
const SPEECH_IDLE: Duration = Duration::from_millis(900);
const SPEECH_MAX_WAIT: Duration = Duration::from_secs(8);
const MAX_ARCHIVE_AUDIO_BYTES: u64 = 16_000 * 2 * 60 * 60 * 2;

fn create_archive(parent: &Path) -> Result<(std::fs::File, std::fs::File, PathBuf), String> {
    if !parent.is_absolute() || !parent.is_dir() {
        return Err("Choose an existing absolute folder for the session archive.".into());
    }
    let mut builder = tempfile::Builder::new();
    builder.prefix("socketstream-session-");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        builder.permissions(std::fs::Permissions::from_mode(0o700));
    }
    let dir = builder
        .tempdir_in(parent)
        .map_err(|_| "Cannot create a private session archive folder.")?;
    let audio = dir.path().join("audio.s16le");
    let events = dir.path().join("conversation.jsonl");
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let audio = options
        .open(&audio)
        .map_err(|_| "Cannot create session audio file.")?;
    let log = options
        .open(events)
        .map_err(|_| "Cannot create session conversation file.")?;
    Ok((log, audio, dir.keep()))
}

fn speech_due(first: Instant, now: Instant) -> Instant {
    (now + SPEECH_IDLE).min(first + SPEECH_MAX_WAIT)
}

fn option(args: &[String], flag: &str) -> Option<String> {
    args.windows(2).find(|p| p[0] == flag).map(|p| p[1].clone())
}

fn has(args: &[String], flag: &str) -> bool {
    args.iter().any(|arg| arg == flag)
}

fn bounded_u64(
    args: &[String],
    flag: &str,
    default: u64,
    lower: u64,
    upper: u64,
) -> Result<u64, String> {
    let value = option(args, flag)
        .map(|raw| {
            raw.parse::<u64>()
                .map_err(|_| format!("{flag} must be an integer"))
        })
        .transpose()?
        .unwrap_or(default);
    if !(lower..=upper).contains(&value) {
        return Err(format!("{flag} must be {lower}..{upper}"));
    }
    Ok(value)
}

/// One parallel screen-reading outcome delivered to the session loop.
struct ScreenUpdate {
    generation: u64,
    /// Role-free panel rendering (bounded).
    display: String,
    /// Bounded model context text.
    context: String,
    tree: Option<A11yTree>,
    source: &'static str,
    /// "ok" or "unavailable".
    status: &'static str,
    /// Path of the retained screenshot, when vision is enabled.
    frame: Option<PathBuf>,
    /// True when the read was explicitly requested via the read-screen
    /// control; such reads become questions, automatic reads do not.
    manual: bool,
}

/// Signals from the session loop to the blocking reader thread.
enum ReaderSignal {
    Read(u64),
    Pause,
    Resume(u64),
    Stop,
}

/// Decode one control line. Pure so the protocol is testable without stdin.
fn control_line(line: &str) -> Option<Result<Control, String>> {
    let trimmed = line.trim();
    match trimmed {
        "pause" => return Some(Ok(Control::Pause)),
        "resume" => return Some(Ok(Control::Resume)),
        "stop" => return Some(Ok(Control::Stop)),
        "read-screen" => return Some(Ok(Control::ReadScreen)),
        "" => return None,
        _ => {}
    }
    if let Some(role) = trimmed.strip_prefix("speaker ") {
        return Some(SpeechRole::parse(role).map(Control::Speaker));
    }
    trimmed.strip_prefix("question ").map(|rest| {
        let text = rest.trim();
        if text.is_empty() {
            Err("Type a question after the question command.".into())
        } else if text.len() > MAX_MANUAL_QUESTION {
            Err("Manual question is too long.".into())
        } else {
            Ok(Control::Question(text.to_owned()))
        }
    })
}

enum Control {
    Pause,
    Resume,
    Stop,
    ReadScreen,
    Question(String),
    Speaker(SpeechRole),
}

#[derive(Debug, PartialEq)]
enum SpeechEvent {
    Ready,
    Partial(String),
    Final(String),
    Checkpoint,
}

fn parse_event(bytes: &[u8]) -> Result<SpeechEvent, String> {
    let value: serde_json::Value = serde_json::from_slice(bytes)
        .map_err(|_| "Invalid local speech event; rebuild or reinstall SocketStream.")?;
    let text = value["text"].as_str().unwrap_or("");
    if text.chars().count() > MAX_TEXT {
        return Err("Local speech transcript exceeded its limit.".into());
    }
    match value["type"].as_str() {
        Some("ready") => Ok(SpeechEvent::Ready),
        Some("partial") => Ok(SpeechEvent::Partial(text.into())),
        Some("final") => Ok(SpeechEvent::Final(text.into())),
        Some("checkpoint") => Ok(SpeechEvent::Checkpoint),
        _ => Err("Local speech worker failed; verify the speech runtime and model.".into()),
    }
}

async fn read_event<R: tokio::io::AsyncBufRead + Unpin>(
    reader: &mut R,
) -> Result<SpeechEvent, String> {
    let mut bytes = Vec::new();
    let count = reader
        .take(MAX_EVENT + 1)
        .read_until(b'\n', &mut bytes)
        .await
        .map_err(|_| "Local speech event channel failed.")?;
    if count == 0 {
        return Err("Audio stream ended; check the selected device and OS permission.".into());
    }
    if bytes.len() as u64 > MAX_EVENT || bytes.last() != Some(&b'\n') {
        return Err("Invalid or oversized local speech event.".into());
    }
    parse_event(&bytes)
}

fn child(command: &mut Command) -> Result<Child, String> {
    command
        .kill_on_drop(true)
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| {
            "Audio helper unavailable; rebuild the speech runtime and native helpers.".into()
        })
}

async fn capture_command(root: &Path, source: &str, device: &str) -> Result<Command, String> {
    if cfg!(target_os = "macos") {
        if device != "default" {
            return Err(
                "Built-in macOS listening uses the default input selected in System Settings."
                    .into(),
            );
        }
        let mut cmd = Command::new(root.join("target/native-helpers/socket_stream_audio_stream"));
        cmd.args(["--authorized", "--source", source]);
        return Ok(cmd);
    }
    if !cfg!(target_os = "linux") {
        return Err("Built-in audio capture is supported on macOS and Linux only.".into());
    }
    let mut input = device.to_owned();
    if source == "system" && device == "default" {
        let result = tokio::time::timeout(
            Duration::from_secs(3),
            Command::new("pactl")
                .arg("get-default-sink")
                .kill_on_drop(true)
                .output(),
        )
        .await
        .map_err(|_| "Audio sink lookup timed out.")?
        .map_err(|_| "Install PulseAudio/PipeWire's pactl tool.")?;
        let sink = String::from_utf8_lossy(&result.stdout).trim().to_owned();
        if !result.status.success() || sink.is_empty() || sink.len() > 1024 {
            return Err(
                "Default playback monitor unavailable; select an explicit monitor device.".into(),
            );
        }
        input = format!("{sink}.monitor");
    }
    let mut cmd = Command::new("ffmpeg");
    cmd.args([
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "pulse",
        "-i",
        &input,
        "-ar",
        "16000",
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
        "-f",
        "s16le",
        "pipe:1",
    ]);
    Ok(cmd)
}

struct SpeechSession {
    worker: Option<Child>,
    capture: Option<Child>,
    tasks: Vec<JoinHandle<()>>,
    hex: Option<OwnedHexStream>,
}

#[derive(Clone, Copy)]
enum LocalWorker {
    Moonshine,
    Embedded,
}

impl LocalWorker {
    fn command(self, root: &Path) -> Result<Command, String> {
        let helpers = root.join("target/native-helpers");
        let mut command = match self {
            Self::Moonshine => Command::new(
                helpers.join("moonshine/socket_stream_moonshine/socket_stream_moonshine"),
            ),
            Self::Embedded => Command::new(helpers.join("socket_stream_transcribe")),
        };
        if !Path::new(command.as_std().get_program()).is_file() {
            return Err(match self {
                Self::Moonshine => {
                    "Built-in Moonshine is missing. Build it with scripts/build-moonshine.py."
                }
                Self::Embedded => {
                    "Embedded transcription worker is missing. Rebuild or reinstall SocketStream."
                }
            }
            .into());
        }
        if matches!(self, Self::Embedded) {
            let model = helpers.join("transcribe-model.gguf");
            if !model.is_file() {
                return Err(
                    "Embedded transcription model is missing. Rebuild or reinstall SocketStream."
                        .into(),
                );
            }
            command.arg("--model").arg(model);
        }
        Ok(command)
    }
}

struct OwnedHexStream(Option<Arc<StreamSession>>);

impl OwnedHexStream {
    fn cancellation(&mut self) -> Option<JoinHandle<()>> {
        let stream = self.0.take()?;
        Some(tokio::task::spawn_blocking(move || {
            let _ = stream.cancel();
        }))
    }

    fn stream(&self) -> Arc<StreamSession> {
        Arc::clone(self.0.as_ref().expect("active Hex stream"))
    }
}

impl Drop for OwnedHexStream {
    fn drop(&mut self) {
        // Also cancel if Stop interrupts initialization or an event fails.
        self.cancellation();
    }
}

impl Drop for SpeechSession {
    fn drop(&mut self) {
        for task in &self.tasks {
            task.abort();
        }
        // Child::kill_on_drop also covers cancellation during initialization.
    }
}

impl SpeechSession {
    async fn start(
        root: &Path,
        engine: LocalWorker,
        source: &str,
        device: &str,
        generation: u64,
        tx: mpsc::Sender<(u64, Result<SpeechEvent, String>)>,
        archive_audio: Option<&std::fs::File>,
    ) -> Result<Self, String> {
        let worker = child(
            engine
                .command(root)?
                .stdin(Stdio::piped())
                .stdout(Stdio::piped()),
        )?;
        let mut session = Self {
            worker: Some(worker),
            capture: None,
            tasks: Vec::new(),
            hex: None,
        };
        let mut reader = BufReader::new(
            session
                .worker
                .as_mut()
                .expect("speech worker was just started")
                .stdout
                .take()
                .ok_or("Missing speech event pipe.")?,
        );
        if tokio::time::timeout(Duration::from_secs(30), read_event(&mut reader))
            .await
            .map_err(|_| "Local speech model initialization timed out.")??
            != SpeechEvent::Ready
        {
            return Err("Local speech model did not initialize correctly.".into());
        }
        // No device is opened until the local model is ready.
        let archive = archive_audio
            .map(std::fs::File::try_clone)
            .transpose()
            .map_err(|_| "Cannot access session audio file.")?
            .map(tokio::fs::File::from_std);
        let mut cmd = capture_command(root, source, device).await?;
        let mut capture = child(cmd.stdin(Stdio::null()).stdout(Stdio::piped()))?;
        let mut audio = capture.stdout.take().ok_or("Missing audio pipe.")?;
        session.capture = Some(capture);
        let mut input = session
            .worker
            .as_mut()
            .expect("speech worker was just started")
            .stdin
            .take()
            .ok_or("Missing speech input pipe.")?;
        let pump_tx = tx.clone();
        session.tasks.push(tokio::spawn(async move {
            // Tokio copy uses a fixed buffer; OS pipes provide backpressure.
            let reason = match archive {
                Some(mut file) => {
                    match archive_audio_stream(&mut audio, &mut input, &mut file).await {
                        Ok(()) => "Audio input stopped; check the device and OS permission.",
                        Err(reason) => reason,
                    }
                }
                None => {
                    let _ = tokio::io::copy(&mut audio, &mut input).await;
                    "Audio input stopped; check the device and OS permission."
                }
            };
            drop(input);
            let _ = pump_tx.send((generation, Err(reason.into()))).await;
        }));
        session.tasks.push(tokio::spawn(async move {
            loop {
                let event = read_event(&mut reader).await;
                let failed = event.is_err();
                if tx.send((generation, event)).await.is_err() || failed {
                    break;
                }
            }
        }));
        Ok(session)
    }

    async fn stop(&mut self) {
        for task in &self.tasks {
            task.abort();
        }
        if let Some(capture) = &mut self.capture {
            let _ = capture.kill().await;
        }
        if let Some(worker) = &mut self.worker {
            let _ = worker.kill().await;
        }
        if let Some(task) = self.hex.as_mut().and_then(OwnedHexStream::cancellation) {
            let _ = task.await;
        }
        for task in self.tasks.drain(..) {
            let _ = task.await;
        }
    }

    async fn start_hex(
        root: &Path,
        source: &str,
        device: &str,
        generation: u64,
        tx: mpsc::Sender<(u64, Result<SpeechEvent, String>)>,
        archive_audio: Option<&std::fs::File>,
    ) -> Result<Self, String> {
        let hex = tokio::task::spawn_blocking(|| {
            let endpoint = HexEndpoint::discover()
                .map_err(|_| "Open Hex with local API v2 enabled and a dictation model loaded.")?;
            if !endpoint.streams_available().unwrap_or(false) {
                return Err(
                    "Hex live streaming is unavailable. Open Hex with a supported dictation model.",
                );
            }
            endpoint
                .start(SampleFormat::S16Le)
                .map(|stream| OwnedHexStream(Some(Arc::new(stream))))
                .map_err(|error| match error.code() {
                    Some("stream-busy") => "Hex is busy with another transcription stream.",
                    Some("model-not-loaded") => "Load a dictation model in Hex before listening.",
                    _ => "Could not start the local Hex transcription stream.",
                })
        })
        .await
        .map_err(|_| "Hex initialization failed.")??;
        let archive = archive_audio
            .map(std::fs::File::try_clone)
            .transpose()
            .map_err(|_| "Cannot access session audio file.")?
            .map(tokio::fs::File::from_std);
        let mut command = capture_command(root, source, device).await?;
        let mut capture = child(command.stdin(Stdio::null()).stdout(Stdio::piped()))?;
        let audio = capture.stdout.take().ok_or("Missing audio pipe.")?;
        let stream = hex.stream();
        let events_tx = tx.clone();
        let events = tokio::task::spawn_blocking(move || {
            let _ = stream.events(|event| match event {
                HexEvent::Partial {
                    stable, tentative, ..
                } => events_tx
                    .blocking_send((
                        generation,
                        Ok(SpeechEvent::Partial(
                            format!("{stable}{tentative}")
                                .chars()
                                .take(MAX_TEXT)
                                .collect(),
                        )),
                    ))
                    .is_ok(),
                HexEvent::Segment(segment) => events_tx
                    .blocking_send((
                        generation,
                        Ok(SpeechEvent::Final(
                            segment.text.chars().take(MAX_TEXT).collect(),
                        )),
                    ))
                    .is_ok(),
                _ => true,
            });
            let _ = events_tx.blocking_send((
                generation,
                Err("Hex transcription ended; check the running Hex app.".into()),
            ));
        });
        let stream = hex.stream();
        let pump = tokio::spawn(async move {
            let reason = pump_hex_audio(stream, audio, archive).await;
            let _ = tx.send((generation, Err(reason.into()))).await;
        });
        // The blocking events reader is released by cancellation; don't join it
        // on the session loop (it can be sending to the bounded event channel).
        drop(events);
        Ok(Self {
            worker: None,
            capture: Some(capture),
            tasks: vec![pump],
            hex: Some(hex),
        })
    }
}

async fn pump_hex_audio(
    stream: Arc<StreamSession>,
    mut audio: impl tokio::io::AsyncRead + Unpin,
    mut archive: Option<tokio::fs::File>,
) -> &'static str {
    let mut written = match &mut archive {
        Some(file) => match file.metadata().await {
            Ok(metadata) => metadata.len(),
            Err(_) => return "Cannot access session audio file.",
        },
        None => 0,
    };
    loop {
        let mut chunk = vec![0; 3200]; // 100 ms at 16 kHz s16le mono.
        if audio.read_exact(&mut chunk).await.is_err() {
            return "Audio input stopped; check the device and OS permission.";
        }
        if let Some(file) = &mut archive {
            written = written.saturating_add(chunk.len() as u64);
            if written > MAX_ARCHIVE_AUDIO_BYTES || file.write_all(&chunk).await.is_err() {
                return "Session audio archive reached its limit or could not be written.";
            }
        }
        let stream = Arc::clone(&stream);
        if !matches!(
            tokio::task::spawn_blocking(move || stream.push_pcm(&chunk)).await,
            Ok(Ok(()))
        ) {
            return "Hex could not accept local audio; check the running Hex app.";
        }
    }
}

async fn archive_audio_stream(
    audio: &mut (impl tokio::io::AsyncRead + Unpin),
    input: &mut (impl tokio::io::AsyncWrite + Unpin),
    file: &mut tokio::fs::File,
) -> Result<(), &'static str> {
    let mut written = file
        .metadata()
        .await
        .map_err(|_| "Cannot read session audio size.")?
        .len();
    let mut buffer = [0_u8; 4096];
    loop {
        let count = audio
            .read(&mut buffer)
            .await
            .map_err(|_| "Cannot read capture stream.")?;
        if count == 0 {
            return Ok(());
        }
        written += count as u64;
        if written > MAX_ARCHIVE_AUDIO_BYTES {
            return Err("Session archive reached its audio size limit; start a new session.");
        }
        file.write_all(&buffer[..count])
            .await
            .map_err(|_| "Cannot write session audio.")?;
        file.flush()
            .await
            .map_err(|_| "Cannot flush session audio.")?;
        input
            .write_all(&buffer[..count])
            .await
            .map_err(|_| "Cannot send audio to speech worker.")?;
    }
}

#[derive(Default)]
struct Transcript {
    /// Full ordered, bounded history of finalized speech. Persists across
    /// pause/resume so follow-up questions can resolve against earlier speech;
    /// discarded only when the session ends.
    spoken: SpokenTranscript,
    /// Finalized speech since the last answered question; the current utterance.
    pending: String,
    last_final: Option<String>,
    /// The assistant's last generated answer, kept only as an echo filter so
    /// captured TTS/playback of our own answer never enters the spoken history.
    last_answer: Option<String>,
}

impl Transcript {
    fn finalize(&mut self, text: &str) -> bool {
        let text = text.trim();
        if text.is_empty() || self.last_final.as_deref() == Some(text) {
            return false;
        }
        self.last_final = Some(text.to_owned());
        if !self.spoken.finalize(text, self.last_answer.as_deref()) {
            // Empty after cleaning, a captured echo of our own answer, or a
            // duplicate final: never becomes part of the pending question.
            return false;
        }
        if !self.pending.is_empty() {
            self.pending.push(' ');
        }
        self.pending.push_str(text);
        self.pending = self
            .pending
            .chars()
            .rev()
            .take(MAX_TEXT)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect();
        true
    }

    fn display(&self, partial: &str) -> String {
        self.spoken
            .segments()
            .chain(std::iter::once(partial))
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join("\n")
    }

    /// Ordered context includes setup and constraints that did not trigger an answer.
    fn context(&self) -> Option<String> {
        self.spoken.context()
    }

    fn remember_answer(&mut self, answer: &str) {
        self.last_answer = Some(answer.chars().take(MAX_TEXT).collect::<String>());
    }

    fn reset_spoken(&mut self) {
        self.spoken = SpokenTranscript::default();
        self.last_answer = None;
    }
}

#[derive(Clone, Default)]
struct AnswerView {
    text: String,
    done: bool,
    failed: bool,
    error: Option<String>,
    usage: Option<TokenUsage>,
}

struct AnswerTask(JoinHandle<()>);
impl Drop for AnswerTask {
    fn drop(&mut self) {
        self.0.abort();
    }
}

fn start_answer(
    provider: Provider,
    prompt: String,
    history: Vec<ConversationMessage>,
    image: Option<Vec<u8>>,
) -> (AnswerTask, watch::Receiver<AnswerView>) {
    let (tx, rx) = watch::channel(AnswerView::default());
    let task = tokio::spawn(async move {
        let (deltas, mut incoming) = mpsc::channel::<String>(32);
        let (meta, mut metadata) = mpsc::channel::<ApiEvent>(8);
        let inference = socket_stream_core::ai::stream_answer_with_history(
            &provider,
            &prompt,
            &history,
            image.as_deref(),
            &deltas,
            Some(&meta),
        );
        tokio::pin!(inference);
        let append = |delta: String| {
            tx.send_modify(|view| {
                let room = 64_000_usize.saturating_sub(view.text.chars().count());
                view.text.extend(delta.chars().take(room));
            });
        };
        let result = loop {
            tokio::select! {
                Some(delta) = incoming.recv() => append(delta),
                Some(event) = metadata.recv() => {
                    if let ApiEvent::Usage(usage) = event {
                        tx.send_modify(|view| view.usage = Some(usage));
                    }
                }
                result = &mut inference => break result,
            }
        };
        while let Ok(delta) = incoming.try_recv() {
            append(delta);
        }
        while let Ok(event) = metadata.try_recv() {
            if let ApiEvent::Usage(usage) = event {
                tx.send_modify(|view| view.usage = Some(usage));
            }
        }
        tx.send_modify(|view| {
            view.done = true;
            view.failed = result.is_err();
            view.error = result.as_ref().err().map(|error| {
                let raw = error.to_string();
                eprintln!("provider error detail: {}", redact_error_detail(&raw));
                ui_error_message(&raw, "provider")
            });
        });
    });
    (AnswerTask(task), rx)
}

fn controls() -> mpsc::Receiver<String> {
    let (tx, rx) = mpsc::channel(8);
    std::thread::spawn(move || {
        let stdin = std::io::stdin();
        let mut reader = stdin.lock();
        loop {
            let mut bytes = Vec::new();
            if std::io::Read::take(&mut reader, MAX_CONTROL_LINE as u64)
                .read_until(b'\n', &mut bytes)
                .unwrap_or(0)
                == 0
            {
                break;
            }
            if bytes.len() > MAX_CONTROL_LINE {
                break;
            }
            let line = String::from_utf8_lossy(&bytes).trim().to_owned();
            // Forward pause/resume/stop/read-screen and bounded "question …"
            // lines; anything else is ignored so stray input cannot kill the
            // session.
            let recognized = matches!(
                line.as_str(),
                "pause" | "resume" | "stop" | "read-screen" | "next-question"
            ) || line.starts_with("question ")
                || line.starts_with("speaker ");
            if recognized && tx.blocking_send(line).is_err() {
                break;
            }
        }
    });
    rx
}

/// Read the screen once and deliver the outcome. Automatic interval reads
/// only carry context; manual reads (from the panel's Capture button) become
/// questions in the session loop.
fn deliver_read(
    reader: &mut ScreenReader,
    updates: &tokio::sync::mpsc::UnboundedSender<ScreenUpdate>,
    manual: bool,
    generation: u64,
) {
    use crate::live_observe::Reading;
    let reading = reader.read_once();
    let frame = reader.last_frame().map(Path::to_path_buf);
    let tree = reader.last_tree().cloned();
    let update = match reading {
        Reading::Question(text, display, source) => {
            let context = bound_context(&text);
            let empty = context.trim().is_empty();
            ScreenUpdate {
                generation,
                display,
                context,
                tree,
                source,
                status: if empty { "unavailable" } else { "ok" },
                frame,
                manual,
            }
        }
        Reading::Nothing => ScreenUpdate {
            generation,
            display: String::new(),
            context: String::new(),
            tree: None,
            source: "system",
            status: "unavailable",
            frame,
            manual,
        },
        Reading::Insufficient => ScreenUpdate {
            generation,
            display: "No readable content on the focused window. Enable local OCR fallback for screenshots.".into(),
            context: String::new(),
            tree: None,
            source: "system",
            status: "unavailable",
            frame,
            manual,
        },
        Reading::AccessibilityUnavailable(reason) => ScreenUpdate {
            generation,
            display: if reason.is_empty() {
                "Accessibility unavailable; enable local OCR fallback for screenshots.".into()
            } else {
                format!("Accessibility unavailable: {reason}")
            },
            context: String::new(),
            tree: None,
            source: "system",
            status: "unavailable",
            frame,
            manual,
        },
        Reading::OcrFailed(reason) => ScreenUpdate {
            generation,
            display: format!("Screenshot read failed: {reason}"),
            context: String::new(),
            tree: None,
            source: "system",
            status: "unavailable",
            frame,
            manual,
        },
    };
    let _ = updates.send(update);
}

/// Start the parallel screen-reading thread. It performs one immediate read,
/// then reads on the interval, delivering every outcome to the session loop.
/// Dropping the returned signal sender stops the thread.
fn start_screen_reader(
    args: &[String],
) -> (
    tokio::sync::mpsc::UnboundedReceiver<ScreenUpdate>,
    std::sync::mpsc::Sender<ReaderSignal>,
) {
    let (updates_tx, updates_rx) = tokio::sync::mpsc::unbounded_channel::<ScreenUpdate>();
    let (signals_tx, signals_rx) = std::sync::mpsc::channel::<ReaderSignal>();
    let args = args.to_vec();
    std::thread::spawn(move || {
        let interval = bounded_u64(&args, "--read-interval", 5, 2, 3600).unwrap_or(5);
        let (reader, options_error) = match a11y_options(&args) {
            Ok(options) => {
                let allow_ocr = has(&args, "--allow-ocr") || has(&args, "--force-ocr");
                let force_ocr = has(&args, "--force-ocr");
                let vision = !has(&args, "--no-vision");
                match ScreenReader::start(
                    allow_ocr,
                    force_ocr,
                    vision,
                    has(&args, "--portal") || socket_stream_core::capture::requires_linux_portal(),
                    options,
                    interval,
                ) {
                    Ok(reader) => (Some(reader), None),
                    Err(message) => (None, Some(message)),
                }
            }
            Err(message) => (None, Some(message)),
        };
        let mut reader = match reader {
            Some(reader) => reader,
            None => {
                let _ = updates_tx.send(ScreenUpdate {
                    generation: 1,
                    display: options_error.unwrap_or_default(),
                    context: String::new(),
                    tree: None,
                    source: "system",
                    status: "unavailable",
                    frame: None,
                    manual: false,
                });
                return;
            }
        };
        // One immediate read so context exists before the first interval.
        let mut generation = 1;
        deliver_read(&mut reader, &updates_tx, false, generation);
        loop {
            match signals_rx.recv_timeout(Duration::from_secs(interval)) {
                Ok(ReaderSignal::Stop) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                    break;
                }
                Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                    deliver_read(&mut reader, &updates_tx, false, generation);
                }
                Ok(ReaderSignal::Read(epoch)) => {
                    deliver_read(&mut reader, &updates_tx, true, epoch)
                }
                Ok(ReaderSignal::Pause) => reader.pause(),
                Ok(ReaderSignal::Resume(epoch)) => {
                    generation = epoch;
                    reader.resume();
                    deliver_read(&mut reader, &updates_tx, false, generation);
                }
            }
        }
        reader.stop();
    });
    (updates_rx, signals_tx)
}

/// The latest screenshot is attached to provider requests only for
/// OpenAI-compatible endpoints; Codex CLI and the mock provider receive the
/// OCR'd screen text instead. PNG magic bytes guard against stale files.
fn vision_frame(provider: &Provider, frame: Option<&Path>) -> Option<Vec<u8>> {
    if !matches!(provider, Provider::OpenAiCompatible { .. }) {
        return None;
    }
    let bytes = std::fs::read(frame?).ok()?;
    (bytes.len() <= MAX_IMAGE_BYTES && bytes.starts_with(&[0x89, b'P', b'N', b'G']))
        .then_some(bytes)
}

pub async fn run(args: &[String], provider: Provider) -> Result<(), String> {
    // The OS pipe is our bounded output queue. Never wait for a stalled GUI:
    // Emitter returns an error on EAGAIN/EPIPE, dropping the session and killing
    // capture. Do not change a terminal's shared open-file description: stdin
    // may share it, and making it nonblocking would turn idle input into EOF.
    #[cfg(unix)]
    unsafe {
        if libc::isatty(libc::STDOUT_FILENO) == 0 {
            let flags = libc::fcntl(libc::STDOUT_FILENO, libc::F_GETFL);
            if flags == -1
                || libc::fcntl(libc::STDOUT_FILENO, libc::F_SETFL, flags | libc::O_NONBLOCK) == -1
            {
                return Err("Cannot configure nonblocking audio event delivery.".into());
            }
        }
    }
    let mut emitter = Emitter::new();
    let result = run_session(args, provider, &mut emitter).await;
    if let Err(message) = &result {
        emitter.send("error", "system", None, Some(message))?;
    }
    result
}

async fn run_session(
    args: &[String],
    provider: Provider,
    emitter: &mut Emitter,
) -> Result<(), String> {
    if !args.iter().any(|a| a == "--authorized") {
        return Err("Explicit --authorized is required for audio listening.".into());
    }
    let reference = if session_context::enabled(args, &provider)? {
        Some(session_context::read_reference_line_for_provider(
            &mut std::io::stdin().lock(),
            session_context::LIVE_PROVIDER,
        )?)
    } else {
        None
    };
    let source = option(args, "--source").unwrap_or_else(|| "microphone".into());
    if !matches!(source.as_str(), "microphone" | "system") {
        return Err("--source must be microphone or system.".into());
    }
    let device = option(args, "--device").unwrap_or_else(|| "default".into());
    let use_hex = option(args, "--stt").as_deref() == Some("hex");
    let engine = if option(args, "--stt").as_deref() == Some("embedded") {
        LocalWorker::Embedded
    } else {
        LocalWorker::Moonshine
    };
    // Explicit CLI export only: the caller owns the stdout destination. Keep
    // individual recognizer segments (including ones the turn gate suppresses).
    let archive_parent = option(args, "--session-archive");
    if has(args, "--session-archive")
        && archive_parent
            .as_deref()
            .is_none_or(|p| p.starts_with("--"))
    {
        return Err("--session-archive requires a folder.".into());
    }
    let role =
        SpeechRole::parse(&option(args, "--speaker-role").unwrap_or_else(|| "practice".into()))?;
    let mut turn_gate = TurnGate::new(role);
    if device.trim().is_empty() || device.len() > 1024 || device.contains('\0') {
        return Err("Invalid audio device.".into());
    }
    let label = if source == "system" {
        "playback"
    } else {
        "microphone"
    };
    let read_screen = has(args, "--read-screen");
    let vision_enabled = has(args, "--vision") && !has(args, "--no-vision");
    if read_screen {
        // Validate reader options up front so a bad flag fails fast instead
        // of surfacing later as an unavailable screen read.
        bounded_u64(args, "--read-interval", 5, 2, 3600)?;
        a11y_options(args)?;
    }
    let root = socket_stream_core::paths::project_root();
    let archive = archive_parent
        .as_deref()
        .map(|parent| create_archive(Path::new(parent)))
        .transpose()?;
    let archive_audio = if let Some((events, audio, folder)) = archive {
        emitter.archive_to(events);
        emitter.send(
            "session_archive",
            "system",
            None,
            Some(&folder.to_string_lossy()),
        )?;
        Some(audio)
    } else {
        None
    };
    let export_segments = has(args, "--export-transcript") || archive_audio.is_some();
    let mut control = controls();
    let (tx, mut events) = mpsc::channel(32);
    let (mut screen_updates, reader_signals) = if read_screen {
        start_screen_reader(args)
    } else {
        let (updates_tx, updates_rx) = tokio::sync::mpsc::unbounded_channel::<ScreenUpdate>();
        let (signals_tx, signals_rx) = std::sync::mpsc::channel::<ReaderSignal>();
        drop(updates_tx);
        drop(signals_rx);
        (updates_rx, signals_tx)
    };
    let mut screen_context = String::new();
    let mut screen_tree: Option<A11yTree> = None;
    let context_budget = TokenBudget::default();
    let mut model_context = LiveContext::default();
    let mut pending_context: Option<LiveTurn> = None;
    let mut screen_frame: Option<PathBuf> = None;
    let mut manual_pending: Option<String> = None;
    let mut manual_number = 0_u64;
    let mut warned_screen = false;
    let mut generation = 1;
    let mut session: Option<SpeechSession> = None;
    let mut starting = true;
    let mut paused = false;
    let mut transcript = Transcript::default();
    let mut answer_task = None;
    let (_unused, mut answer_rx) = watch::channel(AnswerView::default());
    let mut answer_id = String::new();
    let mut answer_sent = 0;
    let mut request = 0_u64;
    let mut due: Option<Instant> = None;
    let mut first_final = None;
    let mut checkpoint = false;
    let mut provisional_until: Option<Instant> = None;
    let mut screen_dedup = Deduplicator::new(64);
    let mut pending_screen_signature: Option<u64> = None;
    let mut interrupt = Box::pin(tokio::signal::ctrl_c());
    #[cfg(unix)]
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .map_err(|_| "Cannot install audio stop handler.")?;
    emitter.send("session_started", label, None, None)?;
    // Start one manual request. A typed question gets the latest screen text
    // as context; a manual capture's read IS the question, so no extra
    // context is added. Vision frames are attached when the provider can use
    // them.
    macro_rules! start_manual {
        ($text:expr, $source:expr, $with_context:expr) => {{
            manual_number += 1;
            provisional_until = None;
            answer_id = format!("manual-{manual_number}");
            emitter.send("question_detected", $source, Some(&answer_id), Some(&$text))?;
            emitter.send("answer_started", $source, Some(&answer_id), None)?;
            let question_prompt = if $with_context {
                turn_gate.manual(&$text)
            } else {
                SCREEN_QUESTION.to_owned()
            };
            // A typed question or manual capture in an audio session can refer
            // to earlier speech ("what does that mean?"), so add the ordered
            // finalized transcript as bounded, clearly labeled context.
            let question_prompt = with_spoken_context(&question_prompt, transcript.context());
            let prompt = question_prompt;
            let image = vision_enabled
                .then(|| vision_frame(&provider, screen_frame.as_deref()))
                .flatten();
            emitter.send("ai_input", $source, Some(&answer_id), Some(&prompt))?;
            let input = if !read_screen {
                ScreenInput::None
            } else if let Some(tree) = &screen_tree {
                ScreenInput::Tree(tree)
            } else if !screen_context.is_empty() {
                ScreenInput::Text(&screen_context)
            } else {
                ScreenInput::Unavailable
            };
            let turn = match model_context.prepare(&prompt, input, context_budget) {
                Ok(turn) => turn,
                Err(error) => {
                    emitter.send("error", "system", Some(&answer_id), Some(&error))?;
                    continue;
                }
            };
            let prompt = match session_context::outbound_prompt(reference.as_ref(), turn.prompt()) {
                Ok(prompt) => prompt,
                Err(error) => {
                    emitter.send("error", "system", Some(&answer_id), Some(&error))?;
                    continue;
                }
            };
            let (task, rx) = start_answer(provider.clone(), prompt, turn.history().to_vec(), image);
            pending_context = Some(turn);
            answer_task = Some(task);
            answer_rx = rx;
            answer_sent = 0;
        }};
    }
    let start_speech = |generation| {
        let tx = tx.clone();
        let (root, source, device, archive) = (&root, &source, &device, archive_audio.as_ref());
        Box::pin(async move {
            if use_hex {
                SpeechSession::start_hex(root, source, device, generation, tx, archive).await
            } else {
                SpeechSession::start(root, engine, source, device, generation, tx, archive).await
            }
        })
    };
    let mut startup = Some(start_speech(generation));
    loop {
        tokio::select! {
            biased;
            _ = &mut interrupt => break,
            _ = async {
                #[cfg(unix)] { terminate.recv().await; }
                #[cfg(not(unix))] { std::future::pending::<()>().await; }
            } => break,
            command = control.recv() => {
                match command.as_deref() {
                    Some("stop") => {
                        let _ = reader_signals.send(ReaderSignal::Stop);
                        break;
                    }
                    Some("pause") if !paused => {
                        starting = false;
                        startup = None;
                        paused = true;
                        generation += 1;
                        if let Some(mut old) = session.take() { old.stop().await; }
                        answer_task = None;
                        transcript.pending.clear();
                        manual_pending = None;
                        turn_gate.reset_pending();
                        due = None;
                        first_final = None;
                        checkpoint = false;
                        provisional_until = None;
                        screen_context.clear();
                        screen_tree = None;
                        screen_frame = None;
                        let _ = reader_signals.send(ReaderSignal::Pause);
                        // A blocking accessibility read may finish after Pause;
                        // discard already queued old-generation updates before
                        // exposing resumed-session screen state.
                        while screen_updates.try_recv().is_ok() {}
                        emitter.send("session_paused", label, None, None)?;
                    }
                    Some("resume") if paused => {
                        paused = false;
                        starting = true;
                        startup = Some(start_speech(generation));
                        transcript.last_final = None;
                        screen_dedup.rearm();
                        let _ = reader_signals.send(ReaderSignal::Resume(generation));
                        emitter.send("session_resumed", label, None, None)?;
                        if let Some(text) = manual_pending.take() {
                            start_manual!(text, "manual", true);
                        }
                    }
                    Some("next-question") if !paused => {
                        if answer_task.take().is_some() {
                            emitter.send("answer_cancelled", label, Some(&answer_id), None)?;
                        }
                        transcript.pending.clear();
                        transcript.last_final = None;
                        transcript.reset_spoken();
                        turn_gate.reset_pending();
                        due = None;
                    }
                    Some("read-screen") if !paused && read_screen => {
                        let _ = reader_signals.send(ReaderSignal::Read(generation));
                    }
                    Some(line) if line.starts_with("question ") => match control_line(line) {
                        Some(Ok(Control::Question(text))) => {
                            if text.chars().filter(|c| c.is_alphabetic()).count() < 3 {
                                emitter.send(
                                    "error", "system", None,
                                    Some("Type a longer question before sending."),
                                )?;
                            } else if answer_task.is_none() && !paused {
                                start_manual!(text, "manual", true);
                            } else {
                                manual_pending = Some(text);
                            }
                        }
                        Some(Err(message)) => {
                            emitter.send("error", "system", None, Some(&message))?;
                        }
                        _ => {}
                    },
                    Some(line) if line.starts_with("speaker ") => match control_line(line) {
                        Some(Ok(Control::Speaker(role))) => {
                            turn_gate.role = role;
                            // Pending speech belongs to the previous role; never
                            // reinterpret it as a new speaker after a switch.
                        transcript.pending.clear();
                        transcript.last_final = None;
                        transcript.reset_spoken();
                            due = None;
                            first_final = None;
                            checkpoint = false;
                            provisional_until = None;
                        }
                        Some(Err(message)) => emitter.send("error", "system", None, Some(&message))?,
                        _ => {}
                    },
                    None => break,
                    _ => {}
                }
            }
            Some(update) = screen_updates.recv(), if read_screen => {
                let ScreenUpdate { generation: update_generation, display, context, tree, source, status, frame, manual } = update;
                if update_generation != generation || paused { continue; }
                screen_tree = tree;
                if status == "ok" && !context.trim().is_empty() {
                    screen_context = context;
                    warned_screen = false;
                }
                if frame.is_some() {
                    screen_frame = frame;
                }
                if status == "ok" {
                    emitter.send_screen_read(source, "ok", &display)?;
                } else if manual || !warned_screen {
                    emitter.send_screen_read("system", "unavailable", &display)?;
                    warned_screen = true;
                    if manual {
                        emitter.send("error", "system", None, Some(&display))?;
                    }
                }
                // Automatic screen observation remains an independent source:
                // stable changed questions dispatch even when no speech turn
                // is active. Failed answers do not consume the dedup marker.
                if !manual && status == "ok" && plausible_question(&screen_context) {
                    let (signature, stable) = screen_dedup.observe_screen(&screen_context);
                    if stable && screen_dedup.is_new(signature) && answer_task.is_none() && !paused {
                        let text = screen_context.clone();
                        pending_screen_signature = Some(signature);
                        start_manual!(text, source, false);
                    }
                }
                // A manual capture becomes a question: the read itself is the
                // question text, so the model answers what is on screen.
                if manual && status == "ok" && !screen_context.trim().is_empty() {
                    if answer_task.is_none() && !paused {
                        let text = screen_context.clone();
                        start_manual!(text, source, false);
                    } else {
                        manual_pending = Some(screen_context.clone());
                    }
                }
            }
            result = async { startup.as_mut().expect("startup is present while starting").await }, if starting => {
                session = Some(result?);
                starting = false;
                startup = None;
            }
            Some((epoch, event)) = events.recv() => {
                if epoch != generation || paused { continue; }
                match event? {
                    SpeechEvent::Partial(text) => {
                        if !text.is_empty() && !checkpoint && let Some(first) = first_final {
                            due = Some(speech_due(first, Instant::now()));
                        }
                        emitter.send("transcript_updated", label, None, Some(&transcript.display(&text)))?;
                    }
                    SpeechEvent::Final(text) => {
                        if export_segments && !text.trim().is_empty() {
                            emitter.send("transcript_final", label, None, Some(&text))?;
                        }
                        if transcript.finalize(&text) {
                            let now = Instant::now();
                            let first = *first_final.get_or_insert(now);
                            if !checkpoint { due = Some(speech_due(first, now)); }
                            emitter.send("transcript_updated", label, None, Some(&transcript.display("")))?;
                        }
                    }
                    SpeechEvent::Checkpoint => {
                        if !transcript.pending.is_empty() {
                            checkpoint = true;
                            due = Some(Instant::now());
                        }
                    }
                    SpeechEvent::Ready => {}
                }
            }
            _ = tokio::time::sleep_until(due.unwrap_or_else(|| Instant::now() + Duration::from_secs(3600))),
                if due.is_some() && answer_task.is_none() && !paused => {
                // Clean the utterance too: leading fillers ("um, how do I ...")
                // would otherwise defeat question-prefix detection in the gate.
                let prompt = clean_spoken_segment_bounded(&std::mem::take(&mut transcript.pending), MAX_TEXT * 4);
                let forced = std::mem::take(&mut checkpoint)
                    || first_final.is_some_and(|first| Instant::now() >= first + SPEECH_MAX_WAIT);
                let received = first_final.take().unwrap_or_else(Instant::now);
                due = None;
                if prompt.chars().filter(|c| c.is_alphabetic()).count() < 3 { continue; }
                // Turn/gate decisions use the raw utterance only. The ordered
                // finalized transcript is attached afterwards as untrusted,
                // labeled context so follow-ups resolve across segments and
                // pause boundaries instead of being treated as isolated snippets.
                let continuation = provisional_until.take().is_some_and(|until| received <= until);
                let (permitted_prompt, refined) = if continuation {
                    if let Some(refinement) = turn_gate.continuation(&prompt) {
                        (refinement, true)
                    } else if let Some(new_task) = turn_gate.speech(&prompt) {
                        (new_task, false)
                    } else { continue; }
                } else if let Some(new_task) = turn_gate.speech(&prompt) {
                    (new_task, false)
                } else { continue; };
                if forced { provisional_until = Some(Instant::now() + Duration::from_secs(15)); }
                let permitted_prompt = if refined {
                    permitted_prompt
                } else {
                    with_spoken_context(&permitted_prompt, transcript.context())
                };
                request += 1;
                answer_id = format!("spoken-{request}");
                let display = if refined { format!("Refining with additional context: {prompt}") } else { prompt };
                emitter.send("question_detected", label, Some(&answer_id), Some(&display))?;
                emitter.send("answer_started", label, Some(&answer_id), None)?;
                let context_prompt = permitted_prompt;
                let image = vision_enabled
                    .then(|| vision_frame(&provider, screen_frame.as_deref()))
                    .flatten();
                emitter.send("ai_input", label, Some(&answer_id), Some(&display))?;
                let input = if !read_screen { ScreenInput::None } else if let Some(tree) = &screen_tree { ScreenInput::Tree(tree) } else if !screen_context.is_empty() { ScreenInput::Text(&screen_context) } else { ScreenInput::Unavailable };
                let turn = match model_context.prepare(&context_prompt, input, context_budget) {
                    Ok(turn) => turn,
                    Err(error) => {
                        emitter.send("error", "system", Some(&answer_id), Some(&error))?;
                        continue;
                    }
                };
                let context_prompt = match session_context::outbound_prompt(reference.as_ref(), turn.prompt()) {
                    Ok(prompt) => prompt,
                    Err(error) => {
                        emitter.send("error", "system", Some(&answer_id), Some(&error))?;
                        continue;
                    }
                };
                let (task, rx) = start_answer(provider.clone(), context_prompt, turn.history().to_vec(), image);
                pending_context = Some(turn);
                answer_task = Some(task);
                answer_rx = rx;
                answer_sent = 0;
            }
            changed = answer_rx.changed(), if answer_task.is_some() => {
                if changed.is_err() { return Err("Answer worker stopped unexpectedly.".into()); }
                let view = answer_rx.borrow_and_update().clone();
                if view.text.len() > answer_sent {
                    emitter.send("answer_delta", label, Some(&answer_id), Some(&view.text[answer_sent..]))?;
                    answer_sent = view.text.len();
                }
                if view.done {
                    if let Some(usage) = &view.usage {
                        emitter.send("token_usage", "provider", Some(&answer_id), Some(&usage.summary()))?;
                    }
                    if !view.failed {
                        if let Some(turn) = pending_context.take() { model_context.commit(turn, &view.text)?; }
                        turn_gate.completed(&view.text);
                        // Remember the answer only as an echo filter: a TTS or
                        // playback copy captured by a system-audio source must
                        // never be recorded as new speech or trigger a reply.
                        transcript.remember_answer(&view.text);
                        if read_screen {
                            // The latest stable screen question is acknowledged
                            // only after successful provider completion.
                            if let Some(signature) = pending_screen_signature.take() {
                                screen_dedup.remember(signature);
                            }
                        }
                    }
                    if view.failed {
                        pending_context = None;
                        turn_gate.reset_pending();
                        transcript.reset_spoken();
                        transcript.last_final = None;
                    }
                    if view.failed { emitter.send("error", "provider", Some(&answer_id), Some(view.error.as_deref().unwrap_or("AI provider failed; check endpoint, credentials and model.")))?; }
                    else { emitter.send("answer_completed", label, Some(&answer_id), None)?; }
                    answer_task = None;
                    // Start a queued manual request once the current answer
                    // completed; latest request wins.
                    if !paused
                        && let Some(text) = manual_pending.take()
                        && text.chars().filter(|c| c.is_alphabetic()).count() >= 3
                    {
                        start_manual!(text, "manual", true);
                    }
                }
            }
        }
    }
    drop(answer_task);
    if let Some(mut session) = session {
        session.stop().await;
    }
    emitter.send("session_stopped", label, None, None)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn embedded_worker_requires_its_own_model_and_receives_its_absolute_path() {
        let root = tempfile::tempdir().unwrap();
        let helpers = root.path().join("target/native-helpers");
        std::fs::create_dir_all(&helpers).unwrap();
        let worker = helpers.join("socket_stream_transcribe");
        let model = helpers.join("transcribe-model.gguf");
        assert!(
            LocalWorker::Embedded
                .command(root.path())
                .unwrap_err()
                .contains("worker is missing")
        );
        std::fs::write(&worker, b"fixture").unwrap();
        assert!(
            LocalWorker::Embedded
                .command(root.path())
                .unwrap_err()
                .contains("model is missing")
        );
        std::fs::write(&model, b"fixture").unwrap();
        let command = LocalWorker::Embedded.command(root.path()).unwrap();
        assert_eq!(command.as_std().get_program(), worker.as_os_str());
        assert_eq!(
            command.as_std().get_args().collect::<Vec<_>>(),
            [std::ffi::OsStr::new("--model"), model.as_os_str()]
        );
    }

    #[test]
    fn archive_requires_an_existing_absolute_directory() {
        let dir = tempfile::tempdir().unwrap();
        assert!(create_archive(Path::new("relative")).is_err());
        assert!(create_archive(&dir.path().join("missing")).is_err());
        assert_eq!(dir.path().read_dir().unwrap().count(), 0);
    }

    #[tokio::test]
    async fn archive_audio_at_limit_rejects_new_pcm() {
        let file = tempfile::tempfile().unwrap();
        file.set_len(MAX_ARCHIVE_AUDIO_BYTES).unwrap();
        let mut file = tokio::fs::File::from_std(file);
        let mut bytes = &b"\x01\x00"[..];
        let mut forwarded = Vec::new();
        let error = archive_audio_stream(&mut bytes, &mut forwarded, &mut file)
            .await
            .unwrap_err();
        assert!(error.contains("audio size limit"));
        assert!(forwarded.is_empty());
        assert_eq!(
            file.metadata().await.unwrap().len(),
            MAX_ARCHIVE_AUDIO_BYTES
        );
    }

    #[test]
    fn continuous_updates_cannot_extend_the_first_final_deadline() {
        let first = Instant::now();
        assert_eq!(speech_due(first, first), first + SPEECH_IDLE);
        assert_eq!(
            speech_due(first, first + Duration::from_secs(7)),
            first + Duration::from_millis(7900)
        );
        assert_eq!(
            speech_due(first, first + Duration::from_secs(20)),
            first + SPEECH_MAX_WAIT
        );
    }

    #[test]
    fn transcript_deduplicates_finals_and_bounds_history_and_pending() {
        let mut t = Transcript::default();
        assert!(t.finalize("How does binary search work?"));
        assert!(!t.finalize("How does binary search work?"));
        assert!(t.finalize("Explain its complexity."));
        assert_eq!(
            t.pending,
            "How does binary search work? Explain its complexity."
        );
        for n in 0..100 {
            t.finalize(&format!("{n} {}", "é".repeat(8000)));
        }
        assert!(t.pending.chars().count() <= MAX_TEXT);
        let stored: String = t.spoken.segments().collect();
        assert!(stored.chars().count() <= 24_000);
    }

    #[test]
    fn transcript_context_includes_setup_across_completed_turns_and_pause() {
        let mut t = Transcript::default();
        assert!(t.finalize("The input is a sorted list. Use constant extra space."));
        // Non-question setup is still available after clearing the pending turn.
        t.pending.clear();
        assert!(t.finalize("Implement binary search in Rust."));
        let context = t.context().expect("ordered transcript context");
        assert!(context.contains("1. The input is a sorted list. Use constant extra space."));
        assert!(context.contains("2. Implement binary search in Rust."));
        assert!(t.finalize("Now explain big-O."));
        let next = t.context().expect("next context");
        assert!(next.contains("constant extra space"));
        assert!(next.contains("3. Now explain big-O."));
    }

    #[test]
    fn transcript_filters_fillers_and_captured_answer_echoes() {
        let mut t = Transcript::default();
        assert!(t.finalize("um how does a hash map work uh [inaudible]"));
        let stored: Vec<&str> = t.spoken.segments().collect();
        assert_eq!(stored, ["how does a hash map work"]);
        t.remember_answer("A hash map stores key value pairs.");
        // A TTS echo of our own answer is not recorded as new speech.
        assert!(!t.finalize("A hash map stores key value pairs."));
        let stored: Vec<&str> = t.spoken.segments().collect();
        assert_eq!(stored, ["how does a hash map work"]);
    }

    #[tokio::test]
    async fn worker_protocol_rejects_truncation_oversize_and_errors() {
        assert_eq!(
            read_event(&mut &b"{\"type\":\"final\",\"text\":\"hello\"}\n"[..])
                .await
                .unwrap(),
            SpeechEvent::Final("hello".into())
        );
        assert!(read_event(&mut &b"{\"type\":\"ready\"}"[..]).await.is_err());
        assert!(
            read_event(&mut &b"{\"type\":\"error\",\"text\":\"private diagnostic\"}\n"[..])
                .await
                .unwrap_err()
                .find("private diagnostic")
                .is_none()
        );
        assert!(
            read_event(&mut vec![b'x'; MAX_EVENT as usize + 2].as_slice())
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn mock_answer_stream_completes_in_bounded_view() {
        let (_task, mut rx) = start_answer(
            Provider::Mock,
            "Explain binary search".into(),
            Vec::new(),
            None,
        );
        tokio::time::timeout(Duration::from_secs(3), async {
            loop {
                rx.changed().await.unwrap();
                let value = rx.borrow_and_update().clone();
                if value.done {
                    assert!(!value.failed);
                    assert!(!value.text.is_empty());
                    break;
                }
            }
        })
        .await
        .unwrap();
    }

    #[test]
    fn control_lines_accept_pause_resume_stop_readscreen_and_questions() {
        assert!(matches!(control_line("pause"), Some(Ok(Control::Pause))));
        assert!(matches!(
            control_line("  resume  "),
            Some(Ok(Control::Resume))
        ));
        assert!(matches!(control_line("stop\n"), Some(Ok(Control::Stop))));
        assert!(matches!(
            control_line("read-screen"),
            Some(Ok(Control::ReadScreen))
        ));
        assert!(matches!(
            control_line("question What is binary search?"),
            Some(Ok(Control::Question(text))) if text == "What is binary search?"
        ));
        assert!(control_line("").is_none());
        assert!(control_line("quit").is_none());
        assert!(
            control_line("question").is_none(),
            "bare question without payload is ignored"
        );
        assert!(
            control_line("question    ").is_none(),
            "payload trims away, leaving bare 'question'"
        );
        assert!(matches!(
            control_line(&format!("question {}", "x".repeat(MAX_MANUAL_QUESTION + 1))),
            Some(Err(message)) if message.contains("too long")
        ));
    }

    #[test]
    fn vision_frames_require_png_magic_and_openai_compatible_provider() {
        let directory = tempfile::tempdir().expect("tempdir");
        let png = directory.path().join("frame.png");
        std::fs::write(&png, [0x89_u8, b'P', b'N', b'G', 0x0D, 0x0A]).expect("write frame");
        let openai = Provider::OpenAiCompatible {
            base_url: "http://localhost:11434/v1".into(),
            model: "m".into(),
            api_key: "k".into(),
        };
        assert!(vision_frame(&openai, Some(&png)).is_some());
        // Mock and Codex providers never receive pixels.
        assert!(vision_frame(&Provider::Mock, Some(&png)).is_none());
        let text_file = directory.path().join("note.txt");
        std::fs::write(&text_file, b"not an image").expect("write note");
        assert!(vision_frame(&openai, Some(&text_file)).is_none());
        assert!(vision_frame(&openai, None).is_none());
        let big_path = directory.path().join("big.png");
        let mut big = vec![0_u8; MAX_IMAGE_BYTES + 1];
        big[..4].copy_from_slice(&[0x89, b'P', b'N', b'G']);
        std::fs::write(&big_path, big).expect("write big");
        assert!(vision_frame(&openai, Some(&big_path)).is_none());
    }
}
