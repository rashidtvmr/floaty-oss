"""Regression tests for the bounded, content-free local diagnostic journal."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apps/socket_stream_desktop/ui/diagnostics.py"
spec = importlib.util.spec_from_file_location("socket_stream_diagnostics", MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class DiagnosticJournalTests(unittest.TestCase):
    def test_records_metadata_without_user_content_or_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = mod.DiagnosticJournal("practice-1", directory=directory)
            self.assertTrue(journal.record(
                "ui_error", source="provider", request_id="q1", status=503,
                reason="provider_unavailable",
                fields={"prompt": "private question", "text": "captured screen",
                        "url": "https://private.example/v1", "api_key": "sk-live",
                        "message": "raw body"},
            ))
            line = journal.path.read_text()
            self.assertIn('"session_id":"practice-1"', line)
            self.assertIn('"event":"ui_error"', line)
            self.assertIn('"status":503', line)
            for forbidden in ("private question", "captured screen", "private.example",
                              "sk-live", "raw body", '"prompt"', '"text"', '"url"'):
                self.assertNotIn(forbidden, line)

    def test_classifier_returns_fixed_codes(self):
        self.assertEqual(mod.classify_error("stream rejected (HTTP 429)", "provider"),
                         ("provider_rate_limit", 429))
        self.assertEqual(mod.classify_error("permission denied", "system"),
                         ("capture_permission", None))
        self.assertEqual(mod.classify_error("Local OCR failed", "ocr"),
                         ("ocr_unavailable", None))
        self.assertEqual(mod.classify_error("boom", "provider"),
                         ("provider_error", None))

    def test_provider_failures_split_into_outcome_families(self):
        cases = [
            ("provider error: model refused to answer", "provider_refusal"),
            ("provider error: content filter tripped", "provider_refusal"),
            ("provider error: connection reset by peer", "provider_network"),
            ("provider error: invalid chat-completions event", "provider_parse"),
            ("provider error: missing response content", "provider_extraction"),
            ("provider error: something new happened", "provider_error"),
            # Provider-shaped message routed with another source still splits.
            ("provider error: cannot reach the endpoint", "provider_network"),
        ]
        for message, reason in cases:
            self.assertEqual(mod.classify_error(message, "provider")[0], reason, message)
        # Without the provider prefix the pre-family keyword codes still win.
        self.assertEqual(mod.classify_error("cannot reach the endpoint", "system"),
                         ("app_error", None))
        # HTTP status always beats family wording.
        self.assertEqual(mod.classify_error("model refused (HTTP 503)", "provider"),
                         ("provider_unavailable", 503))

    def test_canonical_ui_messages_classify_back_to_their_reason(self):
        """Mirror of the Rust `ui_message` texts: whatever the engine shows in
        an error event, the reason code must survive classification."""
        cases = [
            ("Provider unreachable. Check the endpoint and that the provider service is running.",
             "provider_network"),
            ("Provider authentication failed. Check credentials or sign in again.",
             "provider_auth"),
            ("Provider authentication failed (HTTP 401). Check credentials or sign in again.",
             "provider_auth"),
            ("Provider rate limit reached. Retry after the limit resets.",
             "provider_rate_limit"),
            ("Provider unavailable. Retry shortly.", "provider_unavailable"),
            ("Provider unavailable (HTTP 503). Retry shortly.", "provider_unavailable"),
            ("Provider declined to answer this request.", "provider_refusal"),
            ("Provider returned an invalid response structure.", "provider_parse"),
            ("The answer could not be extracted from the provider response.",
             "provider_extraction"),
            ("Request timed out. Retry shortly.", "timeout"),
            ("Provider request failed. Check provider settings and retry.",
             "provider_error"),
            ("Provider request failed (HTTP 404).", "provider_http"),
        ]
        for message, reason in cases:
            for source in ("system", "provider", "manual"):
                self.assertEqual(mod.classify_error(message, source)[0], reason,
                                 f"{message!r} from {source}")

    def test_endpoint_query_secret_never_reaches_error_text_or_journal(self):
        raw = ("provider error: cannot reach provider at "
               "http://127.0.0.1:8081/gate-token/v1/chat/completions"
               "?key=secret123 — is it running?")
        # What the engine puts on the wire is the canonical text, which never
        # carries the endpoint.
        message = ("Provider unreachable. Check the endpoint and that the "
                   "provider service is running.")
        for secret in ("secret123", "gate-token", "127.0.0.1", "chat/completions"):
            self.assertNotIn(secret, message)
        self.assertEqual(mod.classify_error(message, "system")[0], "provider_network")
        # And whatever reaches the UI, the journal stores reason codes only.
        with tempfile.TemporaryDirectory() as directory:
            journal = mod.DiagnosticJournal("practice-secret", directory=directory)
            journal.record_error(raw, source="provider")
            line = journal.path.read_text()
            for secret in ("secret123", "gate-token", "127.0.0.1"):
                self.assertNotIn(secret, line)
            self.assertIn('"reason":"provider_network"', line)

    def test_rotation_and_private_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            nested = Path(directory) / "logs"
            journal = mod.DiagnosticJournal("practice-2", directory=nested, max_bytes=300)
            for index in range(20):
                journal.record("session_started", fields={"count": index})
            files = list(nested.iterdir())
            self.assertLessEqual(len(files), mod.MAX_BACKUPS + 1)
            self.assertIn(journal.path, files)
            self.assertEqual(os.stat(journal.path).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(nested).st_mode & 0o777, 0o700)

    def test_each_line_is_valid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = mod.DiagnosticJournal("practice-3", directory=directory)
            journal.record("session_started")
            journal.record_error("provider returned HTTP 401", source="provider")
            for line in journal.path.read_text().splitlines():
                json.loads(line)


if __name__ == "__main__":
    unittest.main()
