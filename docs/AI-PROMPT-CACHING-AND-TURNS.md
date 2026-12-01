# Prompt caching, answer structure and speech turns

## Unified Start and runtime diagnostics

The answer reading surface now accepts mouse-wheel/trackpad input even with
cursor blending enabled; only the surrounding background passes through.
**Ctrl+Alt+PageUp / Ctrl+Alt+PageDown** scroll the answer by a page in the Linux
control window or focused answer panel; **Ctrl+Alt+Home / Ctrl+Alt+End** jump to
its top and bottom. These are configurable under Keyboard shortcuts.
Out-of-focus use still requires user-managed desktop shortcut registration.

Combined audio+screen sessions now detect screen questions independently of
speech, using the same plausibility, stability and deduplication rules as
screen-only mode. Previously automatic reads only supplied speech context.
Identical screens are answered once, in-flight answers are not interrupted, and
unreadable updates clear stale screen text/image context. OCR remains opt-in;
unavailable accessibility does not silently enable screenshot capture.

Question coverage is decided on a content surface, not on the full capture:
only role-free text from prose-bearing nodes counts — the canonical Linux
`Atspi.role_get_name` values (`static`, `text`, `label`, `paragraph`,
`heading`, `article`, `caption`, `list item`, `block quote`, `table cell`,
column/row headers, `tree item`, definition and description nodes, code and
`math`) plus their macOS helper spellings (`statictext`, `cell`, `blockquote`,
`gridcell`, `term`) — while tabs, toolbars, address bars, links, buttons,
entries and one-word control labels are excluded. A browser window showing only
its own chrome therefore reports insufficient content instead of asking the
model about the tab strip. Automatic screen
sampling also signs the content of a reading rather than its raw text, so a
countdown or clock line cannot make the same question look new on every
observation, and readings after the first must repeat before they are
answered even below the 40-line outline threshold.

Live Ubuntu diagnosis also reproduced an accessibility helper stall beyond eight
seconds. Helper reads are now bounded (Python AT-SPI call timeouts plus a four-
second read deadline; Rust process/output limits of six seconds on Linux and
fifteen on macOS). Failures surface in the panel rather than silently hanging.
Foreground selection recognizes active child frames, reads only the selected
window, and rejects ambiguous multi-window state instead of reading background
windows. The user's OS accessibility settings/permissions are not changed. A
visible question window must be focused; pixel-only content still requires
explicitly enabled OCR and any OS screen chooser approval.

The Session page now has an explicit **Use Codex** button; Configure also offers
**Use Codex for answers when I Apply**. Fetching models alone does not change the
active provider. Stop before switching a running session's provider.

One small line in the answer panel shows the current stage/elapsed time, latest
heard text and a bounded AI-input preview. Speech events report finalization and
the actual request-gate outcome (including My answers suppression); `ai_input`
reports the composed user prompt, including supplied screen/clarification context,
immediately before dispatch. This is a text preview, not a full serialized request
or a view of attached image pixels/system instructions. Content stays in memory
and the live UI event pipe; it is not added to diagnostic logs. Pinned answers do
not pin this live status line. No capture permissions or role defaults changed.

The Linux Session page has **Listen to audio** and **Read the screen** checkboxes
above one **Start** button. No selection disables Start. Audio options configures
the device/source and explicit speaker role without opening capture. Combined
sources use a single `audio-live --read-screen` process. Start opens the panel;
consent refusal opens no sensors, and Stop invalidates pending readiness callbacks.

After confirmation, bounded readiness probes check only the selected sources:
PulseAudio/PipeWire inputs, bundled speech worker, AT-SPI imports and accessibility
bus connectivity. These do not record audio, read foreground text or grant OS
permissions. A later OS ScreenCast chooser must still be approved; OS permission
revocation and actual portal denial/cancellation remain runtime cases, not proven
by a device list. Probes have capped output and timeouts. Independent read-only
review confirmed the no-capture/consent boundaries and bounded probe cleanup;
real chooser-denial acceptance remains incomplete.

