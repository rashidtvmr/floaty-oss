# SocketStream shortcuts

**Ticket:** `HOTKEYS-008` · **Contract:** [A11Y-TREE-SHORTCUTS.md](A11Y-TREE-SHORTCUTS.md), section 3

Linux GTK implements **nineteen editable actions**, with focused-window shortcuts
and an explicit desktop-wide registration through the GlobalShortcuts portal.
Open **Shortcuts → Desktop shortcuts → Enable / reconnect**, then approve or
choose keys in the desktop dialog. The app shows the keys actually approved by
the desktop. macOS retains twelve Swift actions. See
[UI verification](READABLE-ANSWER-UI.md) for the exact tested scope.

**Ctrl+Alt+Up** (`scroll_answer_up`) and **Ctrl+Alt+Down** (`scroll_answer_down`)
scroll the Linux answer by a readable page. Both can be rebound in Keyboard
shortcuts. Mouse wheel/trackpad scrolling works over the answer even with cursor
blending on. After desktop approval, those actions also work while Chrome or
another app has focus. Native macOS does not yet implement these
two actions.

## Actions and defaults

| Action | Default | Linux behavior | UI equivalent |
|---|---|---|---|
| `start` | `Ctrl+Alt+S` | Start authorized screen observation | **Start observation** |
| `stop` | `Ctrl+Alt+X` | Stop capture and inference | **Stop** |
| `pause_resume` | `Ctrl+Alt+P` | Pause/resume a live session | **Pause / Resume** |
| `toggle_overlay` | `Ctrl+Alt+O` | Hide or show the answer panel | **Close panel** / **Open answer panel** |
| `show_overlay` | `Ctrl+Alt+Shift+O` | Show the answer panel | **Open answer panel** |
| `hide_overlay` | `Ctrl+Alt+H` | Hide the answer panel without stopping the session | **Close panel** icon |
| `copy_answer` | `Ctrl+Alt+C` | Copy the displayed answer, including Markdown | **Copy answer** icon |
| `compact_toggle` | `Ctrl+Alt+M` | Toggle the compact reading layout | **Compact layout** icon |
| `toggle_stealth` | `Ctrl+Alt+K` | Toggle keep-above/taskbar window hints; capture rules are separate | **Capture sources → Stealth overlay** |
| `open_settings` | `Ctrl+Alt+Comma` | Open Appearance | **Appearance** / panel settings icon |
| `refresh_question` | `Ctrl+Alt+R` | Request a screen read in an authorized live session; otherwise open the normal capture chooser and consent | **Capture** |
| `quit` | `Ctrl+Alt+Q` | Stop owned processes and exit | **Quit SocketStream** in the sidebar |
| `listen_audio` | `Ctrl+Alt+A` | Open source/authorization selection for English Moonshine | **Listen to audio** |
| `pin_question` | `Ctrl+Alt+B` | Pin/unpin the displayed question and answer | **Pin question** |
| `previous_question` | `Ctrl+Alt+Left` | Pin the preceding retained pair | Select an earlier history row |
| `next_question` | `Ctrl+Alt+Right` | Pin the next retained pair | Select a later history row |
| `follow_latest` | `Ctrl+Alt+L` | Unpin and follow the newest question | **Follow latest** / **N new · Latest** |
| `scroll_answer_up` | `Ctrl+Alt+Up` | Scroll the displayed answer up | Mouse wheel / trackpad |
| `scroll_answer_down` | `Ctrl+Alt+Down` | Scroll the displayed answer down | Mouse wheel / trackpad |

The seven audio/Q&A/scroll actions at the bottom of the table are Linux-only. On macOS,
`open_settings` keeps its provider-settings behavior. On Linux, configure a
provider through **Session → AI provider → Configure**.

### Visibility and session lifetime

- **Minimize app** minimizes the workspace while the panel and session continue.
- Closing the main workspace keeps the session in the background.
- **Close panel** hides the panel without stopping inference. **Open answer panel**
  restores it. The explicit hide and toggle shortcuts have the same behavior.
  Automatic visibility during sharing follows the separate capture-protection preference.
- **Quit SocketStream** stops owned processes and exits.
- `refresh_question` uses the same permission boundary as the Capture button.
  A running stdin-controlled live session receives `read-screen`; a stopped
  session opens the existing chooser and consent flow. A running one-shot task
  cannot accept live control. Refresh never silently chooses a new window.

Capture behavior is documented separately in
[GNOME-CAPTURE-EXCLUSION.md](GNOME-CAPTURE-EXCLUSION.md).

## Editing shortcuts

Open **Shortcuts** in the Linux workspace. Type an accelerator or click its pencil
icon to record keys; Escape cancels recording. **Save shortcuts** checks duplicate
bindings, writes the full set and applies it immediately. **Reset to defaults**
changes the form; Save applies that reset. The enable switch also takes effect on
Save. Editing a shortcut field or recording keys suppresses local action dispatch,
including Quit; recording also suppresses desktop dispatch. A desktop action
pressed in another app remains an explicit action even if Floaty's editor last
held focus.

