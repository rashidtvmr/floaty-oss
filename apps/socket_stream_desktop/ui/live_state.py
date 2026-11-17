"""Pure state machine for the visible, consent-based live-practice panel.

This module does no capture or inference. JSONL replay tests use it without GTK.
"""
import re
import sys
import time
from pathlib import Path

# Sibling modules are imported by name; tests and the acceptance contract load
# this file by path, so make its own directory importable first (matching
# floating_overlay.py and linux-gtk.py).
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from conversation_model import parse_batch  # noqa: E402
from answer_format import answer_parts  # noqa: E402

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
HISTORY_LIMIT = 24
_TYPES = {
    "session_started", "question_detected", "answer_started", "answer_delta",
    "answer_completed", "api_request", "api_response", "transcript_updated",
    "session_paused", "session_resumed", "error", "session_stopped",
    "screen_read", "token_usage", "speech_status", "ai_input", "answer_cancelled",
    "recognized_question",
    "conversation_processing", "conversation_batch", "conversation_failed", "conversation_cancelled",
}


def clean(value, limit):
    return _CONTROL.sub("", _ANSI.sub("", value))[:limit] if isinstance(value, str) else ""


class LiveState:
    """Latest-request inference with an independently pinned presentation.

    ``snapshot`` remains the live-engine contract. ``display_snapshot`` and
    ``history`` are the bounded, in-memory reading view; pinning never changes
    which request may accept tokens or starts any capture/inference work.
    """

    def __init__(self):
        self._view = dict(
            status="idle", session_id="", request_id="", question="",
            question_display="", answer="", source="", error="",
            api_request="", api_response="", transcript="", screen="",
            stage="idle", error_kind="unknown", elapsed=0.0,
            token_usage="Cache usage not reported",
            recognized_question="",
        )
        self._seq = -1
        self._history = []
        self._pinned_id = ""
        self._closed = False
        self._request_open = False
        self._request_started = None
        self._last_progress = None
        self._api_status = None
        self._speech_status = "No speech received yet"
        self._ai_input = ""
        self._screen_notice = ""
        self._batch_id = ""
        self._conversation_mode = False

    def flow_text(self):
        """Single-line, in-memory preview; never a diagnostic log."""
        def line(value, limit):
            value = " ".join(value.split())
            return value[:limit] + ("…" if len(value) > limit else "")
        heard = line(self._view["transcript"][-500:], 180) or "no speech yet"
        sent = line(self._ai_input or self._view["question"], 240) or "nothing sent"
        state = self.progress_text()
        if self._screen_notice:
            state += " · " + self._screen_notice
        if self._view["stage"] in ("listening", "reading", "complete"):
            state += " · " + self._speech_status
        return f"{state}  ·  Heard: {heard}  →  AI input: {sent}"

    def snapshot(self):
        return self._view.copy()

    def startup(self):
        if self._view["status"] == "idle" and not self._closed:
            self._view["stage"] = "starting"

    def history(self):
        return [item.copy() for item in self._history]

    def display_snapshot(self):
        view = self.snapshot()
        view.update(session_status=view["status"], live_error=view["error"],
                    latest_request_id=view["request_id"], pinned=False, newer_count=0)
        selected = self._pinned_id or view["request_id"]
        for index, item in enumerate(self._history):
            if item["request_id"] == selected:
                view.update(item)
                view.update(pinned=bool(self._pinned_id), newer_count=len(self._history) - index - 1)
                break
        return view

    def pin(self, request_id=None):
        request_id = self._view["request_id"] if request_id is None else request_id
        if request_id == self._pinned_id or not any(
                item["request_id"] == request_id for item in self._history):
            return False
        self._pinned_id = request_id
        return True

    def follow_latest(self):
        changed = bool(self._pinned_id)
        self._pinned_id = ""
        return changed

    def toggle_pin(self):
        return self.follow_latest() if self._pinned_id else self.pin()

    def step_question(self, direction):
        """Review an adjacent pair and hold it until Follow latest is chosen."""
        if direction not in (-1, 1) or not self._history:
            return False
        current = self._pinned_id or self._view["request_id"]
        index = next((i for i, item in enumerate(self._history)
                      if item["request_id"] == current), len(self._history) - 1)
        target = max(0, min(len(self._history) - 1, index + direction))
        return target != index and self.pin(self._history[target]["request_id"])

    def stop(self):
        """Close the event gate immediately, including queued GUI callbacks."""
        if self._closed:
            return False
        self._closed = True
        self._request_open = False
        self._view["status"] = "stopped"
        self._view["stage"] = "stopped"
        self._request_started = None
        self._remember("session_stopped")
        return True

    def tick(self, now):
        """Update request-scoped elapsed time from a monotonic clock value."""
        if self._request_started is None or self._view["status"] != "thinking":
            return False
        self._view["elapsed"] = max(0.0, float(now) - self._request_started)
        return True

    def progress_text(self):
        stage = self._view["stage"]
        label = {"idle": "Ready · select sources and Start", "starting": "Starting selected sources",
                 "listening": "Listening · waiting for a question", "reading": "Reading screen",
                 "sending": "Sending question to AI", "waiting": "Waiting for AI first token",
                 "streaming": "Receiving AI answer", "complete": "Answer complete",
                 "cancelled": "Answer cancelled · waiting for next question",
                 "paused": "Paused · no capture", "stopped": "Stopped",
                 "error": "Needs attention"}.get(stage, "Waiting for activity")
        if self._view["status"] == "thinking":
            label += f" · {self._view['elapsed']:.0f}s"
        if self._api_status is not None:
            label += f" · HTTP {self._api_status}"
        return label

    def diagnostic_text(self):
        # Counts/stages only: do not expose raw prompts, screen text or keys.
        return (self.progress_text() + "\nSource: " + (self._view["source"] or "not started")
                + "\nError category: " + self._view["error_kind"]
                + "\n" + (self._view["error"] or "No error reported. Silence is not proof of an API failure.")
                + "\n" + self._view["token_usage"])

    def _error_stage(self, event):
        text = clean(event.get("message"), 500).lower()
        code = self._api_status
        reported = re.search(r"http\s+([1-5][0-9]{2})\b", text)
        if code is None and reported:
            code = self._api_status = int(reported.group(1))
        if code in (401, 403):
            category = "provider authentication/access"
        elif code == 429:
            category = "provider quota/rate limit"
        elif code is not None and 500 <= code <= 599:
            category = "provider unavailable"
        elif "http " in text or event.get("source") == "provider":
            category = "provider request"
        elif any(word in text for word in ("permission", "accessibility", "capture", "device", "audio", "ocr")):
            category = "capture/permission"
        else:
            category = "app or backend (cause not confirmed)"
        self._view.update(stage="error", error_kind=category)
        self._request_started = None

    def apply(self, event, now=None):
        if self._closed:
            return False
        # A request ID is immutable for its entire session, including a pinned
        # pair. Reusing an older ID must not replace its retained answer.
        if (isinstance(event, dict) and event.get("type") == "question_detected"
                and any(item["request_id"] == event.get("request_id")
                        for item in self._history)):
            return False
        changed = self._apply(event, now)
        if changed:
            # While a conversation batch is grouping, the visible request_id is
            # the previously answered pair, not the batch. Recording transient
            # events (transcript/speech/usage) would rewrite that retained
            # answer's status to "thinking" and hide it as still answering.
            if not event['type'].startswith('conversation_') and not self._batch_id:
                self._remember(event["type"])
        return changed

    def _remember(self, kind):
        if kind == "session_started":
            self._history.clear()
            self._pinned_id = ""
            return
        rid = self._view["request_id"]
        if not rid:
            return
        entry = next((item for item in self._history if item["request_id"] == rid), None)
        if entry is None:
            for item in self._history:
                if item["status"] in ("thinking", "paused"):
                    item["status"] = "interrupted"
            entry = {}
            self._history.append(entry)
        previous_status = entry.get("status", "thinking")
        for name in ("session_id", "request_id", "question", "question_display",
                     "answer", "source", "error", "token_usage"):
            entry[name] = self._view[name]
        status = self._view["status"]
        if status == "stopped":
            status = previous_status if previous_status in ("ready", "error") else "interrupted"
        elif status == "paused":
            status = previous_status if previous_status in ("ready", "error") else "paused"
        elif status == "observing":
            status = previous_status if previous_status != "paused" else "interrupted"
        if kind == "answer_cancelled":
            status = "interrupted"
        entry["status"] = status
        while len(self._history) > (96 if self._conversation_mode else HISTORY_LIMIT):
            index = next(i for i, item in enumerate(self._history)
                         if item["request_id"] not in (self._pinned_id, rid))
            del self._history[index]

    def _apply(self, event, now=None):
        now = time.monotonic() if now is None else now
        if not isinstance(event, dict) or event.get("schema") != 1 or event.get("type") not in _TYPES:
            return False
        sequence = event.get("sequence")
        sid = event.get("session_id")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence <= self._seq:
            return False
        if not isinstance(sid, str) or not 0 < len(sid) <= 128:
            return False
        kind = event["type"]
        if kind == "session_started":
            if self._view["status"] not in ("idle", "stopped"):
                return False
            self._seq = sequence
            self._request_open = False
            self._request_started = None
            self._api_status = None
            self._speech_status = "No speech received yet"
            self._ai_input = ""
            self._screen_notice = ""
            self._batch_id = ""
            self._conversation_mode = False
            source = event.get("source")
            self._view.update(
                status="observing", session_id=sid, request_id="",
                question="", question_display="", answer="",
                source=source if source in ("microphone", "playback") else "", error="",
                api_request="", api_response="", transcript="", screen="",
                recognized_question="",
                token_usage="Cache usage not reported",
                stage="listening" if source in ("microphone", "playback") else "reading",
                error_kind="unknown", elapsed=0.0,
            )
            return True
        if kind == "error" and self._view["status"] == "idle":
            source = event.get("source")
            self._seq = sequence
            self._view.update(
                status="error", session_id=sid,
                source=source if source in ("system", "provider", "accessibility", "ocr") else "system",
                error=clean(event.get("message"), 500),
            )
            self._error_stage(event)
            return True
        if sid != self._view["session_id"] or self._view["status"] in ("idle", "stopped"):
            return False
        self._seq = sequence
        if kind == "session_stopped":
            self._batch_id = ""
            self._request_open = False
            self._view["status"] = "stopped"
            self._view["stage"] = "stopped"
            self._request_started = None
            return True
        if kind == "session_paused":
            self._batch_id = ""
            if self._view["status"] == "paused":
                return False
            self._view["status"] = "paused"
            self._view["stage"] = "paused"
            self._request_started = None
            self._request_open = False
            return True
        if kind == "session_resumed":
            if self._view["status"] != "paused":
                return False
            self._view["status"] = "observing"
            self._view["error"] = ""
            self._view["stage"] = "listening" if self._view["source"] in ("microphone", "playback") else "reading"
            return True
        if self._view["status"] == "paused":
            return False
        if kind.startswith('conversation_'):
            rid = event.get('request_id')
            if not isinstance(rid, str) or not 0 < len(rid) <= 128:
                return False
            if kind == 'conversation_processing':
                self._conversation_mode = True
                self._batch_id = rid
                self._view.update(status='thinking', stage='waiting', error='')
                self._request_started = now
                self._speech_status = 'Grouping conversation · earlier answers stay visible'
                return True
            if rid != self._batch_id:
                return False
            if kind in ('conversation_failed', 'conversation_cancelled'):
                self._batch_id = ''
                self._request_started = None
                self._view.update(status='observing', stage='listening', error=clean(event.get('text'), 500) if kind == 'conversation_failed' else '')
                return True
            try:
                batch = parse_batch(event.get('text'))
            except (ValueError, TypeError):
                self._batch_id = ''
                self._view.update(status='observing', stage='listening', error='Invalid conversation response; earlier answers retained. No automatic retry.')
                self._request_started = None
                return True
            if batch['kind'] == 'clarification' and any(not any(old['request_id'] == q['id'] for old in self._history) for q in batch['questions']):
                self._batch_id = ''
                self._view.update(status='observing', stage='listening', error='Unknown clarification target; earlier answers retained.')
                return True
            source = event.get('source')
            if source not in ('screen', 'accessibility', 'ocr', 'microphone', 'playback', 'file', 'manual'):
                source = 'playback'
            for q in batch['questions']:
                entry = next((old for old in self._history if old['request_id'] == q['id']), None)
                if entry is None:
                    entry = {}; self._history.append(entry)
                entry.update(session_id=sid, request_id=q['id'], question=clean(q['question'], 2000), question_display=clean(q['question'], 2000),
                             answer=clean(q['answer'], 12000), source=source, error='', status='ready', token_usage='Cache usage not reported')
                self._view.update({key: entry[key] for key in ('request_id','question','question_display','answer','source','error','token_usage')})
            while len(self._history) > 96:
                index = next(i for i, old in enumerate(self._history) if old['request_id'] != self._pinned_id)
                del self._history[index]
            self._batch_id = ''
            self._request_open = False
            self._request_started = None
            self._view.update(status='ready' if batch['questions'] else 'observing', stage='complete' if batch['questions'] else 'listening', error='')
            self._speech_status = 'Listening for a complete question' if not batch['questions'] else f"{len(batch['questions'])} question(s) organized"
            return True
        if kind == "error":
            rid = event.get("request_id")
            if rid is not None and (rid != self._view["request_id"] or not self._request_open):
                return False
            self._request_open = False
            self._view["status"] = "error"
            self._view["error"] = clean(event.get("message"), 500)
            self._error_stage(event)
            return True

        if kind == "transcript_updated":
            self._view["transcript"] = clean(event.get("text"), 24000)
            return True

        if kind == "recognized_question":
            self._view["recognized_question"] = clean(event.get("text"), 2000).strip()
            return True

        if kind == "speech_status":
            self._speech_status = clean(event.get("text"), 240)
            return True

        if kind == "screen_read":
            self._view["screen"] = clean(event.get("text"), 12000)
            if event.get("status") == "ok":
                self._view["recognized_question"] = clean(event.get("text"), 2000).strip()
            self._screen_notice = ("Screen unavailable: " + " ".join(self._view["screen"].split())[:180]
                                   if event.get("status") == "unavailable" else "")
            return True

        rid = event.get("request_id")
        if not isinstance(rid, str) or not 0 < len(rid) <= 128:
            return False
        if kind == "question_detected":
            question = clean(event.get("text"), 12000).strip()
            if not question or rid == self._view["request_id"]:
                return False
            display = clean(event.get("display"), 12000).strip()
            source = event.get("source")
            if source not in ("screen", "accessibility", "ocr", "microphone", "playback", "file", "manual"):
                source = "screen"
            self._view.update(
                status="thinking", request_id=rid, question=question,
                question_display=display or question,
                answer="", source=source, error="",
                api_request="", api_response="",
                token_usage="Cache usage not reported",
                stage="sending", error_kind="unknown", elapsed=0.0,
            )
            self._request_started = now
            self._last_progress = now
            self._api_status = None
            self._ai_input = ""
            self._request_open = True
            return True
        if rid != self._view["request_id"]:
            return False
        if kind == "answer_cancelled":
            if not self._request_open:
                return False
            self._request_open = False
            self._request_started = None
            self._view.update(status="observing", stage="cancelled")
            return True
        if kind == "ai_input":
            if not self._request_open:
                return False
            self._ai_input = clean(event.get("text"), 12000)
            return True
        if kind == "token_usage":
            self._view["token_usage"] = clean(event.get("text"), 200)
            return True
        if kind in ("answer_started", "answer_delta", "answer_completed") and not self._request_open:
            return False
        if kind == "answer_started":
            if self._view["status"] == "thinking":
                changed = self._view["stage"] != "waiting"
                self._view["stage"] = "waiting"
                return changed
            self._view["status"] = "thinking"
            return True
        if kind == "answer_delta":
            if self._view["status"] == "ready":
                return False
            room = 64000 - len(self._view["answer"])
            addition = clean(event.get("text"), max(room, 0))
            if not addition:
                return False
            self._view["answer"] += addition
            self._view["status"] = "thinking"
            self._view["stage"] = "streaming"
            self._last_progress = now
            return True
        if kind == "answer_completed":
            self._request_open = False
            self._view["status"] = "ready"
            self._view["stage"] = "complete"
            self._request_started = None
            if answer_parts(self._view['answer'])[1].strip().lower() == 'no question detected.':
                self._history = [old for old in self._history if old['request_id'] != rid]
                previous = next((old for old in reversed(self._history) if old['status'] == 'ready'), None)
                for key in ('request_id', 'question', 'question_display', 'answer', 'source', 'error'):
                    self._view[key] = previous.get(key, '') if previous else ''
                self._view.update(status='observing', stage='listening')
                self._speech_status = 'Listening · no new question detected'
            return True
        if kind == "api_request":
            url = clean(event.get("url"), 500)
            model = clean(event.get("model"), 200)
            prompt = clean(event.get("prompt"), 4000)
            self._view["api_request"] = f"POST {url}\nmodel: {model}\n\n{prompt}"
            if self._request_open and not self._view["answer"]:
                self._view["stage"] = "waiting"
            return True
        if kind == "api_response":
            status = event.get("status")
            if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
                self._api_status = status
            status = f"HTTP {status}" if isinstance(status, int) and not isinstance(status, bool) else "local"
            text = clean(event.get("text"), 4000)
            self._view["api_response"] = f"{status}\n\n{text}"
            return True
        return False
