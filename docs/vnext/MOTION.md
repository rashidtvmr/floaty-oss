# Shared native motion system — OpenCode Android reference (FXN-046)

Status: normative vNext spec; implementation and physical-device profiling pending. Applies to Floaty and Petly on macOS, Windows, Linux, iOS and Android. Supersedes the provisional fixed-duration cubic-bezier motion defaults in DESIGN.md and tokens.json v1. Retain the earlier visual designs, opacity, minimal labels, native interaction policies and design intent; motion behavior is now governed by this contract.

## 1. Source-level reference and limits

Reference repository: https://github.com/anomalyco/opencode-android/tree/15101d93afedc2bcb3621fa75a42e9985fd4837c (dev head inspected 2026-12-09), MIT license copyright 2026 Anomaly. It is native Kotlin, Jetpack Compose and Material 3 Expressive; its README states iOS is the spec for functionality/flows and Android uses native visuals. We want its motion discipline, not a Kotlin rewrite or a copy of its branding. Preserve MIT copyright/license on reused or substantially ported source; pin revisions, record source mapping and use reviewed clean dependencies.

Observed files (all relative to pinned revision):
- core/src/main/kotlin/ai/opencode/core/motion/MotionConstants.kt (018282f0162024d89d5f2660d0712a380025f76e): centrally tunable springs, fades, geometry, ambient values.
- MotionRole.kt (44ff5eba68cc4df0657106f9981f245898616409): fourteen semantic roles, enter/exit mapping and reduced-motion translation.
- SpringSolver.kt (2ba7a2a8e129fc0fc63a2d8a51eaa8d328cd8dbd): analytical under/critical/overdamped solver, continuous retargeting and settlement.
- MotionFrameLoop.kt (2144f5e992fccd51eccfb27841b687f8b19fa981): display frame clock, bounded delta after hitch, per-frame developer time scale, OS reduced-motion observer.
- MotionRelease.kt (bc1d555c5dc148740a8353121e2cf8a245b839e2): directed flick/halfway threshold, relative velocity and invertible rubber-band.
- MotionPress.kt (0f9e19a4fc6313ffef553b23be90d5ebbe23fbeb), MotionPresence.kt (see pinned tree), MotionReduce.kt (c42eeccaea5ad049606ee2a691904be60a7009f2): transform/opacity presence, tactile feedback and consistent accessibility.
- PageTransitions.kt (a77c8192fa15a6b9389c4d9a78d610549b2b54da): shared-axis navigation and predictive back, RTL and reduced-motion branches.
- AmbientClock.kt (4ac07a63484c6fbc31c4603733103b12f8bc2330): shared phase clock, rate-limited lifecycle-aware loops.
- TransitionBlur.kt (1a25715a94404a5821cbd308f99ea3c49204d88a): transition blur explicitly disabled on Android. Do not confuse animated blur with backdrop material.
- OpenCodeMotionScheme.kt (7ed66a9b3868f2034ae15ae73915c3b60876804e): delegates Material component motion to M3 Expressive.
- core/src/main/kotlin/ai/opencode/core/ui/OpenCodeScrolling.kt (db6134e95e94d1c0628a843ac67a1fb95258718a): overscroll/title collapse only if content scrolls.
- feature/composer/src/main/kotlin/ai/opencode/feature/composer/ComposerKeyboardMorph.kt (e5b23cf9ca216c5fdbf396e2606f993a7212addd): reads real animated IME insets during layout/draw, follows keyboard progress/reversals and holds state in background.
- core/src/test/kotlin/ai/opencode/core/motion/MotionSystemTests.kt (85b2cea0bb4c11ac23a487a4b132dc5fc09d6a29): role defaults, reduced motion, spring parity/frame invariance, interruption, release, inverse rubber band, ambient clock and display-link tests.

We inspected sources, not an installed APK or its measured frame timings. The implementation agent MUST build/run the reference revision on authorized Android test hardware if practical, capture comparable short videos/frame traces and document observed interactions; if unavailable, record source-only baseline and still measure our own real device performance. Do not assert pixel-identical motion or measured parity without evidence.

## 2. Architecture: motion independent of renderer

