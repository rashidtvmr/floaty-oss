# SocketStream shortcuts

**Ticket:** `HOTKEYS-008` · **Contract:** [A11Y-TREE-SHORTCUTS.md](A11Y-TREE-SHORTCUTS.md), section 3

Linux GTK implements **twenty-two editable in-app actions**. They work from the
control window and from the answer panel once it holds keyboard focus. macOS
retains twelve Swift actions. See [UI verification](READABLE-ANSWER-UI.md) for
the exact tested scope.

**Ctrl+Alt+PageUp** (`scroll_answer_up`) and **Ctrl+Alt+PageDown**
(`scroll_answer_down`) scroll the Linux answer by a readable page: 80% of the
visible page, at least 40 px, clamped at the first and last page so neither
direction can overscroll. **Ctrl+Alt+Home** (`scroll_answer_top`) and
**Ctrl+Alt+End** (`scroll_answer_bottom`) jump to the real first and last
readable line. **Ctrl+Alt+C** (`capture_screen`) is the existing **Capture**
button: it reads the screen once under the same consent prompt and starts no
session. `copy_answer` moved to **Ctrl+Alt+Shift+C**.

All of these can be rebound in Keyboard shortcuts. Scrolling never changes the
selected question. Mouse wheel/trackpad scrolling works over the answer even
with cursor blending on. Out-of-focus use requires user-managed desktop shortcut
bindings or a compositor/portal global binding; this build registers only in-app
accelerators. Native macOS does not yet implement the scroll or capture actions.

## Actions and defaults

| Action | Default | Linux behavior | UI equivalent |
|---|---|---|---|
| `start` | `Ctrl+Alt+S` | Start authorized screen observation | **Start observation** |
| `stop` | `Ctrl+Alt+X` | Stop capture and inference | **Stop** |
| `pause_resume` | `Ctrl+Alt+P` | Pause/resume a live session | **Pause / Resume** |
| `toggle_overlay` | `Ctrl+Alt+O` | Show the panel (legacy show-only behavior) | **Open answer panel** |
| `show_overlay` | `Ctrl+Alt+Shift+O` | Show the answer panel | **Open answer panel** |
| `hide_overlay` | `Ctrl+Alt+H` | Remind the user to close the panel explicitly | **Close panel** icon performs the close |
| `copy_answer` | `Ctrl+Alt+Shift+C` | Copy the displayed answer, including Markdown | **Copy answer** icon |
| `compact_toggle` | `Ctrl+Alt+M` | Toggle the compact reading layout | **Compact layout** icon |
| `toggle_stealth` | `Ctrl+Alt+K` | Toggle keep-above/taskbar window hints; capture rules are separate | **Capture sources → Stealth overlay** |
| `open_settings` | `Ctrl+Alt+Comma` | Open Appearance | **Appearance** / panel settings icon |
| `refresh_question` | `Ctrl+Alt+R` | Report the current session; does not force capture | **Tools & diagnostics → Session status** |
| `quit` | `Ctrl+Alt+Q` | Stop owned processes and exit | **Quit SocketStream** in the sidebar |
| `listen_audio` | `Ctrl+Alt+A` | Open source/authorization selection for English Moonshine | **Listen to audio** |
| `pin_question` | `Ctrl+Alt+B` | Pin/unpin the displayed question and answer | **Pin question** |
| `previous_question` | `Ctrl+Alt+Left` | Pin the preceding retained pair | Select an earlier history row |
| `next_question` | `Ctrl+Alt+Right` | Pin the next retained pair | Select a later history row |
| `follow_latest` | `Ctrl+Alt+L` | Unpin and follow the newest question | **Follow latest** / **N new · Latest** |
| `scroll_answer_up` | `Ctrl+Alt+PageUp` | Scroll one readable page up | Scroll the answer |
| `scroll_answer_down` | `Ctrl+Alt+PageDown` | Scroll one readable page down | Scroll the answer |
| `scroll_answer_top` | `Ctrl+Alt+Home` | Jump to the first readable line | Scroll the answer |
| `scroll_answer_bottom` | `Ctrl+Alt+End` | Jump to the last readable line | Scroll the answer |

The ten Linux-only actions are `capture_screen`, `listen_audio`, `pin_question`,
`previous_question`, `next_question`, `follow_latest`, and the four scroll
actions. The scroll defaults
avoid `Ctrl+Alt+Up`/`Ctrl+Alt+Down`: GNOME's workspace switching owns those (and
`Ctrl+Alt+Left`/`Ctrl+Alt+Right`) and consumes them before an application sees
the key, whether or not SocketStream is focused. On macOS,
`open_settings` keeps its provider-settings behavior. On Linux, configure a
provider through **Session → AI provider → Configure**.

### Visibility and session lifetime

