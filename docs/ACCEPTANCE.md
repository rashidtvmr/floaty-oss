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

macOS distribution: packaging checks the arm64 deployment target of every
Mach-O in the app, including Python/Moonshine and all native helpers, against
the declared minimum OS. Build with a Python distribution compatible with
that minimum (`SOCKET_STREAM_BUILD_PYTHON`); Python installed on a newer OS can
carry a newer minimum even if the Swift helpers target macOS 15. This gate
does not replace launching on the minimum OS or testing real permission grants.

Session archive review: the macOS opt-in now uses a dedicated, unchecked
control, and Whisper rejects unsupported archive flags. Tests cover the audio
and text limits, invalid destination folders, and opt-in/pause behavior. Hitting
a limit stops the session rather than leaving it running without an archive.
An attempted start can leave an empty archive if audio startup fails; removable
or network storage can stall writes. Use a private local folder. Hardware
recording and native Linux desktop verification remain outstanding.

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


Ubuntu accessibility/session update (2026-11-27): foreground selection now
excludes GNOME/Mutter mirrors consistently, native AT-SPI identities survive
reads, explicit GI calls and bounded deadlines handle backend failures, and
launcher/preflight use distro Python. Keyed snapshot/patch context is connected
to observe-live and screen-assisted Moonshine, with successful-only commits,
bounded dialogue checkpoints, focused-scope preservation and generation-tagged
pause/resume reads. Rust fmt/Clippy and 259 Rust tests pass. Python unit tests
ran 697 cases (691 passed, 6 skipped), and acceptance ran 45 (38 passed, 7
skipped). Changed production runtime line coverage is 95.67%; the five feature
modules each exceed 98%. Coverage excludes inline Rust test bodies and reports
whole-workspace figures separately. See INCREMENTAL-SCREEN-CONTEXT.md and
SCREEN-READING-COVERAGE.json for exact scope and denominators.

A private native Weston/AT-SPI fixture was added but explicitly skipped here:
the executor rejects AF_UNIX sockets with EPERM, so D-Bus and Wayland cannot
start. Actual Ubuntu 26/GNOME/browser behavior, graphical portal prompts and
hardware remain unverified in this change. Native GI identity/interface
declarations were checked without reading a desktop. Independent reviews
approved the capture boundaries, generation fence, transactional context and
the explicit settings-depth preservation fix.

Adversarial screen/session hardening (2026-11-28): separate Linux capture,
tree-reconciliation and provider/session reviewers reproduced counterexamples,
then cross-reviewed corrections. Empty layout branches can no longer exhaust
the model's node budget before a readable question. Active compositor and
own-window evidence prevents stale background focus from being captured;
unavailable native role/name metadata remains partial and protected. Malformed
or incomplete provider responses do not acknowledge screen or dialogue state.
Speech detection now commits with successful context, preserving retries after
failure/cancellation, current speaker choices, queued questions after Resume,
and long Unicode clarification sessions. Serialized replay budgets and divergent
cloned baselines have explicit regressions.

The final isolated instrumentation gate passed Rust formatting, Clippy and 281
Rust tests. Python unit tests ran 716 cases (710 passed, 6 skipped); acceptance
ran 56 (49 passed, 7 skipped), including 11 new CLI/HTTP integration regressions.
Changed production line coverage against main is 96.00% (1,008 / 1,050); this
hardening pass alone is 97.01% (162 / 167). Each of the five feature-module gates
exceeds 98%. Coverage builds are isolated from ordinary development artifacts;
the environment is established before cleaning, and all acceptance fixtures use
the instrumented CLI. See ADVERSARIAL-SCREEN-REVIEW.md and the latest
SCREEN-READING-COVERAGE.json for exact scope, reproduced failures and evidence.

The private Wayland fixture was attempted again and still skipped because this
executor rejects AF_UNIX sockets. Actual Ubuntu 26/GNOME/browser behavior,
graphical portal permissions and hardware remain unverified by this hardening
pass. Test coverage does not establish a 100% reliability guarantee.

