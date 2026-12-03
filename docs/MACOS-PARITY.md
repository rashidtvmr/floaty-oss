# macOS parity release checklist

Use the Ubuntu desktop as the functional reference, and compare approved UI
states against Remio separately. A compiled or packaged feature is not evidence
that it works in the installed macOS app.

| Area | Release evidence required |
| --- | --- |
| Sessions and source controls | Screen-only, microphone, playback, combined inputs; explicit consent; pause, resume, stop and restart from both the app and panel. |
| Capture and shortcuts | Physical global shortcuts while Chrome is frontmost; manual Read Screen in screen-enabled sessions; no reads while paused/stopped, from an audio-only session, or without OS permission. |
| Screen context | Chrome text fixture and multiple DOM changes through the actual macOS AX reader and keyed diff pipeline; unchanged text must not cause duplicate answers; denied AX and opt-in OCR exercised independently. |
| Conversation | Manual and inferred questions, streaming answers, next-question cancellation, pin/follow latest, scroll/selection/copy, code formatting, live transcript, and fresh state after restarting. |
| Interview context | Explicit resume/JD import, preview and disclosure of the selected provider; validate that material appears only in the intended session and not in diagnostic or archive events. |
| Speech | Document engine origin and license; verify both generated and authorized live audio, permission denial, pause/resume and shutdown. Keep engine identity explicit in results. |
| Settings | Compare provider/profile manager, model discovery and selection, appearance, compact mode, shortcut editor, archive and export against Ubuntu. |
| Design and accessibility | Record the Remio version and evidence for interaction states; verify original design tokens, VoiceOver labels, keyboard navigation, reduced motion, contrast, and compact-window overflow. |
| OS-native behavior | Document any Linux-only behavior without claiming equivalence; test permissions and helper identity in an installed build, not only from the terminal. |
| Packaging | Verify deployment target for all binaries, code signature, clean install, archive integrity and on-device tests on the minimum supported release. |

Use synthetic documents and audio for routine automation. Test screen reading
in a dedicated Chrome profile with controlled pages; never use the user's
personal tabs. Live microphone and playback checks require the OS's ordinary
permission flow and a separate authorized hardware run. Report pass, fail and
skip per check; no suite can guarantee recognition on every app or page.

The Mac **Listen** button selects SocketStream's bundled transcription worker
(`--stt embedded`) for microphone or system playback. Audio capture remains
owned by SocketStream; Hex's window, desktop service, and installation are not
required for this mode. Missing worker/model files stop startup before opening
the source. The existing desktop-service adapter remains a separate explicit
CLI option (`--stt hex`); the CLI and Linux defaults are unchanged. Hardware
audio validation is still an independent release gate.

On Apple silicon, the bundled Anomaly `transcribe.cpp` worker and Parakeet
model finalized two generated speech turns while the PCM stream was still
open. A separate native CLI run produced a transcript and an answer from the
mock provider with an isolated home containing no Hex discovery file. These
tests used generated audio, not the microphone or a system playback device.
`scripts/test-macos-embedded-bundle.py` also verified two concurrent sessions
from an extracted QA app with Hex running. Each CLI owned one worker; stopping
the first left the second worker and Hex alive. This does not establish that
two apps can share every hardware audio device.

Resume/JD reference text is pasted into the Mac panel, queued in memory for
one session, and sent through the child process's control pipe before capture.
It is supported with Ollama or a single OpenAI-compatible provider. Reference
text is attached to each outbound user prompt separately from stored turn
history. API diagnostics and archive/export are disabled for reference sessions.
Provider responses can still quote the material, and a provider may retain
requests. Verify with synthetic references before using personal data.

`python3 scripts/test-macos-chrome.py --self-test` checks the synthetic fixture
and protected-node filtering. On this host the live command opened the fixture
in an isolated Chrome profile, but macOS did not make that instance frontmost,
so no accessibility tree was read. Run the live check in an interactive Mac
session with the fixture window in front. Use `--ocr` only for a separate
authorized OCR check. The harness does not exercise hardware audio or prove
that an installed app has the permissions it needs.

## Native panel design reference

The read-only REA investigation covered Remio Host 4.0.1 (build 2611300844)
using bundled resources, Swift metadata, and numeric constants. It found a
separate design system for spacing, typography, glass surfaces and reduced
motion. It did not observe a running UI or establish exact palette values,
shape radii, or timings. SocketStream uses its own AppKit tokens and assets:
rounded inset cards, a quiet top glow, readable conversation type, and a
short entry fade disabled by macOS Reduce Motion. This is an interpretation,
not a verified visual match or a port of Remio code.

The native panel supports previous/next turn navigation over a bounded session
history, pinning without interrupting the live session, fenced-code styling,
and an explicit Ask dialog for active sessions. Appearance settings expose
opacity, conversation text size, and reduced motion. The Shortcuts menu can
edit, unbind, or restore an individual Mac binding; the existing OS grant and
configuration-wide enable gate still apply. Native self-tests cover navigation,
follow-up control framing, appearance bounds, and shortcut conflicts. Physical
shortcut delivery and visual/VoiceOver testing still need an interactive run.

### Provider profiles

**Practice → Provider profiles** saves named provider, endpoint, and model
presets. Applying one is explicit, requires an idle app, clears the active API
key and any queued résumé/job-description text, and leaves previously saved
startup settings alone unless you apply new Settings. Presets do not contain
API keys. **List models** fetches a catalog without requesting inference. The
selection applies only to the current run unless saved explicitly in Settings;
switching models clears any queued résumé/job-description reference. Ubuntu's
per-profile credentials and fallback selection are not yet matched.

The Ollama URL is configurable in Settings and can be saved in a named preset.
Existing presets without a URL use the default loopback endpoint. Session
consent is checked against the selected provider, endpoint, model, and queued
reference immediately before capture starts; if they change, authorize again.
