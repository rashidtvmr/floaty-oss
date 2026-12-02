"""Bounded local diagnostic journal for the desktop shell.

Records metadata only: event names, session/request IDs, source, HTTP status
and fixed reason codes. Captured screen text, questions, prompts, answers,
provider URLs, credentials, images, audio and raw provider/UI messages are
never written. Writes are best-effort so a full disk or read-only home cannot
break the UI.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

SCHEMA = 1
MAX_FILE_BYTES = 512 * 1024
MAX_BACKUPS = 2
MAX_FIELD_CHARS = 64
FILE_NAME = "ui-diagnostics.jsonl"
_ALLOWED_FIELDS = {
    "source", "request_id", "status", "reason", "plan", "outcome",
    "allow_ocr", "force_ocr", "fixed_window", "portal", "keep_frames",
    "region_ocr", "a11y_mode", "count",
}
_DISABLED = {"0", "false", "off", "no"}


def utc_timestamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def diagnostics_enabled():
    return os.environ.get("SOCKET_STREAM_DIAGNOSTICS", "").strip().lower() not in _DISABLED


def default_directory():
    override = os.environ.get("SOCKET_STREAM_DIAGNOSTIC_DIR")
    if override:
        return Path(override)
    home = Path.home()
    if sys_platform() == "darwin":
        return home / "Library/Logs/SocketStream"
    state = Path(os.environ.get("XDG_STATE_HOME", home / ".local/state"))
    return state / "socket-stream/logs"


def sys_platform():
    import sys

    return sys.platform


def sanitize_token(value):
    """Reduce any value to a short identifier token."""
    if not isinstance(value, str):
        return ""
    kept = "".join(
        character for character in value
        if character.isascii() and (character.isalnum() or character in "-_.")
    )
    return kept[:MAX_FIELD_CHARS]


def http_status(message):
    text = (message or "").lower()
    marker = text.find("http ")
    if marker < 0:
        return None
    digits = ""
    for character in text[marker + 5:].lstrip():
        if not character.isdigit() or len(digits) == 3:
            break
        digits += character
    try:
        code = int(digits)
    except ValueError:
        return None
    return code if 100 <= code <= 599 else None


def _provider_failure_code(text):
    """Split provider failures into the outcome families a session can see.

    Mirrors `provider_failure_code` in the Rust diagnostics module. Refusal
    wording is checked first so a blocked answer is never reported as
    transport or parsing trouble; anything unrecognised returns None and keeps
    the generic provider_error code, so a new message is never silently
    reported as a refusal.
    """
    if any(marker in text for marker in (
            "blocked by the provider", "content filter", "content_filter",
            "model refused", "refused to answer", "declined to answer")):
        return "provider_refusal"
    if any(marker in text for marker in (
            "cannot reach", "connection", "transport", "interrupted",
            "redirect", "http client")):
        # Timeouts keep the pre-existing shared `timeout` code.
        return "provider_network"
    if any(marker in text for marker in (
            "valid json", "invalid model response", "invalid stream",
            "invalid chat-completions", "inference error",
            "unsupported completion reason", "tool call")):
        return "provider_parse"
    if any(marker in text for marker in (
            "missing response content", "empty response",
            "empty provider answer", "output limit", "exceeds size limit",
            "oversized", "ended before completion")):
        return "provider_extraction"
    return None


def _is_provider_message(source, text):
    """Provider failures are recognised from the source or the fixed
    `provider error:` prefix every Rust AiError::Provider message carries."""
    return source == "provider" or "provider error:" in text


def _canonical_reason(text):
    """Fixed `ui_message` texts from the Rust engine classify back to the
    reason they were derived from, whatever the event's source label is.
    Mirrors `canonical_reason` in socket_stream_core/src/diagnostics.rs."""
    prefixes = (
        ("provider authentication failed", "provider_auth"),
        ("provider rate limit", "provider_rate_limit"),
        ("provider unavailable", "provider_unavailable"),
        ("provider unreachable", "provider_network"),
        ("request timed out", "timeout"),
        ("provider declined", "provider_refusal"),
        ("provider returned an invalid response", "provider_parse"),
        ("the answer could not be extracted", "provider_extraction"),
        ("provider request failed (http", "provider_http"),
        ("provider request failed.", "provider_error"),
    )
    for prefix, reason in prefixes:
        if text.startswith(prefix):
            return reason
    return None


def classify_error(message="", source=""):
    """Return a fixed reason code and optional HTTP status; never the message."""
    text = (message or "").lower()
    status = http_status(text)
    if status in (401, 403):
        return "provider_auth", status
    if status == 429:
        return "provider_rate_limit", status
    if status is not None and 500 <= status <= 599:
        return "provider_unavailable", status
    if status is not None:
        return "provider_http", status
    code = _canonical_reason(text)
    if code is not None:
        return code, None
    if _is_provider_message(source, text):
        code = _provider_failure_code(text)
        if code is not None:
            return code, None
    if any(word in text for word in ("authentication", "unauthorized", "signed out", "login")):
        return "provider_auth", None
    if any(word in text for word in ("rate limit", "quota", "credits")):
        return "provider_rate_limit", None
    if any(word in text for word in ("permission", "denied")):
        return "capture_permission", None
    if any(word in text for word in ("accessibility", "at-spi")):
        return "accessibility_unavailable", None
    if any(word in text for word in ("ocr", "tesseract")):
        return "ocr_unavailable", None
    if any(word in text for word in ("timeout", "timed out")):
        return "timeout", None
    return {
        "provider": "provider_error",
        "ocr": "ocr_unavailable",
        "accessibility": "accessibility_unavailable",
        "capture": "capture_error",
        "ui": "ui_error",
    }.get(source, "app_error"), None


class DiagnosticJournal:
    """Append-only JSONL journal with bounded size and private permissions."""

    def __init__(self, session_id="ui", directory=None, max_bytes=MAX_FILE_BYTES):
        self.session_id = sanitize_token(session_id) or "ui"
        self.directory = Path(directory) if directory is not None else default_directory()
        self.max_bytes = max(256, int(max_bytes))
        self.enabled = directory is not None or diagnostics_enabled()

    @property
    def path(self):
        return self.directory / FILE_NAME

    def set_session(self, session_id):
        token = sanitize_token(session_id)
        if token:
            self.session_id = token

    def record(self, event, source="", request_id="", status=None, reason="", fields=None):
        if not self.enabled:
            return False
        event = sanitize_token(event)
        if not event:
            return False
        record = {
            "schema": SCHEMA,
            "timestamp": utc_timestamp(),
            "session_id": self.session_id,
            "process": "ui",
            "event": event,
        }
        values = {"source": source, "request_id": request_id, "status": status,
                  "reason": reason}
        if fields:
            values.update(fields)
        for key, value in values.items():
            if key not in _ALLOWED_FIELDS or value in (None, ""):
                continue
            if isinstance(value, bool):
                record[key] = value
            elif isinstance(value, int) and not isinstance(value, bool):
                record[key] = value
            else:
                token = sanitize_token(str(value))
                if token:
                    record[key] = token
        line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self._append(line)
        except OSError:
            return False
        return True

    def record_error(self, message="", source="ui", request_id="", status=None):
        reason, detected = classify_error(message, source)
        return self.record(
            "ui_error", source=source, request_id=request_id,
            status=status if status is not None else detected, reason=reason,
        )

    def _append(self, line):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        path = self.path
        try:
            if path.stat().st_size >= self.max_bytes:
                self._rotate()
        except OSError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags, 0o600)
        try:
            try:
                os.fchmod(descriptor, 0o600)
            except OSError:
                pass
            os.write(descriptor, line[:2048])
        finally:
            os.close(descriptor)

    def _rotate(self):
        for index in range(MAX_BACKUPS, 0, -1):
            source = self.path if index == 1 else self.path.with_name(
                f"{FILE_NAME}.{index - 1}")
            target = self.path.with_name(f"{FILE_NAME}.{index}")
            try:
                if target.exists():
                    target.unlink()
                if source.exists():
                    source.rename(target)
            except OSError:
                continue
