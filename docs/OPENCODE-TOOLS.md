# OpenCode test tools

The project ships a local OpenCode server plugin at
`.opencode/plugins/socketstream-test-tools/index.js`. OpenCode loads it
automatically for this repository; no global configuration edit is needed.

The plugin exposes a `socketstream` namespace with four synthetic controls:

| Tool | Permission action | What it does |
| --- | --- | --- |
| `socketstream_test_start` | `socketstream_test_start` | Starts the Linux GTK preview (`preview`) or the bundled JSONL replay (`replay`). |
| `socketstream_test_status` | Read-only; no prompt | Reports the last run, PID, running state, exit code and bounded event/log counts. |
| `socketstream_test_stop` | `socketstream_test_stop` | Terminates the exact recorded process after checking its start token. |
| `socketstream_ocr_test` | `socketstream_ocr_test` | Runs local OCR on the bundled `sample-code` image and verifies `twoSum` and `target`. |

These tools are intentionally limited to local, synthetic work:

- No screen or audio capture is exposed. The adapter never passes
  `--authorized` or a live capture/resource flag. Live capture stays behind the
  app's own explicit user consent flow.
- No provider, URL, credential, model, arbitrary command, or arbitrary path is
  accepted. `start` accepts only `preview` or `replay`; `ocr_test` accepts only
  `sample-code`.
- `replay` reads the tracked fixture
  `tests/fixtures/live_practice/events.jsonl` through `replay-events`, which
  performs no OS capture and no provider call.
- `preview` launches `scripts/start-linux.sh` with
  `SOCKET_STREAM_PREVIEW_DEMO=1`, which renders the built-in sample answer.
- Child processes receive an allowlisted environment. API keys, fallback
  profiles and provider URLs are not forwarded.
- Run metadata and bounded logs live under
  `target/socketstream-test-control/`. Logs contain only synthetic event output
  or launcher output, not captured screen or audio content.
- `stop` compares the recorded process start token (Linux `/proc`, else `ps`)
  before signalling, so a recycled PID is not stopped. It signals the private
  process group created by `start` (or the single PID when it is not the group
  leader), never a broad process pattern.

## Permissions

Mutating tools call OpenCode's `ctx.permission.assert` with the action names in
the table above and the selected mode/fixture as the resource. With no matching
rule, OpenCode asks the user, which is the safe default. A repository or user
policy can narrow or deny the controls:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "permissions": [
    { "action": "socketstream_test_start", "resource": "preview", "effect": "allow" },
    { "action": "socketstream_test_start", "resource": "replay", "effect": "allow" },
    { "action": "socketstream_test_stop", "resource": "*", "effect": "allow" },
    { "action": "socketstream_ocr_test", "resource": "sample-code", "effect": "allow" }
  ]
}
```

The adapter does not ship a permission file; it relies on the default `ask`
behavior described by OpenCode's permission documentation.

## Before using

Build the CLI once so the controls can find it:

```sh
cargo build -p socket_stream
```

`SOCKET_STREAM_CLI=/absolute/path/to/socket_stream` may point at an installed
or packaged binary. `SOCKET_STREAM_TEST_STATE_DIR` is available for isolated
test runs.

## Typical calls

```text
socketstream_test_start {"mode":"replay"}
socketstream_test_status {}
socketstream_test_stop {}
socketstream_ocr_test {"fixture":"sample-code"}
```

`preview` also works from the tool when a Linux desktop session is available.
It reports no capture and leaves all live-capture decisions to the GUI.

## Verification

```sh
python3 -m unittest tests.test_opencode_test_controls -v
python3 scripts/socketstream_test_control.py status
```

For an end-to-end discovery smoke, ask an OpenCode session in this repository
to call `socketstream_test_status` once; the tool should return a JSON status
object. `opencode plugin list` only reports configured or published plugin
packages, so it is not the discovery check for this auto-loaded project plugin.

The focused tests use a fake CLI and temporary state directory; they do not
read the screen, record audio, or call a provider.

## Limitations

- The `preview` launcher is verified on Linux. On macOS the tool reports the
  preview mode as unsupported rather than pretending to control the installed
  app bundle.
- `ocr_test` needs a local OCR backend (Tesseract on Linux, Apple Vision on
  macOS) and the built CLI.
- The adapter intentionally does not expose live accessibility, screenshot,
  audio-recording, provider, or shell controls.