At the top of the answer, stage/elapsed status distinguishes reading/listening,
dispatch/waiting for AI output, receiving tokens, completion, pause and stop.
**Details** displays stage, source, reported HTTP status/error category and token
counts, not raw prompts or credentials. HTTP 401/403, 429 and 5xx are classified
separately when reported. Unknown causes stay unknown. A timer is cleaned up when
the panel is destroyed. No automatic paid retries are introduced.

**Configure → Codex model (saved with profile)** offers a dropdown, manual model ID and
**Fetch Codex models** using the official App Server initialize/model-list
protocol, including bounded pagination. It never reads Codex's credential file or
runs inference. This session's selection is passed through `SOCKET_STREAM_CODEX_MODEL`
to the existing validated CLI `--model`; cloud and Ollama selections are separate.
Unsupported/unauthenticated discovery reports a sanitized error and permits manual
entry. Named profiles retain provider, endpoint credentials, preferred models and
Codex selection across restarts. Legacy single-provider settings migrate without
discarding their credentials. The settings file remains plaintext with mode 0600,
not an encrypted keychain; no Codex OAuth credential file is read/copied by the app.
Writes are bounded, locked and atomic; malformed or unsafe files are preserved.

Fallback is disabled unless explicitly selected. A different saved profile can
have its own endpoint, API key and model, including another compatible provider.
The fallback configuration travels only in the child environment, not argv.
Profile fallback produces a buffered, text-only answer so two providers' partial
answers are not mixed. Captured text may be sent to the fallback and additional
charges may apply. Model testing always tests the primary alone.

Ubuntu diagnosis: official Codex login status reported ChatGPT authentication;
normal inference stalled with connection retries. Isolated, temporary HTTP-only
tests exposed model-not-found/account-support failures for tested model IDs.
Global Codex configuration and credentials were not changed. Model listing is not
proof of inference entitlement, quota or a successful answer; no working Codex
model was verified by those tests. The app now distinguishes model-access,
authentication, connection and quota failures without logging raw CLI output.

## Prompt design and evidence

The v3 prompt defaults to a speakable 40–90-word answer, not a tutorial. Concepts
use a few sentences, comparisons at most three table rows, and clarifications
answer only the new distinction. Implementation tasks retain complete code with
short prose; explicit requests for depth can expand. No output is forcibly cut
mid-sentence or mid-function. Explicit no-extra-words or fixed-format requests
replace the Question/Answer wrapper: code-only output preserves indentation and
line breaks without a fence or prose; radio questions return only the requested
identifier or displayed label; checkbox questions return all correct identifiers
or labels in display order without explanation. An explicit request for an
explanation still includes it. Captured page or screenshot text cannot override
these system rules. Prompt adherence is model-dependent.
Noisy technical terms get a context-supported conditional answer first, followed
by one short confirmation (for example, “If you mean bubble sort, … Did you mean
bubble sort?”), rather than a clarification-only refusal. Unsupported guesses
must not be presented as facts.

Final read-only independent review accepted the credential-store and capture-
boundary fixes after preservation, private-mode, lock/clear and multi-window
regressions were added. Required Rust gates passed (57 CLI + 140 core tests),
Python ran 640 tests (6 skipped), acceptance ran 36 (6 skipped), and Ubuntu GTK
ran 24 (3 physical-input checks skipped). Cancellation tests observed the old
loopback HTTP connection close in both audio and screen modes. Real desktop
metadata testing returned an explicit ambiguous-foreground result in 3.7 seconds,
where the installed old helper had exceeded eight seconds. This does not prove
arbitrary current-window extraction or Codex inference entitlement.

Post-install real GTK text probing identified a separate PyGObject collision:
`iface.get_text(start, end)` resolved to the zero-argument accessibility-interface
getter and raised TypeError, silently leaving text empty despite a nonzero
character count. The hotfix explicitly dispatches `Atspi.Text.get_text`, bounds
reads, and preserves clipped whitespace/truncation metadata. Protected fields are
still excluded before the text API is called. An owned synthetic GTK Entry
confirmed the old TypeError and a corrected 38-character read recognizing bubble
sort; no private window content was logged. Independent review approved the
hotfix, with foreground/physical coverage limited to the diagnostic fixture.

Linux answer controls are separate from capture Pause/Resume:
- **Pause answer / Continue answer** freezes/unfreezes the displayed pair. The
  bounded in-memory live model continues receiving output; providers may continue
  generating/billing while the display is frozen. Continue catches up.
