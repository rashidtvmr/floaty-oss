# Acceptance gates

Before marking any task done:

1. All code paths reachable by users must compile on their intended platform.
2. cargo fmt --all -- --check
3. cargo clippy --workspace --all-targets -- -D warnings
4. cargo test --workspace
5. Regression test exercises modified code, not old/stale code.
6. No nonconsensual monitoring, system-process masquerading or security bypass.
7. No secrets or unredacted screen/audio data written to logs.
8. Platform-specific functionality must be tested on a real device with permissions.
9. Performance and OCR accuracy require measured baselines, not assumptions.
10. Independent review must record any incompleteness explicitly.

Verified: Rust core and CLI compile, Mac native helpers build, synthetic Vision OCR, local Ollama answer and synthetic Whisper transcription pass, Rust and Python tests/format/Clippy pass. Outstanding: Linux GTK/AT-SPI/Wayland portal runtime, Mac screen/audio permission test, interactive GUI QA, multi-hour soak, real-time STT/VAD/diarization, signed installers, accessibility-tree rendering and region OCR on a real Linux and macOS desktop, in-app and out-of-focus global shortcuts on X11/Wayland/macOS, and native Codex device sign-in with a real account plus independent security review.

Linux packaging update (2026-11-03): the x86_64 Linux-musl CLI archive was cross-built on macOS and its SHA-256 verified. The packaged ELF cannot be executed on this macOS host; packaged provider E2E and desktop runtime checks remain pending on Linux. The source-tree Python acceptance suite passes locally.

Streaming/compositor update (2026-11-15): built-in Moonshine English streaming
speech passes synthetic PCM-to-answer tests, including Pause/Resume, Stop during
initialization, authorization rejection, GUI control EOF, and full-output-pipe
shutdown, plus shared-terminal input semantics. GTK and Swift reader-to-main-loop
handoffs are bounded to 32 pending callbacks and Swift uses a readiness read so
short events are not delayed. Both UI state machines cover repeated requests after Resume and bounded
transcript updates. The runtime builds/initializes on macOS arm64 and Ubuntu
26.04.1 x86_64; real audio-device permission/latency tests remain pending. See
`MOONSHINE.md`. Custom Mutter passes headless native/static/animated capture
tests; KDE configuration tests pass. The installed GTK app subsequently configured
the private GNOME runtime, and a normal logout/sign-in activated it with all four
matching mappings, opt-in and a ready guard. The user confirmed the live sharing
result works. Automated live received-frame verification, custom-desktop normal
logout/rearm and KDE sharing remain incomplete. See
`GNOME-CAPTURE-EXCLUSION.md` and `../native/mutter-capture-filter/VERIFICATION.md`.

Workspace/input update (2026-11-16): Rust formatting/Clippy, 50 CLI and 134 core
tests passed. The macOS Python suite passed 604 tests (6 skipped), and acceptance
passed 26 (6 skipped). On Ubuntu GNOME/XWayland, all 13 real GTK checks passed,
including physical prompt typing/Enter, drag/resize, shortcuts and production-path
XShape readback (7 regions ON, 1 OFF). Six embedded extraction fixtures passed
fidelity checks; measured OCR scope is in `EXTRACTION-BENCHMARK.md`. The manual
vision regression proves PNG attachment with synthetic capture and a local HTTP
provider. These results do not establish hardware-audio latency, real Linux
portal-to-model capture, native Wayland input shaping or long-session reliability.

Fixed-window/playback update (2026-11-16): explicit AT-SPI unique-bus/object-path
selection reads only a user-selected window, never silently retargets after close,
and disables all pixel/region-OCR/portal/vision fallback. Existing stale-background
focus protection is retained. Independent review approved the capture boundary.
Ubuntu real-desktop GTK fixture -> AT-SPI question -> completed mock answer and
closed-target refusal passed, including forced OCR/portal options. Ubuntu passed
8 synthetic speech/screen acceptance checks and 25 GTK checks (3 physical-input
checks skipped). Rust fmt/Clippy and 197 tests passed; Python passed 646 tests
(6 skipped); macOS acceptance passed 37 (7 skipped). A private Pulse null-sink
test with real FFmpeg/Moonshine produced 5 transcript updates, a playback-source
binary-search question and a completed mock answer without microphone/physical
speakers/remote AI; default output was unchanged and fixtures removed. Hardware
headphone/Bluetooth switching, arbitrary app routing, inaccessible application
trees and native Wayland-only application behavior remain unverified.