- **Minimize app** minimizes the workspace while the panel and session continue.
- Closing the main workspace keeps the session in the background.
- **Close panel** hides the panel without stopping inference. **Open answer panel**
  restores it. Focus changes and detected screen sharing never hide it.
- **Close panel** is remembered: a new answer, a later Start or a standalone Ask
  keeps the panel closed. Only **Open answer panel** or a show shortcut clears
  that Close.
- Linux overlay shortcuts retain show-only/reminder behavior; they do not close
  the panel. On other platforms, `hide_overlay` can be an explicit hide action.
- **Quit SocketStream** stops owned processes and exits.
- `refresh_question` reports state; the observation process decides when to read
  the next question on its configured interval.

Capture behavior is documented separately in
[GNOME-CAPTURE-EXCLUSION.md](GNOME-CAPTURE-EXCLUSION.md).

## Editing shortcuts

Open **Shortcuts** in the Linux workspace. Type an accelerator or click its pencil
icon to record keys; Escape cancels recording. **Save shortcuts** checks duplicate
bindings, writes the full set and applies it immediately. **Reset to defaults**
changes the form; Save applies that reset. The enable switch also takes effect on
Save. Editing a shortcut field or recording keys suppresses action dispatch,
including Quit.

The shared JSON config path is resolved in this order:

1. `$SOCKET_STREAM_CONFIG`
2. `$XDG_CONFIG_HOME/socket_stream/config.json`
3. `$HOME/.config/socket_stream/config.json`
4. `./.socket_stream.json` when `HOME` is unavailable

```sh
socket_stream hotkeys init           # create defaults; refuse an existing file
socket_stream hotkeys init --force   # reset shortcuts; preserve other settings
socket_stream hotkeys list           # resolved bindings and platform notes
socket_stream hotkeys print          # registration example using resolved bindings
```

```json
{
  "shortcuts": {
    "enabled": true,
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
  `pageup`/`page_up`, `pagedown`/`page_down`, `home`, `end`, `space`, `comma`,
  `period`, `slash`, `semicolon`, `apostrophe`, `minus`, `equals`, `tab`,
  `enter`, `escape`, `backspace`. Arrow, Page and Home/End bindings are
  unsupported on Swift.
- A saved value identical to an older default (`ctrl+alt+up`/`ctrl+alt+down` for
  the scroll actions, `ctrl+alt+c` for `copy_answer`) is upgraded in memory when
  the config loads and is written by the next Save. Any other custom value is
  preserved. The config file is never rewritten silently.
- On Linux, portable Meta/Cmd/Super/Win means the physical **Super** key.
- Duplicates and invalid entries are rejected. The CLI reports malformed config;
  desktop shortcut loading falls back to defaults so the app remains usable.
- `shortcuts.enabled = false` disables accelerators, leaving buttons available.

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
all twenty-two entries and the enable toggle. Rust `Config::save()` writes all
typed fields while retaining unknown fields recursively; its binding map is also
a snapshot. `hotkeys init --force` only resets bindings and enables them.

## GNOME custom-shortcut fallback (opt-in)

The XDG GlobalShortcuts portal is the primary out-of-focus route on Wayland.
When it cannot route — no portal, denied consent, or a conflicted binding — the
workspace logs a status and offers an **opt-in fallback that uses your own GNOME
custom shortcuts**. On sessions where no portal attempt is made (X11), the
fallback is offered directly.

### Choosing the route explicitly

`SOCKET_STREAM_SHORTCUT_ROUTE` selects the route before launch (default
`portal`). Use this when the portal reports `Global shortcuts active` but the
keys demonstrably do not reach the app (observed on a real host: registration
succeeds, Chrome keeps the keys):

| Value | Behavior |
|---|---|
| `portal` (default), `xdg`, `auto` | Register with the XDG GlobalShortcuts portal; the fallback is offered only if the portal fails. |
| `gnome-custom`, `gnome`, `custom`, `fallback` | **Portal registration is disabled entirely**; only your GNOME custom shortcuts are served, even if some other component reports the portal as active. |

Set it in the actual launchers (both document the variable):

```sh
# scripts/start-linux.sh, scripts/start-linux-identified.sh
SOCKET_STREAM_SHORTCUT_ROUTE=gnome-custom ./scripts/start-linux.sh
```

For GNOME app-menu launches, put `SOCKET_STREAM_SHORTCUT_ROUTE=gnome-custom`
in `~/.config/environment.d/socketstream.conf` (or edit
`~/.local/bin/socketstream-identified-start`). Unknown values are ignored, a
warning is logged, and the default portal route is kept. The route also
respects **Shortcuts → enabled**: with shortcuts disabled the endpoint never
listens, and a rebind/unbind is applied to the served action set on Save.

### How it works

How it works:

- The app listens on a private, same-user AF_UNIX socket
  (`$XDG_RUNTIME_DIR/socketstream-gnome-shortcut.sock`, mode `0600`).
  Callers are authenticated with `SO_PEERCRED` (same uid only).
- **Enable:** GNOME Settings → Keyboard → Custom Shortcuts → Add, and use the
  exact command lines the workspace logs, one per action, for example:

  ```sh
  python3 …/ui/gnome_shortcut_fallback.py --socket $XDG_RUNTIME_DIR/socketstream-gnome-shortcut.sock capture_screen
  ```

  Each press of a desktop-defined shortcut sends exactly one command; the app
  runs it on the GTK main thread through the same dispatch entry the portal
  uses. No window is presented, so focus does not switch, and only the portal's
  five actions are accepted — never `pin_question`, capture authorization,
  session control or Quit.
- **Undo:** delete those entries in GNOME Settings → Keyboard → Custom
  Shortcuts. SocketStream never writes GNOME settings, never grabs or reads
  keys, and never overwrites your bindings; it only stops listening.
- **Mutual exclusion:** in the portal route, while the portal reports
  `Global shortcuts active` the socket is closed, so a command can never
  double-fire with a portal binding. In the `gnome-custom` route the portal is
  never registered, so double-fire is impossible there too.

### Verifying the route

Automated (headless, no host window or settings):

```sh
./scripts/verify-shortcut-route.sh   # needs broadwayd + python3-gi
```

Manual on the live desktop:

1. Launch with `SOCKET_STREAM_SHORTCUT_ROUTE=gnome-custom`; the log shows
   `GlobalShortcuts portal registration disabled` and the enable guide.
2. Confirm the workspace did **not** register a portal session (no
   `Global shortcuts active` line appears) and that
   `$XDG_RUNTIME_DIR/socketstream-gnome-shortcut.sock` exists with mode `0600`.
3. Add one custom shortcut with the logged command, press the key once while
   another window (e.g. Chrome) has focus: exactly one action runs and focus
   does not move. Set **Shortcuts → enabled** off, Save, and the endpoint
   disappears (`SocketStream only stops listening`).
4. Remove the custom shortcut to undo; the app never writes GNOME settings.

## Platform behavior

### Linux — X11

`Gtk.AccelGroup` is attached to both the **main/control window** and the
**answer panel**, so an in-app shortcut works from either focused window. The
panel is non-activating by default: it does not take keyboard focus on show, and
accepts it only after an explicit click on the prompt field or selectable
answer. Until then key events stay with the window below. Out-of-focus global
shortcuts are not registered by SocketStream.

For user-managed registration, `hotkeys print` emits an `sxhkdrc` block:

```text
ctrl + alt + s
    xdotool search --limit 1 --name '^SocketStream — [A-Za-z][A-Za-z]*$' windowactivate --sync key --clearmodifiers ctrl+alt+s