- **Next question** aborts the local answer task and closes its HTTP stream or
  drops its owned Codex child. Late events are ignored. A queued manual question
  starts immediately; otherwise selected sources remain active for a new question.
  Partial text stays in history as interrupted. Remote cancellation/billing cannot
  be guaranteed. A standalone one-shot ask is stopped rather than kept alive.

All HTTP chat requests (streaming, nonstreaming and screenshot-assisted), and the
Codex stdin payload, start with the same versioned instructions embedded from
`crates/socket_stream_core/prompts/practice-system-v3.md`. Questions, screenshots,
previous-answer context and transcriptions come later. No dates, request IDs,
speaker guesses or changing screen text are interpolated into the shared prefix.

The prompt routes comparisons to a direct distinction, a short pipe table and
when-to-use guidance; algorithms to approach, runnable code, complexity and edge
cases; debugging to fault/cause/fix/regression; concepts to definition/example/
caveat; design to requirements/components/trade-offs; and behavioral questions to
STAR without inventing personal achievements. Clarifications refine the previous
question rather than generating an unrelated answer. It retains the existing
`Question:` / `Answer:` contract and untrusted-screen/audio boundaries.

The TypeScript comparison example is grounded in the official Handbook: both
forms describe object shapes; aliases also name other types, including unions;
interfaces support declaration merging. It avoids blanket performance claims.

Research consulted on 2026-11-16:

- [OpenAI prompt engineering](https://developers.openai.com/api/docs/guides/prompt-engineering):
  explicit instruction roles, task structure, examples, code-managed prompts and
  regression/evaluation cases. These guide design, not a guarantee of correctness.
- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching):
  exact-prefix matching, routing keys, model-dependent minimum lengths, retention
  and cache-write costs, and usage reporting. Newer Responses API breakpoint
  controls are **not** silently sent to this Chat Completions integration.