Panel-session/profile UX update (2026-11-16): Rust fmt/Clippy and 197 tests pass;
Python passes 655 tests (6 skipped), and source acceptance passes 37 (7 skipped).
Ubuntu GTK passes 35 checks (3 physical-input checks skipped), including restart
from the answer panel after Stop, declined consent retaining history, per-profile
model persistence, multiple saves without closing the manager, New clearing draft
keys, rename retaining unsaved edits, validation failures preserving runtime/disk,
late catalog rejection, both themes and compact answer reading space.
An independent UI/capture review approved the explicit Use model gate: Start with
an unapplied model neither saves settings nor reaches consent/preflight/capture.
Independent storage/catalog review approved the credential-preserving mutations,
empty-book handling, bounded model discovery and inventory-only audio listing;
27 scoped synthetic tests passed without using user credentials or services.
Actual saved compatible-provider discovery returned 69 model IDs without inference.
The same saved compatible profile passed a fixed-prompt inference test in 3.9s,
without fallback or screen/audio content. Real audio
inventory exposed 5 playback monitors and 3 microphone inputs without recording.
The official Codex default-model CLI independently retried transport and timed out;
login/catalog success remains explicitly insufficient proof of inference access.
See `PANEL-SESSION-PROFILES.md` for workflow and remaining hardware/platform limits.

Urgent answer compatibility/manual-send update (2026-11-16): the observed live
failure was `empty response stream`; native fixed-prompt streaming and buffered
tests both subsequently succeeded, so a permanent stream-format failure was not
established. An explicit per-profile buffered option now sends one non-streaming
request up front, with no automatic replay. The native buffered answer path passed
against the saved provider using a synthetic prompt only. Send recognized uses the
existing active live control channel, and completed-turn context is memory-only,
bounded to three turns and the 64KB provider prompt budget. Failed/cancelled turns
are excluded and a fresh session starts empty. Rust fmt/Clippy and 200 tests pass;
Python passes 657 tests (6 skipped); source acceptance passes 39 (7 skipped).
Ubuntu GTK passes 37 checks (3 skipped). Thirteen Ubuntu loopback speech/profile
acceptance checks pass, including recognized manual send with earlier completed
turns and a single buffered request with `stream:false`.
Independent review approved the scoped changes. The noted shell-environment/UI
default mismatch was corrected by initializing the buffered preference alongside
the other provider defaults.

Resumed E2E hardening (2026-11-16): staged Ubuntu GTK checks now include a continuous
real-CLI pipeline from synthetic finalized speech through the actual Send
recognized button, one buffered loopback request, contextual follow-up, Stop,
fresh-session restart and proof that old context is absent. Failed-stream and
cancellation tests cover both screen and audio paths; screen aborts now discard
pending context immediately. The real FFmpeg/Moonshine private-monitor test
produced 5 transcript updates, a manual answer and a context-bearing follow-up,
without microphone, physical speakers or remote AI; default output was unchanged.
Forty Ubuntu GTK checks pass with only 3 physical-input checks skipped. The new
single-instance launcher also passes a real isolated duplicate-process test;
production instances were subsequently stopped with explicit user authorization
before reinstalling. Final Python suite passes 661 tests (6 skipped), Rust passes
200 tests plus fmt/Clippy, and source acceptance passes 41 checks (7 skipped).
Independent review approved the cancellation and private-instance-lock changes.
This evidence does not guarantee third-party model
availability or physical headphone/Bluetooth switching behavior.

Live Chrome extraction correction (2026-11-16): real GI accessibility wrappers
can be released between siblings and their Python object IDs reused. Keeping
only those IDs in the traversal's visited set incorrectly skipped unrelated
page nodes. Tree, legacy text and focus walks now retain bounded wrapper
references for the duration of each read. Three ephemeral-wrapper regressions
cover all walks and release after completion. On a real isolated Chrome HTML
fixture, the old helper returned 7 nodes without the question; the corrected
helper returned 184 nodes including the synthetic question. The explicitly
authorized FrontendX window returned 796 nodes and 16,078 text characters with
the corrected helper, without screenshots, speech feedback or remote AI. That
page hit the configured traversal bounds, so this is not proof of full-page
coverage or current-question extraction. Foreground ambiguity still fails closed;
explicit window selection remains required when desktop focus reports conflict.
The corrected helper also passed real Chrome fixture -> native Rust CLI -> mock
answer completion on Ubuntu. Final gates: 664 Python tests (6 skipped), 41 source
acceptance tests (7 skipped), 200 Rust tests, fmt and Clippy. These are local
extraction/mock-provider results, not proof of remote-provider availability.

