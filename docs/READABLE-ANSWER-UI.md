# Linux reading workspace — design and verification

## Delivered behavior

The Linux control window is a light workspace with five pages: **Session**,
**Capture sources**, **Appearance**, **Shortcuts**, and **Tools & diagnostics**.
The floating window pairs a dark command capsule with a separate translucent
answer card. The conversation feed renders every retained pair as one card with
the **answer on the left** and its **question on the right**.

- **Conversation timeline.** Every retained question/answer pair stays visible in
  one scrollable feed (answers left, questions right), not only the latest pair.
  Cards render incrementally: an unchanged card is never rebuilt, and a new turn
  never resets the reader's scroll position. Provider Markdown is rendered with
  native GTK widgets and text tags only — bold, headings, inline code, fenced code
  with a **Copy** button and horizontal scrolling, tables and numbered pills. There
  is no HTML renderer, no network load and no code execution; model text is never
  parsed as Pango markup or as a URI, so untrusted content stays inert and
  selectable.
- **Pinned header.** When a pinned pair scrolls out of view and more than one pair
  is retained, a compact header shows its question and jumps back to that answer
  (respecting reduced motion). With a single pair nothing scrolls out, so the bar
  stays hidden rather than spending reading space.
- **Freeze / Continue.** **Pause answer** freezes the whole presentation, including
  the retained timeline; **Continue** catches up to the newest state. Answers are
  retained while a batch is still processing, empty, or failed, and a new session
  resets the feed. Honest retention is 96 conversation pairs (24 for the legacy
  single-answer path).
- **Pin question** holds that Q&A pair as newer speech/questions arrive. Incoming
  tokens still belong to the active request. **N new · Latest** returns to the
  current pair; history rows and previous/next shortcuts select retained pairs.
- Up to 96 conversation pairs stay in memory (24 on the legacy path), preserving a
  pinned pair during eviction.
  Restarting capture creates a fresh session/history. Stop retains the visible
  answer and its completion/partial status while stopping the live session.
- Paragraphs, headings, emphasis, lists and fenced code are rendered locally.
  Code keeps its indentation and horizontal scrolling; Copy keeps Markdown.
  The `Question:`/`Answer:` provider envelope is displayed once, without repeating
  the captured accessibility tree. Model content is never executed.
- Answers follow the bottom during streaming only if the reader is already at
  the bottom. Reading higher in a long answer preserves that scroll position.
- Background opacity defaults to **90%**, configurable **55–100%**. Text stays
  opaque at rest. Text size defaults to **16 px**, adjustable **13–22 px**.
  Preferences preview immediately and persist on Save.
- **Cursor blending: On/Off** is available in the panel toolbar and Appearance.
  On passes background hover/clicks through on X11/XWayland; off restores full
  panel selection and scrolling. Close, Pin, the prompt/Send controls and resize
  handle remain input-active. The toolbar saves only this setting immediately;
  other Appearance previews still need Save. `desktop.appearance.cursor_blending`
  defaults to `true`. Native Wayland
  disables the unsupported toggle and uses normal full-panel input.
- **Capture screen** reads once; the prompt field and **Send** accept a custom
  question, using the current screen context when available. Listening can read
  the screen in parallel after the combined screen/audio authorization.
- Clicking the prompt explicitly permits keyboard focus; Enter sends once and
  clears the field. Clicking selectable text permits selection when blending is
  off. Leaving the panel restores nonactivating behavior; showing it does not
  automatically focus it.
- The standard panel is **720 × 620**; compact is **560 × 456**. Drag the
  SocketStream portion of the capsule to move it; drag the lower-right handle to
  resize it. Native Wayland placement/resize requests depend on its compositor.
- Map fades are **140 ms**, stack/revealer transitions **160 ms**, and button
  transitions **120 ms**. Reduced motion and GTK's animation preference disable
  these effects. There is no perpetual typing animation.
- All seventeen Linux shortcuts can be typed or recorded in-app. Their scope is
  the focused **control window**. Save applies immediately; Reset edits the form
  until saved. See [SHORTCUTS.md](SHORTCUTS.md) for defaults and persistence.

Closing the workspace keeps the session running in the background. Closing the
panel hides just the panel. **Quit SocketStream** stops owned processes and exits.

## Public reference and interpretation

The redesign follows public Cluely screenshots inspected on 2026-11-15:

| Source | Evidence used |
|---|---|
| [Changelog](https://docs.cluely.com/changelog) — `usescreen.png`, `newdesktopdesigns.png` | Floating capsule/card separation, 8 px gap, dark `#17171c` surfaces, pale-blue question, left-aligned answer |
| Changelog — `NewDashboardv3.png` | Light `#fafafa` workspace, `#f4f4f5` panels, restrained borders and blue accents |
| [Live Insights](https://docs.cluely.com/feature/liveinsights) | Question/answer presentation and compact session controls |
| [Settings](https://docs.cluely.com/feature/settings) | Editable shortcut affordance and settings grouping |
| [Public site](https://cluely.com/) | Supporting palette/motion references |

The parent directly inspected the three principal screenshots, alongside measured
reference notes. Public images do not establish Cluely's exact desktop animation
timings, font, outer radius or backdrop blur. The timings above are SocketStream
choices. This GTK implementation uses real background alpha, without claiming a
pixel-identical Cluely app or compositor-provided backdrop blur. SocketStream keeps
its own name, controls, providers and process identity.

## Verification scope

Testing uses synthetic questions and a synthetic JSONL child process with isolated
temporary preferences. It covers the actual GTK widgets, not just mocked UI calls.
The verified host is Ubuntu 26.04.1 x86_64, GNOME 50, GTK **3.24.52**; the panel
uses the existing XWayland dock path.

`tests/gtk_workspace_checks.py` covers:

1. CSS/layout, all workspace pages and compact reading space.
2. Shared pin/history state, new-question counts, transcript and copied Markdown.
3. Long-answer scroll retention and horizontal code access.
4. Appearance preview, Save, reduced motion and GTK animation preference.
5. Shortcut recording, conflicts, Save, Reset and enabled state.
6. Pause/Resume, Stop, new-process identity and pipe cleanup.
7. Stop-before-startup and natural replay completion.
8. Capture-setup completion after window exit, using a synthetic worker.
9. Real pointer drag/resize and `WM_CLASS=socket_stream_overlay`.
10. Physical-keycode Super+F8 dispatch to the focused control window.
11. Cursor-blending controls, input-region transitions and saved preference.
12. Physical prompt click, typing and Enter with default-ON blending.
13. The full conversation timeline: every retained pair is visible, questions
    right / answers left, with numbered pills and a code Copy button.
14. Pinned-header visibility and jump (with reduced-motion), freeze/Continue, and
    answers retained during processing, empty and failed batches.
15. New-session reset, follow-the-bottom scroll stability, and the reader's
    selectable-press focus hook.

The pointer check measures **(600, 230) → (664, 266)** and
**720 × 620 → 800 × 680**. XTest supplies input under Xvfb. For GNOME Wayland,
`tests/run_gtk_input_checks.py` creates a temporary, explicitly named uinput
device, runs GTK as the desktop owner and destroys the device in `finally`.
No input service or permanent device is installed. XTest clicks were not delivered
to GTK on this GNOME session; xdotool's symbolic Super+F8 synthesis also added an
unwanted Alt modifier, so the key test sends actual keycodes.

The compositor-input check found a genuine drag issue after the capsule redesign:
module-level `Gtk.grab_add/grab_remove` were unavailable. Using the widget methods
restored motion/release delivery outside the small drag handle. Hide and destroy
release active drag/resize grabs.

### Reproduce

```sh
SOCKET_STREAM_GTK_POINTER_CHECKS=1 xvfb-run -a -s '-screen 0 1920x1080x24' \
  python3 -W ignore::DeprecationWarning -W error::ResourceWarning \
  tests/gtk_workspace_checks.py
```

For GNOME compositor input, run `tests/run_gtk_input_checks.py --user <desktop-user>`
as root with that session's `DISPLAY`, `XAUTHORITY`, `WAYLAND_DISPLAY`,
`XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`. The desktop should be idle during
these opt-in pointer/key checks. `SOCKET_STREAM_GTK_ARTIFACT_DIR` retains PNG
drawings of only the synthetic test windows.

Headless regressions additionally cover request/Stop gates, pinned-pair eviction,
Markdown parsing, defaults parity, config refusal/atomicity, concurrent Python
writers and Python-flock/Rust-CLI coordination. The shared prompt is checked in
real local HTTP fixtures for streaming and ordinary chat-completions requests.
The streaming fixture now consumes the complete POST before closing, preventing
TCP resets with the longer system prompt.

## Independent review and remaining limits

The UI/state/prompt pass and shared persistence changes received separate read-only
reviews. Persistence approval includes independent no-follow, malformed-file,
mode, preservation and locking probes. Follow-up review approved shared
HOME-absent path handling and strict rejection of explicit-null appearance sections.
The late capture-setup callback has an exit guard and a real GTK regression.

This verification does not establish native Wayland behavior outside GNOME,
out-of-focus global shortcuts, macOS support for the five new actions, real audio
device latency/permissions or multi-hour soak behavior. The bundled English
Moonshine engine and existing provider configuration remain in use.

Capture exclusion retains `socket_stream_overlay` identity and the existing
private Mutter runtime. Its prior successful activation and user-confirmed sharing
result are recorded in [GNOME-CAPTURE-EXCLUSION.md](GNOME-CAPTURE-EXCLUSION.md).
Synthetic widget drawings, runtime activation and user confirmation are separate
from automated received-share-pixel evidence, which remains incomplete.

## Verification record (2026-11-16)

- Rust: 50 CLI and 134 core tests passed; formatting and Clippy passed.
- Local Python unit suite: 604 tests OK (6 skipped).
- Acceptance suite: 26 OK (6 skipped) with `CARGO_TARGET_DIR` set to the current
  build; leaving it unset lets the suite pick up a stale worktree binary and
  produce six false failures, so the variable is part of the documented command.
- Shortcut defaults parity: 2/2 (Python ↔ Rust ↔ Swift).
- GNOME Wayland desktop GTK input suite: **13/13** passed with the saved cursor
  toggle. Physical prompt typing and Enter dispatched exactly one `aa` question.
  Independent XShape readback found **7 rectangles ON / 1 rectangle OFF**, with
  the answer background excluded initially and after toggles, and the controls
  included. The test uses production scheduling, without directly calling the
  private shape-application method.
  The key test obtains a real X server timestamp, requests focus on the
  mapped control window and verifies focus before physical uinput Super+F8.
  Earlier drag-then-key failures used stale XQueryPointer coordinates to establish
  focus; those coordinates are not authoritative over native Wayland surfaces.
  The role of Xwayland warp emulation or a compositor guard in those failures
  remains unproved. Experimental explicit-cursor hooks were removed.
- The input-shape failure was an invalid Pycairo API call: `Region` has `union`,
  not `union_rectangle`, on the tested Cairo 1.27.0. The exception had been
  swallowed. The corrected call uses `union(RectangleInt(...))` and stores the
  region through GTK's widget API so layout/CSD updates retain it. Earlier
  scheduling/asynchrony explanations did not establish the cause.
- The manual vision regression failed against the old CLI's text-only request
  and passed after reading PNG bytes before stopping/dropping the owning reader.
  Three real-CLI/local-HTTP cases check byte-identical PNG attachment,
  `--no-vision`, and temporary-frame cleanup. Capture/OCR helpers are synthetic;
  these cases do not measure the desktop capture pipeline.
- Independent read-only review found no release-blocking defect in the single-key
  persistence, focus/input shape, extraction/OCR or frame-lifetime changes.
  Cursor-only saves intentionally preserve existing appearance values without
  numerically normalizing unrelated fields. Packaging and the bounded restoration
  of the temporary GDM auto-login setting received separate read-only review.

## Conversation timeline verification record (2026-11-17)

Counts are labeled by platform and snapshot; other agents add tests concurrently,
so a single universal number would be stale. The conversation timeline renders
every retained pair as one card (answer left, question right) with native Markdown
— bold, headings, inline code, fenced code with a Copy button and horizontal
scrolling, tables and numbered pills — and no HTML renderer, network load or code
execution. Model text is never parsed as Pango markup or as a URI, so untrusted
content stays inert and selectable.

- **Ubuntu 26.04.1 x86_64, GTK 3.24.52, under Xvfb** (native Wayland remains
  unverified): `tests/gtk_workspace_checks.py` → **49 tests OK (3 skipped)**. The
  skipped checks are the physical-pointer/key ones that need a real desktop
  session; the timeline checks (all pairs visible, numbered pills, code Copy,
  pinned-header jump with reduced motion, freeze/Continue, retention during
  processing/empty/failed batches, new-session reset, follow-the-bottom scroll,
  reader focus hook) run headless and pass.
- **Ubuntu, real Rust CLI**: `tests/acceptance/test_conversation_e2e.py` →
  **13 tests OK**.
- **Ubuntu, freshly built debug CLI**: source acceptance suite → **54 tests OK
  (6 skipped)**.
- **macOS (at that time)**: Python unit suite → **819 tests OK (6 skipped)**.
- **Rust**: `cargo fmt --check` clean and `cargo clippy --workspace --all-targets
  -- -D warnings` clean. `cargo test --workspace` on the Linux runner → **70 CLI +
  141 core** passed; the macOS snapshot reports **70 + 142**. The one-test core
  difference is configuration-specific and was independently verified by the
  parent; it is not attributed to any particular commit here.
- **`git diff --check`**: clean.
- **Global shortcut checks are not passing.** `tests/gtk_global_shortcut_checks.py`
  → **13 tests, 2 failed, 1 skipped**, now assigned to the shortcut owner. The two
  failures are a peer-owned status-text mismatch: an injected backend
  (`name="fake-injected"`) reports every registration as `ok=True,
  reason="registered"`, but `global_shortcuts.py::_compose_status()` only
  special-cases `x11-grab`/`wayland-portal` and otherwise falls through to
  `"Global shortcuts unavailable: this session type is not supported. …"`, which
  never contains the lowercase `"registered"` the tests wait for. The skip is
  `test_grab_fires_while_an_external_window_is_focused`: Xvfb has no
  `_NET_ACTIVE_WINDOW` window manager, so the external fixture cannot be focused.
  Conflict/release/rebind passes.

Retention is bounded and reported honestly: **96 conversation pairs** (grouped)
and **24** on the legacy single-answer path, with a bounded summary rather than an
unlimited history. Grouping semantics: **Solo / Interviewer** pairs group on a
**2-second** window; **Unknown / Interviewee** turns are auto-suppressed. The
legacy path is **screen-only**. The macOS SwiftUI surface is unchanged by this
work. No synthetic UI artifacts or screenshots were retained for this run because
`SOCKET_STREAM_GTK_ARTIFACT_DIR` was not set; the checks draw only synthetic test
windows and never capture the real desktop.

### Independent UI review fix pass (2026-11-17)

A read-only UI review required five corrections, all now in the tree:

- **`set_answer(raw)` without a live session.** When no pair is retained but the
  raw answer is non-empty, the panel presents one bounded local preview card. It
  uses `set_question`/`answer_parts`, never mutates engine state, capture consent,
  context or the network, `append_answer` grows the same card, an empty raw answer
  clears it back to the empty stack page, a new session resets it, and Copy still
  returns the untouched raw answer.
- **Empty Markdown table header cells** use a native bold text tag instead of
  `**` delimiters, so an empty header never renders as a literal `****`.
- **Incremental streaming.** Only the final prose/code block is grown in place,
  so a text selection and a code pane's horizontal scroll position survive each
  80 ms flush; unchanged complete blocks keep their widget identity and are not
  rebuilt or re-shown. A bounded rich-widget budget (`RICH_WIDGET_BUDGET`) falls
  back to one inert, selectable plain view that preserves every character when a
  pathological stream of tiny blocks or a large table would explode the count.
- **Freeze / Continue** now freezes the whole presentation — timeline, history
  list and the "Questions N" count — until Continue, while live status text stays
  separate.
- **Comparison-table cells** expose positional accessible names (header/row,
  column, content) instead of every cell reading "Answer text", and the question
  label falls back to the raw question when the display form is empty.

New headless GTK regressions cover each fix (`test_set_answer_without_history_…`,
`test_empty_table_header_…`, `test_streaming_preserves_selection_…`,
`test_code_horizontal_scroll_…`, `test_unchanged_cards_keep_widget_identity_…`,
`test_pause_freezes_history_list_and_count`,
`test_pathological_table_falls_back_…`). On macOS the pure suites pass:
`tests/test_answer_format.py` **15 tests OK** and
`tests/test_panel_prompt_focus.py` **38 tests OK**. The post-fix GTK suite has
**not** been re-run: at verification time the Linux GTK runner (Nomad job
`socket_stream_linux-test-runner`, allocation `3f65f4ce…`) was `dead`/`complete`.
The **49 OK (3 skipped)** figure above is therefore the last recorded pre-fix
baseline; `tests/gtk_workspace_checks.py` now has 56 test methods and the full
timeline suite must be confirmed on a live runner before this pass is signed off.