Create proposed shared crate `crates/floaty_motion` (name may be reconciled with workspace conventions), pure Rust, independent of Native Shell/Rune/platform APIs. API: MotionRole, Phase, MotionCurve, MotionTokens, SpringState, SpringSolver, MotionClock, MotionPose, GestureRelease, RubberBand, MotionTrack, MotionTimeline. Input monotonic frame timestamp, scalar/vector value, velocity, target, role, reduced-motion and time scale; output immutable sampled pose and settled state. Keep Rust/Tokio provider, sync, capture and task work off the render/UI thread. Native UI framework selected only by FXN-045 proof-of-concept; implement renderer-specific thin adapters that sample the same solver and generated tokens or prove native spring mapping matches golden traces. No JavaScript VM/DOM/WebView animation loop. No separate per-OS spring constants or competing UI frameworks by default.

Use closed-form mass-normalized damped spring (all three damping regimes, stable finite inputs): omega = 2*pi/durationSeconds; zeta = max(0.01, 1-bounce) for bounce >= 0, otherwise max(0.01, 1/(1+bounce)); stiffness = omega^2. Duration here is a spring response parameter, not time-to-settle. Integrate actual monotonic frame delta; when retargeting preserve current position AND velocity unless explicit gesture velocity overrides; cancel/reverse from sampled state, never restart from endpoints. Snap only after both position and velocity tolerance met, use unit-appropriate tolerances (reference position 0.25 logical px, velocity 4 logical px/s for geometry, separate thresholds for normalized opacity/progress); validate nonfinite, negative duration/delta, zero distance and long suspension. Interpolated alpha/clip/radius clamped to valid geometry without clipping normal position overshoot prematurely. Use one shared clock and coherent per-transition geometry + content progress, with deterministic virtual clock for tests. Frame callback via display vsync (platform adapter); cap hitch integration to at most two measured frame periods, account raw dropped time separately, suspend when hidden/unmounted/idle; support adaptive 60/90/120Hz, no forced 120Hz on battery. Developer mode time scale affects all roles and phase continuously, with freeze/step/slow motion; normal mode no debug overhead.

## 3. Canonical motion tokens

The reference defaults are adopted as starting values (seconds and bounce, not fixed duration completion); versioned `tokens.json` is the source of truth. No magic animation numbers in screens. Explicit role mapping covers fourteen roles:

| Role | Enter | Exit / reversal |
|---|---|---|
| Press | ease-out 0.10s, scale 0.97 | micro-in spring |
| MicroIn | spring 0.26s / 0.15 | MicroOut |
| MicroOut | spring 0.18s / 0 | same |
| Swap | ease-out 0.22s | ease-out 0.14s |
| Layout | spring 0.34s / 0 | Collapse |
| Collapse | spring 0.26s / 0 | same |
| PanelOpen | spring 0.40s / 0.10 | PanelClose |
| PanelClose | spring 0.30s / 0 | same |
| Surface | spring 0.44s / 0 | same |
| Release | omega 28.5 rad/s, critical damping | carry gesture velocity |
| Flight | spring 0.38s / 0 | same |
| Keyboard | system IME progress first, fallback 0.267s / 0 | follow reversal |
| Dim | ease-out 0.32s | same |
| Reduced | 0.20s opacity-only ease-in-out (or instant if OS/user disables animations) | same |

EaseOut cubic (0,0,.58,1); EaseInOut (.42,0,.58,1). Content delay 50ms only where helpful (never delay critical action feedback), stagger 20ms capped 100ms; micro-in scale .85 for small glyphs, swap/exit .96, roll 5dp, entrance rise 6dp, panel rise 10dp. Reference release commits at halfway unless directed flick exceeds 250 logical px/s (reverse flick vetoes). Rubber-band coefficient .55, invertible curve and continuous slope; preserve velocity on re-grab; adapt gesture thresholds for touch/pointer accessibility and do not intercept OS gestures. Ambient breath 1.70s / sweep 1.60s only for active meaningful status; phase shared across components, background throttle or suspend. Unlike the source's ambient foreground default of 60fps, Floaty may sample at display rate for interactive transitions; no perpetual repaint at rest. Native Material or OS-provided controls may use system animations if semantic equivalent and visually reviewed. Transition blur default off on Android and wherever performance/material support insufficient; static glass separately capability gated. Reduced motion: no spatial travel, morph, overshoot, scale, blur, rotation, stagger or ambient loops; immediate layout with opacity transition if allowed. Preserve focus and hit regions.

## 4. Apply to every surface, not only the island

