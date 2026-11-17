"""Strict conversation-envelope tests. No GTK, no provider, no network."""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "apps/socket_stream_desktop/ui/conversation_model.py"
spec = importlib.util.spec_from_file_location("socket_stream_conversation_model", MODULE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def envelope(kind="question", questions=None, memory="context", keep_listening=True, version=1):
    return json.dumps({
        "version": version, "kind": kind, "keep_listening": keep_listening,
        "memory": memory, "questions": questions if questions is not None else [],
    })


def question(qid="conversation-1", question="Explain closures", answer="**Lexical scope** is kept."):
    return {"id": qid, "question": question, "answer": answer}


class ParseBatchTests(unittest.TestCase):
    def test_accepts_a_complete_question_envelope(self):
        parsed = mod.parse_batch(envelope("question", [question()]))
        self.assertEqual(parsed["version"], 1)
        self.assertEqual(parsed["kind"], "question")
        self.assertTrue(parsed["keep_listening"])
        self.assertEqual(parsed["questions"][0]["id"], "conversation-1")

    def test_accepts_an_empty_non_question_batch(self):
        for kind in ("explanation", "interviewee_response", "incomplete", "chatter"):
            parsed = mod.parse_batch(envelope(kind, []))
            self.assertEqual(parsed["questions"], [])
            self.assertEqual(parsed["kind"], kind)

    def test_rejects_non_question_kind_that_carries_an_answer(self):
        for kind in ("explanation", "interviewee_response", "incomplete", "chatter"):
            with self.assertRaises(ValueError):
                mod.parse_batch(envelope(kind, [question()]))

    def test_rejects_wrong_shape_version_and_unknown_fields(self):
        self.assertRaises(ValueError, mod.parse_batch, envelope(version=2))
        self.assertRaises(ValueError, mod.parse_batch, envelope(version=True))
        unknown_kind = envelope("question", [])
        for payload in (
            json.dumps({"version": 1, "kind": "question", "keep_listening": True,
                        "memory": "", "questions": [], "extra": 1}),
            json.dumps({"version": 1, "kind": "question", "keep_listening": True,
                        "memory": "", "questions": [dict(question(), extra=1)]}),
            unknown_kind.replace('"kind": "question"', '"kind": "unknown"'),
            "[]",
            "not json",
        ):
            self.assertRaises(ValueError, mod.parse_batch, payload)

    def test_rejects_non_string_and_oversized_payloads(self):
        for payload in (None, 5, b"{}", ["x"]):
            self.assertRaises(ValueError, mod.parse_batch, payload)
        oversized = envelope("question", [question(answer="a" * 13000)])
        self.assertLessEqual(len(oversized), 64000)
        # A payload that exceeds the byte budget is refused before parsing.
        self.assertRaises(ValueError, mod.parse_batch, " " + "x" * 64000)

    def test_rejects_invalid_question_fields_and_duplicate_ids(self):
        cases = [
            [question(qid="q1")],                       # id must be conversation-N
            [question(qid="conversation-")],            # no digits
            [question(question="   ")],                 # empty question text
            [question(answer="   ")],                   # empty answer text
            [question(answer="No question detected.")],  # sentinel never an answer
            [question(qid="conversation-1"), question(qid="conversation-1")],  # duplicate id
            [question(question="q" * 2001)],
            [question(answer="a" * 12001)],
        ]
        for questions in cases:
            with self.assertRaises(ValueError):
                mod.parse_batch(envelope("question", questions))

    def test_rejects_too_many_questions_and_overlong_memory(self):
        too_many = [question(qid=f"conversation-{n}") for n in range(1, 8)]
        self.assertRaises(ValueError, mod.parse_batch, envelope("question", too_many))
        self.assertRaises(ValueError, mod.parse_batch, envelope("question", [], memory="m" * 4001))

    def test_never_interprets_html_or_control_text_as_markup(self):
        parsed = mod.parse_batch(envelope(
            "question", [question(answer="<img src=x onerror=alert(1)>ok")]))
        self.assertEqual(parsed["questions"][0]["answer"], "<img src=x onerror=alert(1)>ok")


if __name__ == "__main__":
    unittest.main()