Saving changed keys closes the old desktop registration. Use **Enable / reconnect**
to request approval for the new keys. Saving unchanged values preserves an active
session. A successfully approved, nonempty desktop binding set remembers the opt-in
for the next launch; the desktop still controls permission. Disconnect, disable,
changed settings, cancellation and failed registration clear that remembered intent.
After portal restart or revocation, use **Enable / reconnect**; failures do not
start repeated permission dialogs.

Preferred keys in the editor can differ from approved keys because of desktop
conflicts or user choices. A partial grant lists unbound actions explicitly. An
empty grant does not mean desktop shortcuts work and is not remembered as enabled.
Approved desktop actions use their desktop keys inside Floaty too, avoiding a
second local dispatch of the same action. Other actions retain local fallback.

The shared JSON config path is resolved in this order:

1. `$SOCKET_STREAM_CONFIG`
2. `$XDG_CONFIG_HOME/socket_stream/config.json`
3. `$HOME/.config/socket_stream/config.json`
4. `./.socket_stream.json` when `HOME` is unavailable

```sh
socket_stream hotkeys init           # create defaults; refuse an existing file
socket_stream hotkeys init --force   # reset shortcuts; preserve other settings
socket_stream hotkeys list           # resolved bindings and platform notes
socket_stream hotkeys print          # user-managed desktop registration example
```

```json
{
  "shortcuts": {
    "enabled": true,
    "desktop_enabled": false,
    "bindings": {
      "start": "ctrl+shift+1",
      "pin_question": "ctrl+alt+b"
    }
  }
}
```

Rules:

- Only the listed actions are valid. Missing actions load their defaults.
- An accelerator is `modifier+...+key`, with exactly one key. Modifiers are
  `ctrl`/`control`, `alt`/`opt`/`option`, `shift`, and `meta`/`cmd`/`super`/`win`.
- Linux/Rust keys: letters, digits, `f1`–`f24`, `left`, `right`, `up`, `down`,
  `space`, `comma`, `period`, `slash`, `semicolon`, `apostrophe`, `minus`, `equals`,
  `tab`, `enter`, `escape`, `backspace`. Arrow bindings are unsupported on Swift.
- On Linux, portable Meta/Cmd/Super/Win means the physical **Super** key.
- Duplicates and invalid entries are rejected. The CLI reports malformed config;
  desktop shortcut loading falls back to defaults so the app remains usable.
- `shortcuts.enabled = false` disables both local and desktop shortcuts, leaving
  buttons available. `desktop_enabled` records successful desktop opt-in only.

### Shared persistence and appearance

The **Appearance** page previews changes immediately; **Save appearance** keeps
them for the next launch:

```json
{
  "desktop": {
    "appearance": {
      "opacity": 0.9,
      "font_size": 16,
      "reduced_motion": false,
      "cursor_blending": true
    }
  }
}
```

Opacity accepts `0.55–1.0`, text size accepts integers `13–22`, and reduced motion
and cursor blending are booleans. Cursor blending defaults to `true`: the answer
background passes hover/clicks to the window below while controls remain active.
Switch it off for normal panel selection and scrolling. The panel's **Cursor
blending: On/Off** button saves immediately and mirrors the Appearance checkbox;
Appearance previews persist on **Save appearance**. Native Wayland disables this
X11/XWayland feature and accepts input over the full panel, retaining the saved
preference for the next supported session. Capture exclusion is a separate setting.
Missing fields use defaults. Invalid appearance data is reported in
the workspace, which starts with defaults. Provider credentials stay in their
separate provider-settings file.

Python saves and Rust shortcut resets coordinate through `<config>.lock` with
POSIX `flock`, reread the latest object and atomically replace it with a `0600`
file. They preserve unrelated sections and unknown siblings inside `shortcuts`.
Malformed/empty/non-object JSON and symlink/non-regular config or lock files are
refused. Correct the reported JSON error before saving again.

`save_config_file(bindings, enabled=True)` writes a **full shortcut snapshot**:
omitted actions take their defaults and the binding map is replaced. GTK passes
all nineteen entries and the enable toggle. Rust `Config::save()` writes all
typed fields while retaining unknown fields recursively; its binding map is also
a snapshot. `hotkeys init --force` only resets bindings and enables them.

Immediate capture preferences and desktop opt-in saves use a serialized worker.
Each request owns an immutable snapshot; waiting writes coalesce to the latest
intent. Quit drains that final intent without blocking the GTK main loop, including
an opt-out requested while an older opt-in is still writing. The exit wait is
bounded to three seconds; failure or timeout is visibly reported, never called a
successful save. A timeout does not make already-running filesystem I/O cancellable.

## Platform behavior

### Linux — X11