```

The anchored pattern selects one-word status titles (`Stopped`, `Active`,
`Stopping`), excluding `SocketStream — Practice Answer`. Merge the block into
your `sxhkdrc` if desired. `hotkeys print` renders the **resolved** bindings, so
a rebound scroll key is forwarded with the same key. This forwarding path
depends on desktop grabs and XKB symbol synthesis; it is not an app-owned global
binding. SocketStream installs nothing automatically.

The forwarded key is delivered to the control window, so the desktop activates
SocketStream for the key press: pressing an answer-scroll binding while another
application is foreground scrolls the panel but leaves SocketStream focused.
That path was verified with `xdotool` on an isolated X11 session (Xvfb plus
openbox) while a separate browser-titled window was foreground: the scroll moved
170.4 px and returned to 0, and a following
`xdotool windowactivate --sync "$previous"` restored the previous active window
with the new scroll position intact. GNOME/mutter itself was not exercised in
that check, and native Wayland sessions cannot use this X11 grab path.

### Linux — Wayland

Out-of-focus shortcuts need compositor settings or the
`org.freedesktop.portal.GlobalShortcuts` portal. This build registers only
in-app accelerators: Ctrl+Alt+C, the page/Home/End scroll keys and the rest work
while the control window is focused or while the panel holds keyboard focus
after an explicit click (GNOME runs the app through XWayland). The host portal is
not a promise of availability: Ubuntu GNOME currently exposes
`org.freedesktop.portal.GlobalShortcuts.CreateSession`, but a binding still needs
the user's opt-in consent in the portal dialog, so no shortcut is delivered
while Chrome is foreground until that global binding exists. There is no IPC or
CLI command that scrolls the answer.

### macOS

Swift exposes the original twelve actions through an `NSMenu` **Shortcuts** menu
and one `NSEvent.addGlobalMonitorForEvents(matching: .keyDown)` monitor. The ten
Linux-only actions (`capture_screen`, the scroll actions and the five Q&A
actions) and their keys are not implemented there. Accessibility
permission may be needed for the global monitor, which observes rather than
consumes events. Physical out-of-focus verification remains platform-specific;
the Linux UI checks do not establish macOS behavior.