- Desktop island: Surface for continuous shape expansion from notch or floating capsule; PanelClose for collapse, Flight for dock/detach/position/resize. Width/height/radius/anchor/clip/material opacity derived from one coherent animation. Gooey topology achieved by connected parametric path or GPU mask, not a pile of independently fading rectangles. Geometry, visual bounds and native hit-test updated coherently; full pass-through remains full throughout. Pin question persists; reveal content after space exists; stream coalesced updates, no per-token re-layout of whole tree, preserve user's scroll anchor. Always respect previous permission/capture restrictions. No fake notch on other OS.
- Petly: subtle press feedback; MicroIn for meaningful suggestion, PanelOpen for task review, Flight/Release for drag/dock, finite attention state; idle static. Visible authorized observation/action indicator must stay legible even under reduced motion. User takes over immediately; no animation blocks Stop or revoke.
- Settings and mobile navigation: shared-axis horizontal push/pop 300ms, 30dp travel, outgoing fade 90ms; 150ms reduced navigation fade unless OS disables. Predictive back preview (scale .90, shift 16dp, corner 28dp where appropriate) follows real gesture, cancel restores exact pose and scroll. Respect RTL and system navigation. Use fade-through for sibling tabs. Sheets/detents follow finger, release from current velocity; no overscroll on content that fits.
- Composer: actual animated IME insets drive layout/keyboard progress; no competing independently guessed timer; fallback spring only if API unavailable, record platform limitation. Preserve draft, selection, focus, content anchoring and keyboard reversal/split/floating keyboard. Lazy lists with stable IDs; coalesce streamed changes per frame, incremental Markdown parse/cache, virtualization, background parse with generation guards. Pinned or manually scrolled answer must not jump.
- Menus, popovers, model/race selector, onboarding, profile, permissions, task inbox, sync conflict dialogs, error/empty states: use semantic roles and shared components; feedback immediately, no animation gate for data availability. Do not reproduce proprietary assets/layout wholesale.

## 5. Motion playground and measurements

Add internal design/debug playground with synthetic data, timeline scrubber, roles/duration/bounce, frame-rate/time-scale controls, interruption and reverse gestures, fake streaming 100+ chunks/sec, input-region visualization for normal local pointer tests, reduced motion, themes, long text, dynamic type, keyboard and multi-monitor/DPI. Export only reviewed synthetic traces/videos, no private captured content. Commit replayable event/pose golden vectors and source attribution. Validate renderer adapters against shared reference math with documented numeric tolerance. Capture actual presentation frames (not just simulation updates); record CPU/GPU, memory, battery/thermal on mobile, startup, input latency and dropped frames. Compare same hardware, refresh rate, build mode, workload and power state; report p50/p95/p99 and jank over repeated runs. Proposed targets: p95 <=16.67ms at 60Hz, <=8.33ms at 120Hz where device supports and permits; <1% dropped/janky frames in agreed 30s synthetic scenario on reference hardware, no continuous repaint idle, desktop idle <1% one core. Distinguish display refresh from app frame rate, GPU presentation from CPU time. If OS/compositor prevents a target, report exact limitation and measured data; don't claim parity. Android FrameMetrics/JankStats/Perfetto, Apple Instruments/Core Animation and display-link traces, desktop compositor/native presentation tools as applicable; no telemetry of user content. Gate CI on deterministic solver/gesture tests; native traces and real hardware reports gate release.

## 6. Acceptance

MOT-A01 exact role/token defaults and generated parity across five OS; A02 analytic traces for critical/under/overdamped including invalid input; A03 60/90/120Hz invariance and continuous retarget value/velocity; A04 rapid reversal/regrab and release threshold/reverse flick; A05 rubber-band inverse and slope; A06 hitch, suspend/resume and clock/time-scale continuity; A07 coherent island morph/clip and safe native pointer hit regions during transitions; A08 streaming Markdown stress with stable scroll/focus/pin; A09 IME interactive reversal, safe areas and draft retention; A10 sheet detents/back cancel/RTL/nested scrolling; A11 reduced-motion and OS animation changes live, all ambient loops stop; A12 idle/hidden surfaces not repainting; A13 native frame profiling, jank/power budgets and hardware report; A14 accessibility/touch/keyboard focus and immediate stop/revoke; A15 playground replay and visual snapshots with clear reference attribution; A16 mobile Dynamic Island follows system timing, not custom OS animation, test state projection in MOBILE-SYNC.md. Preserve 99% changed production line/branch target and independent review; no source-level tests substituted for actual runtime evidence.

FXN-045 must prototype these representative roles/gestures with both UI candidates before ADR. FXN-046 builds shared solver, tokens, playground, tests and renderer integration after ADR. FXN-050/060/PET-050/MOB-010 consume this contract; release FXN-080 requires native verification and approved limitations. Existing HTML reference captures remain visual targets; do not silently replace them with the upstream app's UI.