Conversation timeline update (2026-11-17): the floating panel now renders every
retained question/answer pair in one scrollable feed (answers left, questions
right) with native Markdown, a compact pinned header that jumps to its answer,
freeze/Continue, and answers retained during processing/empty/failed batches.
Counts are labeled by platform and snapshot because other agents add tests
concurrently. Ubuntu 26.04.1 x86_64 / GTK 3.24.52 under Xvfb:
`tests/gtk_workspace_checks.py` **49 tests OK (3 skipped)** — the 3 skips are
physical pointer/key checks that need a real desktop session. Ubuntu acceptance:
`tests/acceptance/test_conversation_e2e.py` **13 tests OK** against the real Rust
CLI; the full source acceptance suite **54 tests OK (6 skipped)** against a
freshly built debug CLI. macOS (at that time): Python unit suite **819 tests OK
(6 skipped)**. Rust `fmt` and `clippy --workspace --all-targets -- -D warnings`
are clean; `cargo test --workspace` passed **70 CLI + 141 core** on the Linux
runner while the macOS snapshot reports **70 + 142** — the one-test core
difference is configuration-specific and was independently verified by the parent,
not attributed to a specific commit. `git diff --check` is clean.
`tests/gtk_global_shortcut_checks.py` is **not passing**: 13 tests, 2 failed, 1
skipped, now assigned to the shortcut owner. The two failures are a peer-owned
status-text mismatch — an injected backend reports registrations as
`ok=True, reason="registered"`, but `global_shortcuts.py::_compose_status()` only
special-cases `x11-grab`/`wayland-portal` and otherwise returns
`"Global shortcuts unavailable: this session type is not supported. …"`. The skip
needs a real window manager (`_NET_ACTIVE_WINDOW`), which Xvfb lacks. Retention is
bounded at **96 grouped conversation pairs / 24 legacy**, with a bounded summary
rather than unlimited history; **Solo / Interviewer** pairs group on a 2-second
window and **Unknown / Interviewee** turns are auto-suppressed. The legacy path is
screen-only and the macOS SwiftUI surface is unchanged. Native Wayland,
out-of-focus global shortcuts and long-session reliability remain unverified. No
synthetic UI artifacts were retained (`SOCKET_STREAM_GTK_ARTIFACT_DIR` unset); the
checks draw only synthetic test windows and never capture the real desktop.

Independent UI review fix pass (2026-11-17): `set_answer(raw)` now renders a
bounded local preview card when no pair is retained (set_question/answer_parts
only, no engine/context/network/capture mutation; append grows it, empty clears
it, new session resets it, Copy returns the raw answer). Empty Markdown table
header cells use a native bold tag rather than `**`, so they no longer render as a
literal `****`. Streaming grows only the final prose/code block in place, so
selection and code horizontal scroll survive each 80 ms flush; unchanged complete
blocks keep widget identity and a bounded `RICH_WIDGET_BUDGET` falls back to an
inert, selectable plain view that preserves every character. Freeze/Continue now
freezes the timeline, history list and "Questions N" count while status stays
live; table cells carry positional accessible names and the question label falls
back to the raw question. Seven new headless GTK regressions cover these fixes.
macOS pure suites pass: `tests/test_answer_format.py` 15 tests OK,
`tests/test_panel_prompt_focus.py` 38 tests OK. The post-fix GTK suite is **not
yet confirmed**: the Linux GTK runner (Nomad job
`socket_stream_linux-test-runner`, allocation `3f65f4ce…`) was found
`dead`/`complete`, so the 49 OK (3 skipped) figure above is the last recorded
pre-fix baseline; `tests/gtk_workspace_checks.py` now has 56 test methods and must
be re-run on a live runner before sign-off. `git diff --check` is clean.