GTK responsiveness and HP verification (2026-11-28): compositor backend
construction, status queries and share-state probes now run outside the GTK
main loop, with coalesced reads and generation checks. Explicit setup/remove
operations are serialized with reads; shutdown rejects late results. Explicit
Show requests restore a previously mapped panel without requesting keyboard
focus. The Debian installer and dependency checker now require the separate
GI-Cairo bridge as well as Pycairo.

On Ubuntu 26.04/GNOME with Wayland, the actual GTK controller and answer panel
were tested on the existing display using generated events and isolated
preferences. With system Pycairo but no GI-Cairo bridge, the window mapped and
rendered its generated answer but recorded 14 callback TypeErrors. An unchanged
rerun using a private, version-matched GI-Cairo package in a user-owned virtual
environment passed with zero callback errors, 155.5 ms construction, 118
heartbeat ticks, a 52.7 ms maximum gap on a 50 ms timer, and 15 heartbeats during
a controlled 750 ms status delay. Real read-only status/share probes completed
on workers, the rendered answer buffer matched, and owned GTK cleanup passed.
The compositor ignored dock iconification, so native restoration from minimized
state remains unsupported by that run; the source regression is covered by
unit tests. The harness starts no capture or model request and takes no image.

The UI changes passed independent review and 20 focused worker/controller
regressions, five panel restoration regressions, and six actual-script dependency
checks. Fresh Python instrumentation plus the unchanged Rust coverage record
measures 96.09% changed production lines (1,156/1,203) against the main baseline;
the UI delta alone is 96.73% (148/153), and the new background helper has 100%
statement and branch coverage. System installation still requires administrator
authentication on the HP host; the passing runtime is explicitly user-owned.
This finite generated-data test does not establish portal permissions, real
screen-share exclusion, hardware audio, or unlimited-session reliability.

Session-lifecycle audit (2026-12-01): an automatic `observe-live` session that
was paused and resumed offered an unchanged, already-acknowledged screen to the
model again (duplicate answer and extra provider call); Pause now re-arms
observation stability without forgetting acknowledged questions. Stop remains an
intentional discard, not a flush: the in-flight request and any queued question
are dropped and nothing is published after `session_stopped`; a restart builds a
fresh snapshot with no inherited history. Rust formatting, Clippy and 315 tests
pass; `test_session_lifecycle_e2e` passes 8/8 (four new cases), the combined
screen/speech acceptance set passes 25/25, and `tests/test_live_state.py` passes
21/21, all with synthetic accessibility/speech helpers and a loopback provider.
See [INCREMENTAL-SCREEN-CONTEXT.md](INCREMENTAL-SCREEN-CONTEXT.md).

Simultaneous audio/screen verification (2026-12-02): the new opt-in
`tests/acceptance/native_combined_audio_screen.py` runs one real
`audio-live --read-screen` session that simultaneously reads a real Chrome
fixture window on a private AT-SPI bus (pinned unique window identity, text
tree only) and captures generated spoken questions from an owned PipeWire
null-sink monitor through real Moonshine transcription, answered by a local
loopback provider. Two consecutive runs passed: the private bus exposed only
the owned browser window, both fixture markers were read over AT-SPI, the
automatic screen question completed in 2.7s, the generated "binary search"
prompt transcribed and answered while the screen session was live, Pause
released the monitor capture and published no events for 4s, Resume restarted
capture in ~1s and answered the second generated prompt ("apples") without
duplicating the screen answer, and Stop ended with `session_stopped` as the
final event and exit code 0. The loopback provider received exactly three
requests (fixture markers, then both transcripts) with no image payloads; 34
Pulse samples per run showed the default sink unchanged, no microphone
(`alsa_input`) recording, and only the owned monitor captured; the null sink
was removed on cleanup. `tests/gtk_conversation_checks.py` adds a combined
screen+spoken panel check covering both turns, the screen text, the recognized
transcript and the Pause/Resume/Stop labels (3/3 pass with the private
GI-Cairo bridge; system GI-Cairo still reports the known foreign-struct
`TypeError`s). Command: `python3 tests/acceptance/native_combined_audio_screen.py
--chrome /opt/google/chrome/chrome --cli target/debug/socket_stream --pactl
$(command -v pactl) --display-socket $XDG_RUNTIME_DIR/wayland-0`. Rust
fmt/Clippy and 333 tests pass unchanged; `python3 -m unittest discover -s tests`
runs 853 tests with the same 47 host-specific mutter/guard failures whether or
not these changes are present. Scoped limits: one English fixture window, two
short generated clips, loopback mock answers (no real inference), one private
GNOME/Wayland session, no microphone/headphone/Bluetooth routing, no
multi-window or inaccessible-application coverage, no OCR/portal/vision path,
no long-session soak, and panel rendering is exercised with synthetic events
rather than a live UI session.