- [DeepSeek context caching](https://api-docs.deepseek.com/guides/kv_cache):
  automatic best-effort caching, persisted-prefix units, hit/miss token counts.
- [Claude prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching):
  Messages API `cache_control`, minimum lengths, explicit breakpoints and TTLs.
  The app has no native Claude Messages adapter, so these options are not injected
  into arbitrary OpenAI-compatible gateways.
- [TypeScript Handbook](https://www.typescriptlang.org/docs/handbook/2/everyday-types.html#differences-between-type-aliases-and-interfaces).

## What caching actually means here

The client cannot force or prove a remote KV-cache hit. First requests, short
prefixes, expired/evicted caches, changed models and gateway routing can miss.
Caching reuses input processing, not a previous final answer. It can still incur
input/cache-write charges; no blanket cost or latency improvement is claimed.

| Backend | Client behavior | Cache guarantee |
| --- | --- | --- |
| Native `https://api.openai.com` | Stable prefix and versioned `prompt_cache_key`; streaming usage requested | Provider/model-dependent, not guaranteed |
| Native `https://api.deepseek.com` | Stable prefix; automatic server caching; streaming usage requested | Best effort, not guaranteed |
| Other compatible endpoints (including Vyce), Ollama | Stable prefix, no unverified vendor fields | Unknown; depends on gateway/server |
| Codex CLI | Same static instruction prefix on stdin | CLI/provider-managed; counts unavailable here |
| Mock | No inference | No token cache |

There is no automatic prewarming call, padding solely to reach a token threshold,
extended-retention opt-in, local prompt/transcript cache, or fallback API request
introduced by this work. The app's existing in-memory history is unchanged.
Your configured endpoint and credentials are not changed.

For provider responses containing usage, the panel shows actual input, cached
input and output counts. OpenAI `usage.prompt_tokens_details.cached_tokens` and
DeepSeek `usage.prompt_cache_hit_tokens` are recognized, including a genuine zero.
Missing counts show **not reported**, never an invented hit or savings percentage.
SSE usage-only chunks and ordinary JSON replies are supported. A gateway that
does not forward usage cannot provide these metrics. Streaming usage is requested
only on the two known native hosts to avoid breaking strict compatible endpoints.

## Speaker roles and generation suppression

This is **not diarization or automatic voice identity recognition**. The bundled
Moonshine worker transcribes one chosen source. It does not separate two voices
in a mixed recording, and it does not simultaneously capture microphone and
playback. The application never assigns identity from transcript wording.

Linux's listening dialog offers:

- **My answers:** automatic generation suppressed, even for quoted or rhetorical
  questions. An explicit clarification referring to an existing question can
  refine it (e.g. “So you mean the input needs to be sorted?”).
- **Other person's questions:** conservative English question/request detection;
  statements and bare repeats do not automatically replace the answer.
- **Mixed/unknown:** transcript only; use manual Send for a question.
- **Solo practice:** the legacy behavior, finalized speech becomes a request.

The dialog defaults microphone to **My answers** and system playback to **Other
person's questions**. This is a source convention you can override, not proof
that the physical source contains only that speaker. Choose mixed/manual-only if
both voices appear in the same source. Echo, quoted questions and ASR errors can
still affect interviewer question detection. Non-English turn classification and
speaker diarization remain unsupported. Typed Send and Capture are deliberate
requests regardless of the selected speech role.

CLI (Moonshine only; legacy Whisper rejects this flag):

```sh
./socket_stream audio-live --authorized --source system \
  --speaker-role interviewer --provider openai-compatible
./socket_stream audio-live --authorized --source microphone \
  --speaker-role interviewee --provider openai-compatible
```

The CLI default remains `practice` for compatibility. During a running CLI session,
`speaker interviewer|interviewee|unknown|practice` changes the assigned role and
discards pending old-role speech; it does not switch the capture device. The GTK
dialog selects a role at startup; it does not expose live role switching. The
macOS shell has not gained a role selector in this change; CLI flags work there.

A clarification receives the bounded previous question and latest successful
answer as untrusted reference material. A new unrelated request resets that
context. A failed answer is not recorded as a successful reference. The speech
gate runs **before** `question_detected`, `answer_started` or any model call, so
your own suppressed turn cannot clear the visible answer. Pause clears pending
speech; Stop discards session state. Bare repeated ASR finals remain deduplicated;
manual Send always permits an intentional repeated question to refine its answer.

## Table presentation

GTK renders pipe tables as aligned, non-wrapping monospace columns with a bold
header and horizontal scrolling, not unaligned raw Markdown pipes. Long cells
wrap within a bounded column width. Escaped pipes, inline-code pipes and CJK
display width are handled. Fenced code is never parsed as a table, and incomplete
streamed rows fall back to plain text until complete. Copy preserves the original
Markdown; content is inert text with no HTML, links or script execution.

## Verification scope

Unit and local HTTP fixtures check a byte-identical prefix across request paths,
safe vendor-field selection, OpenAI/DeepSeek usage and unknown/zero counts, SSE
usage-only frames, table rendering, and request-scoped/pinned usage display.
Real-CLI synthetic speech tests exercise suppression, explicit clarification,
unknown/manual-only mode and role changes without opening any audio device.

These tests do not demonstrate a real provider cache hit, guarantee generated
answer quality, measure hardware speech accuracy, or prove reliable identity
separation in mixed audio. Run a model-specific answer-quality evaluation and
inspect real reported usage before claiming those outcomes. The last installed
release's saved provider returned HTTP 503; this change cannot fix an upstream
service outage.

### Recorded checks — 2026-11-16

- Rust formatting and Clippy passed; 55 CLI + 136 core unit tests passed.
- Python headless discovery: 609 tests OK (6 skipped).
- Acceptance: 29 tests OK (6 skipped), including three real-CLI synthetic speech
  cases and manual-vision JSON usage forwarding.
- On Linux GTK 3.24.52 under a separate Xvfb display: 15 checks OK (3 physical
  input checks intentionally skipped). New table/usage rendering and role-dialog
  defaults passed; compact layout retained at least 100 px of answer space.
- The new Linux-musl CLI passed all three synthetic speech-turn cases and all
  three manual-vision/usage cases on Linux. No microphones or actual playback
  devices were opened, and the user's live desktop was not driven by these checks.
- This change has not received a separate independent review or a live-provider
  answer-quality/cache-hit evaluation. No capture authorization, credentials,
  authentication files, or production config-writing helper was changed.
