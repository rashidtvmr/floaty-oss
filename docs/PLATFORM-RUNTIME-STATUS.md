# Platform runtime and conversation status — 2026-11-29

## Verified on HP

Ubuntu 26.04 LTS, GNOME Wayland, GTK3. The Linux dependency checker passed
with the HP's private runtime tools on PATH. Host Python can import AT-SPI,
and the session accessibility bus responded to its address-readiness query.
No accessibility tree or personal desktop content was read for these checks.
This is dependency/service readiness, not proof that a particular Chrome
window supplies an unambiguous or complete accessibility tree.

The visible conversation now contains the last 24 question/answer pairs,
with one inline pin per question and no separate question disclosure or
duplicate question-history list in the panel. One pinned review selection
is supported at a time. The compact status distinguishes missing AT-SPI,
ambiguous focus, an unavailable selected window, and timeouts without
changing the source-selection algorithm. For ambiguous focus, use the
existing explicit, authorized source selection. No browser-name preference
or automatic cross-window fallback was added.

## Packaging boundaries

| Component | Current status |
| --- | --- |
| Linux Rust CLI, Python UI sources, Moonshine helper | Included by the current portable-release packaging script |
| Linux GTK/Python/GI, AT-SPI bindings, GStreamer, OCR and audio utilities | The current package still relies on host or separately installed compatible tools/libraries. HP runtime tools are not a portable all-inclusive package. |
| Linux accessibility, D-Bus, compositor, audio server | Operating-system/session services. These cannot be replaced simply by shipping a copy of their client libraries. |
| macOS | Separate AppKit UI, native AX/Vision/audio APIs, OS permissions. New GTK conversation layout is not ported or validated here. |
| Windows | Native desktop entrypoint is currently a placeholder; no verified Windows UI Automation implementation or installer. |

A self-contained user-space package should pin and bundle compatible
redistributable runtime components for each target architecture, with
license notices and clean-machine installation tests. It still needs the
host's supported accessibility interfaces, session and permissions.
Native macOS and Windows machines and platform-specific acceptance tests
are needed before claiming behavioral parity. The existing macOS/Linux
CI source-path references were corrected, but remote CI was not executed
on this HP.

## Checks

Run the focused, synthetic native GTK conversation test on the logged-in
Linux desktop with the GTK-capable Python interpreter:

```sh
GDK_BACKEND=wayland python3 tests/gtk_conversation_checks.py
```

The test creates only its own visible panel and generated question/answer
events. It verifies pinning, copy, streamed history, scroll position and
reset. Use SOCKET_STREAM_GTK_ARTIFACT_DIR to retain a drawing of that
generated widget. It performs no screen capture, provider call, microphone
recording or compositor modification.

On the HP: 74 focused Python tests, two native conversation tests,
196 Rust tests, formatting, Clippy and workspace build passed. Existing
deprecation warnings were observed from GTK/PyGObject; no GTK warning or
callback failure was reported by the native conversation test.
The broader native workspace suite, real model generation, ordinary
desktop-wide foreground selection reliability and non-Linux parity were
not verified in this change. The model context backend was not changed.