Production-GTK combined live verification (2026-12-02): the new opt-in
`tests/acceptance/native_gtk_combined_live.py` drives the REAL
`linux-gtk.py` controller (in-process `create_window()`) inside a private
headless sway desktop with a private D-Bus/AT-SPI bus, so every control is the
shipped one: the fixture Chrome window is chosen through the panel's
"Window…" dialog, the owned null-sink monitor and Solo-practice speaker role
through the "Audio listening settings" dialog (source=system, device=<sink>
.monitor, role=practice), and Start through the panel's "Start fresh" button
plus the real consent dialog. The production preflight launched one
`audio-live --read-screen --stt moonshine --provider openai-compatible
--speaker-role practice --device <owned monitor>` child against the saved
practice provider profile (openai-compatible, api.openai.com, gpt-6-luna);
the API key stayed in the child environment only — never in argv, never in
the report (`credential_absent_from_report: true`). One real session passed
end-to-end: capture started on the owned monitor in 0.6s, the automatic
accessibility screen turn (fixture markers in the AT-SPI tree) answered in
6.0s and rendered in the mapped panel, a real panel "Capture" click forced a
second screen turn, Pause released the monitor capture (zero events for 4s,
label Resume), Resume restarted capture without duplicating the screen
answer, and one generated spoken clip ("binary search") was transcribed by
real Moonshine and answered with the transcript and answer rendered on the
panel (source label "System audio"). Stop ended the child with exit code 0
and no events published afterwards. The real provider received exactly three
requests (2 screen turns + 1 spoken turn, within the ≤3 budget); `ai_input`
events carried the fixture markers and spoken transcript with no image/base64
payloads; 42 Pulse samples showed the default sink unchanged, no
`alsa_input` microphone capture, only the owned monitor recorded (none while
paused), and the null sink was removed on cleanup. Command:
`timeout 300 python3 tests/acceptance/native_gtk_combined_live.py --chrome
/opt/google/chrome/chrome --cli target/debug/socket_stream --pactl
/home/rashid/.local/bin/pactl --output <report.json>`; `--self-test` covers
the display-free guards. `cargo fmt --all -- --check`, `cargo clippy
--workspace --all-targets -- -D warnings` and `cargo test --workspace` pass;
`python3 -m unittest discover -s tests` still runs 853 tests with the same
pre-existing host-specific mutter/provider-settings failures (tracked tree
unchanged apart from this acceptance script). Scoped limits: one English
fixture window, one generated clip, one in-process controller run on a private
headless sway desktop (not a full GNOME session), real external provider with
exactly three benign generated requests, host PipeWire/Pulse default sink
untouched, no microphone/headphone/Bluetooth routing, no OCR/portal/vision
path, no multi-window or inaccessible-application coverage, no long-session
soak, and provider answers are free-form (asserted non-empty and rendered,
not exact text).
