# Local diagnostic logs

SocketStream writes two small, metadata-only JSONL journals so a failed
practice session can be diagnosed without reproducing it or exposing the
screen/audio content.

## Location

| Platform | Directory |
| --- | --- |
| Linux | `$XDG_STATE_HOME/socket-stream/logs` (default `~/.local/state/socket-stream/logs`) |
| macOS | `~/Library/Logs/SocketStream` |
| Override | `SOCKET_STREAM_DIAGNOSTIC_DIR=/path/to/dir` |

Files:

- `engine-diagnostics.jsonl` — written by the Rust observation engine
  (`observe-live`, `ask`, `audio-live`) and shared with the screen reader.
- `ui-diagnostics.jsonl` — written by the GTK shell and floating overlay for
  UI-only failures.

The directory is created with mode `0700`; each file is created with mode
`0600` and opened with `O_NOFOLLOW` where the platform supports it. A write
failure is ignored so diagnostics never stop capture or inference.

## Rotation

The size is checked before every append, so a journal never grows past 512 KiB
plus one record (records are dropped above 2 KiB, so the overshoot is under
~2 KiB). When the check trips, the current file becomes `.1`, the previous `.1`
becomes `.2`, and `.2` is deleted. At most three files per journal (current plus
two backups) are retained.

## What is recorded

Only fixed metadata:

- `schema`, `timestamp`, `session_id`, `process`, `event`
- allowlisted fields: `source`, `request_id`, `status`, `reason`, `plan`,
  `outcome`, `allow_ocr`, `force_ocr`, `fixed_window`, `portal`, `keep_frames`,
  `region_ocr`, `a11y_mode`, `count`

Engine examples:

- lifecycle: `session_started`, `session_paused`, `session_resumed`,
  `session_stopped`
- capture policy: `capture_session_started` (`allow_ocr`, `force_ocr`,
  `fixed_window`, `portal`, `region_ocr`, `a11y_mode`)
- accessibility/OCR decisions: `capture_decision` (`plan`, `outcome`),
  `ocr_attempt`, `ocr_result`, `capture_error`
- provider outcomes: `api_request`, `api_response` (HTTP status only), and
  `error` with a fixed `reason` such as `provider_auth`,
  `provider_rate_limit`, `provider_unavailable`, `provider_refusal`,
  `provider_network`, `provider_parse`, `provider_extraction`,
  `provider_error` (unrecognised provider failure), `capture_permission`,
  `accessibility_unavailable`, `ocr_unavailable`, `timeout`
- answers: `answer_completed` with a fixed `reason` for the outcome only —
  `answered`, `refusal`, `empty` or `no_question_detected`; the answer text
  is classified in-process and never stored
- questions: `question_detected` with `source` and `request_id` only

UI examples:

- `ui_error`, `ui_invalid_event`, `ui_process_exit`
- UI-observed `session_*` lifecycle with the same `session_id`

## Error text on the live stream

`error` events on the JSONL stream carry a fixed, category-safe message
derived from the classified reason (for example `Provider unreachable. Check
the endpoint and that the provider service is running.`), never the raw
provider error: endpoint URLs, gateway path tokens, `?key=…` query parameters
and server-supplied payload text stay out of event JSON. A bounded, redacted
detail line (scheme and host only) goes to stderr for local debugging.

## What is never recorded

Captured screen text, accessibility-tree text, OCR output, questions, prompts,
answers, provider response bodies, user endpoint URLs, model names, API keys or
other credentials, images, audio, raw stderr/stdout and raw UI/provider
messages. Unknown field names and any non-token string values are dropped by
the logger itself, so a future caller cannot accidentally write content.

## Correlating a session

Every engine event carries the `practice-<nanoseconds>` session ID emitted on
the live JSONL stream. Capture decisions written by the screen reader use the
same ID. UI errors copy the active event stream's `session_id`, so:

```sh
grep '"session_id":"practice-123"' ~/.local/state/socket-stream/logs/*.jsonl
```

shows the engine and UI records for that session in one place.

## Disable or redirect

```sh
SOCKET_STREAM_DIAGNOSTICS=0 ./socket_stream observe-live ...
SOCKET_STREAM_DIAGNOSTIC_DIR=/tmp/socket-stream-logs ./socket_stream ...
```

The journals are local-only; they are never uploaded or sent to a provider.