`Gtk.AccelGroup` is attached to both the main/control window and the answer panel.
Desktop-wide keys use the same explicit portal registration when the installed
desktop supports GlobalShortcuts. The desktop is authoritative about actual keys.

For user-managed registration, `hotkeys print` emits an `sxhkdrc` block:

```text
ctrl + alt + s
    xdotool search --limit 1 --name '^SocketStream — [A-Za-z][A-Za-z]*$' windowactivate --sync key --clearmodifiers ctrl+alt+s
```

The anchored pattern selects one-word status titles (`Stopped`, `Active`,
`Stopping`), excluding `SocketStream — Practice Answer`. Merge the block into
your `sxhkdrc` if desired. This forwarding path depends on desktop grabs and XKB
symbol synthesis; it is not an app-owned global binding. SocketStream installs
nothing automatically.

### Linux — Wayland

`org.freedesktop.portal.GlobalShortcuts` is the app's supported route for keys
pressed while another app has focus. No raw keyboard monitoring or synthetic
key forwarding is needed. The GNOME backend added this interface in the GNOME 48
release series; GNOME 50 includes the activation-token fix. Availability is still
checked against the actual portal interface version on the running desktop,
because installed components and backend selection can differ.

The app uses a dedicated asynchronous Gio connection. It registers the host
application identity `io.github.rashidtvmr.Floaty` before any portal method. The
explicit Enable action installs or updates a matching managed desktop entry using
the current launcher; an existing valid user-managed entry is preserved. The
entry is separate from the panel's capture-exclusion identity and does not rename
its WM_CLASS. Registry absence on older portals is tolerated only for an absent
method/interface; identity denials are shown instead of bypassed.

Creating a session does not prove registration. Only the actual bound subset
returned by the desktop dispatches actions. Request handles, exact expected
session handles, unique sender identity and application generations are checked.
Changed bindings trigger an authoritative ListShortcuts read; activation is
suppressed until all coalesced list refreshes finish. Owner loss, session closure,
disable and quit revoke callbacks and close the owned connection. The ten-second
startup deadline, fifteen-second session/list deadline and 120-second approval
deadline all produce visible feedback with local fallback.

**Configure desktop shortcuts** uses the portal's configuration UI on interface
version 2. Version 1 directs the user to the desktop's keyboard/application-shortcut
settings. A valid activation token is exposed only during its approved action,
never saved or logged. Only actions opening settings or a capture/audio permission
flow use it to activate the control window; panel scrolling and visibility remain
nonactivating.

Primary references:

- [GlobalShortcuts interface](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.GlobalShortcuts.html)
- [Host Registry identity](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.host.portal.Registry.html)
- [Request handles and responses](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.Request.html)
- [Window handles](https://flatpak.github.io/xdg-desktop-portal/docs/window-identifiers.html)
- [XDG shortcut trigger syntax](https://specifications.freedesktop.org/shortcuts/latest/)
- [GNOME 48 backend release note](https://download.gnome.org/sources/xdg-desktop-portal-gnome/48/xdg-desktop-portal-gnome-48.rc.news)
- [GNOME 50 activation-token release note](https://download.gnome.org/sources/xdg-desktop-portal-gnome/50/xdg-desktop-portal-gnome-50.alpha.news)

### Verification scope

The recovery implementation has fresh offline tests for approval subsets,
unsupported/denied/cancelled requests, exact wire signatures, early responses,
owner and session replacement, stale callbacks, changed-binding races, token
lifetime, desktop-entry ownership and final-preference drain. Real Gio parses and
launches a harmless generated entry with quoted and special-character paths.

`tests/test_platform_shortcuts_dbus.py` runs a synthetic portal on a new private
D-Bus session. It never reuses the live desktop bus. The recovery executor rejects
that bus socket with EPERM, so this test is explicitly skipped here. Its eventual
pass would verify protocol behavior, not native GNOME permission dialogs or keys.
Physical shortcuts with Chrome focused, real permission UI, desktop conflicts,
restart/reconnect and long-session behavior still require the HP desktop test.
Historical test results from the lost unpublished tree are not recovery evidence.

For the HP check, approve the displayed keys, focus Chrome and verify scrolling,
hide/show/toggle, pause/resume and stop. Then test one changed binding, a partial
grant or conflict, cancellation, Disconnect, Quit and an ordinary restart. Confirm
that cancelled registration does not create a new dialog at the next launch and
that stopped Refresh opens the normal chooser and consent.

### macOS

Swift exposes the original twelve actions through an `NSMenu` **Shortcuts** menu
and one `NSEvent.addGlobalMonitorForEvents(matching: .keyDown)` monitor. The seven
Linux-only actions and arrow-key bindings are not implemented there. Accessibility
permission may be needed for the global monitor, which observes rather than
consumes events. Physical out-of-focus verification remains platform-specific;
the Linux UI checks do not establish macOS behavior.
