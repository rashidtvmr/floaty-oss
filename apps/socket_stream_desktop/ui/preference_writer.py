"""Serialize small preference snapshots without blocking the GTK main loop.

The caller supplies an atomic merge-and-save function and a main-loop dispatcher.
One worker drains the newest requested intent, including after ``close``. Closing
never joins a worker or drops a pending opt-out; the UI polls ``close_state`` and
reports a failed or timed-out save before exiting.
"""
import json
import math
import threading
import time

MAX_SNAPSHOT_BYTES = 65536


class PreferenceWriter:
    def __init__(self, write, on_saved, dispatch, *, start=None, clock=time.monotonic):
        self._write = write
        self._on_saved = on_saved
        self._dispatch = dispatch
        self._start = start or self._start_thread
        self._clock = clock
        self._lock = threading.Lock()
        self._requested = 0
        self._pending = None
        self._running = False
        self._closing = False
        self._deadline = None
        self._last_error = None
        self._delivery_error = None
        self._completion = None
        self._notification_pending = False

    @staticmethod
    def _start_thread(work):
        threading.Thread(target=work, name="preference-writer", daemon=True).start()

    def request(self, value):
        """Queue an immutable JSON snapshot; coalesce waiting writes to the latest.

        Returns false after close or when the worker could not be started. Invalid
        or oversized snapshots raise before changing the queued preference.
        """
        with self._lock:
            if self._closing:
                return False
        snapshot = json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(snapshot) > MAX_SNAPSHOT_BYTES:
            raise ValueError("Preference snapshot exceeds the size limit")
        with self._lock:
            if self._closing:
                return False
            self._requested += 1
            self._pending = (self._requested, snapshot)
            if self._running:
                return True
            self._running = True
        try:
            self._start(self._run)
        except Exception as error:
            with self._lock:
                sequence, snapshot = self._pending
                self._pending = None
                self._running = False
                message = "Could not start preference writer: " + type(error).__name__
                self._last_error = message
            self._notify(sequence, snapshot, message)
            return False
        return True

    def _run(self):
        while True:
            with self._lock:
                if self._pending is None:
                    self._running = False
                    return
                sequence, snapshot = self._pending
                self._pending = None
            error = None
            try:
                self._write(json.loads(snapshot))
            except Exception as exception:
                # Exception messages may contain paths or preference contents.
                error = "Preference write failed: " + type(exception).__name__
            with self._lock:
                self._last_error = error
            self._notify(sequence, snapshot, error)

    def _notify(self, sequence, snapshot, error):
        with self._lock:
            if sequence != self._requested:
                return
            self._completion = (sequence, snapshot, error)
            if self._notification_pending:
                return
            self._notification_pending = True
            self._delivery_error = None
        try:
            self._dispatch(self._deliver)
        except Exception as exception:
            with self._lock:
                self._notification_pending = False
                self._delivery_error = "Could not schedule save feedback: " + type(exception).__name__

    def _deliver(self):
        with self._lock:
            completion = self._completion
            self._completion = None
            self._notification_pending = False
            current = completion is not None and completion[0] == self._requested
        if current:
            _, snapshot, error = completion
            self._on_saved(json.loads(snapshot), error)
        return False

    def close(self, timeout=3.0):
        """Stop accepting requests and let existing writes drain, without a join.

        A deadline bounds how long the UI waits; it cannot cancel filesystem I/O.
        Repeated closes do not extend the deadline.
        """
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 <= timeout <= 30):
            raise ValueError("Preference close timeout must be between 0 and 30 seconds")
        with self._lock:
            if not self._closing:
                self._closing = True
                self._deadline = self._clock() + timeout

    def close_state(self):
        with self._lock:
            if not self._closing:
                return "open"
            if not self._running and self._pending is None:
                return "failed" if self._last_error or self._delivery_error else "drained"
            return "timeout" if self._clock() >= self._deadline else "draining"

    @property
    def last_error(self):
        with self._lock:
            if (self._closing and (self._running or self._pending is not None)
                    and self._clock() >= self._deadline):
                return "Preference save did not finish before the exit deadline"
            return self._last_error or self._delivery_error
