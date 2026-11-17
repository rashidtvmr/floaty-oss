//! Memory-only, bounded conversation batches. Model output is data, not control.
//!
//! The organizer keeps a rolling transcript, a bounded summary and a bounded
//! ledger of answered questions. It never executes model text, never writes to
//! disk and never mutates its state until a whole batch has been validated.
use serde::{Deserialize, Serialize};
use std::collections::{HashSet, VecDeque};

/// Provider prompt budget for one conversation request.
const INPUT_BUDGET: usize = 60_000;
/// Largest accepted raw model response.
const RESPONSE_BUDGET: usize = 48_000;
const MAX_QUESTIONS: usize = 6;
const MAX_LEDGER: usize = 96;
const MAX_MEMORY: usize = 4000;
const MAX_SPEECH_CHUNKS: usize = 24;
const MAX_SPEECH_BYTES: usize = 24_000;
const MAX_QUESTION_CHARS: usize = 2000;
const MAX_ANSWER_CHARS: usize = 12_000;

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Question {
    pub id: String,
    pub question: String,
    pub answer: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Batch {
    pub version: u8,
    pub kind: String,
    pub keep_listening: bool,
    pub memory: String,
    pub questions: Vec<Question>,
}

#[derive(Default)]
pub(crate) struct Conversation {
    memory: String,
    speech: VecDeque<String>,
    questions: VecDeque<Question>,
    number: u64,
    utterance: u64,
}

fn bounded(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

fn valid_kind(kind: &str) -> bool {
    matches!(
        kind,
        "question"
            | "clarification"
            | "explanation"
            | "interviewee_response"
            | "incomplete"
            | "chatter"
    )
}

impl Conversation {
    /// Build one bounded JSON request. Never returns an empty/invalid payload:
    /// when the fixed fields alone would exceed the budget it truncates them
    /// rather than falling back to `{}` (which the model would misread).
    pub fn input(&mut self, text: &str, screen: &str, role: &str, explicit: bool) -> String {
        self.utterance += 1;
        self.speech.push_back(bounded(text, 4000));
        while self.speech.len() > MAX_SPEECH_CHUNKS
            || self.speech.iter().map(String::len).sum::<usize>() > MAX_SPEECH_BYTES
        {
            self.speech.pop_front();
        }
        let mut recent: Vec<serde_json::Value> = self
            .questions
            .iter()
            .rev()
            .take(12)
            .rev()
            .map(|q| {
                serde_json::json!({
                    "id": q.id,
                    "question": bounded(&q.question, 500),
                    "answer": bounded(&q.answer, 1200),
                })
            })
            .collect();
        let mut speech: Vec<String> = self.speech.iter().cloned().collect();
        let mut new_utterance = bounded(text, 4000);
        let mut memory = bounded(&self.memory, MAX_MEMORY);
        let mut screen_context = bounded(screen, 2000);
        loop {
            let payload = serde_json::json!({
                "version": 1,
                "utterance": self.utterance,
                "source_role": role,
                "explicit_request": explicit,
                "new_utterance": new_utterance,
                "recent_transcript": speech,
                "conversation_memory": memory,
                "previous_questions": recent,
                "screen_context": screen_context,
                "context_policy": "Bounded rolling transcript and summary; older raw turns may be absent.",
            })
            .to_string();
            if payload.len() <= INPUT_BUDGET {
                return payload;
            }
            // Drop the oldest optional context first, then shrink the fixed
            // string fields. Worst-case JSON escaping is six bytes per char, so
            // the fixed fields alone can exceed the budget until halved.
            if !recent.is_empty() {
                recent.remove(0);
            } else if !speech.is_empty() {
                speech.remove(0);
            } else if new_utterance.chars().count() > 256 {
                new_utterance = bounded(&new_utterance, new_utterance.chars().count() / 2);
            } else if memory.chars().count() > 256 {
                memory = bounded(&memory, memory.chars().count() / 2);
            } else if screen_context.chars().count() > 256 {
                screen_context = bounded(&screen_context, screen_context.chars().count() / 2);
            } else {
                // Unreachable with the bounds above, but never emit invalid JSON.
                return serde_json::json!({
                    "version": 1,
                    "utterance": self.utterance,
                    "source_role": role,
                    "explicit_request": explicit,
                    "new_utterance": "",
                    "recent_transcript": [],
                    "conversation_memory": "",
                    "previous_questions": [],
                    "screen_context": "",
                    "context_policy": "Bounded context.",
                })
                .to_string();
            }
        }
    }

    /// Validate and commit one model batch. Returns the normalized batch whose
    /// question ids are stable `conversation-N` values. On any error the
    /// organizer state (ledger, memory, counter) is left untouched.
    pub fn accept(&mut self, raw: &str) -> Result<Batch, &'static str> {
        if raw.len() > RESPONSE_BUDGET {
            return Err(
                "Conversation response exceeded its size limit; earlier answers were retained.",
            );
        }
        let batch: Batch = serde_json::from_str(raw.trim()).map_err(
            |_| "Invalid conversation JSON; earlier answers were retained. No automatic retry.",
        )?;
        if batch.version != 1
            || !valid_kind(&batch.kind)
            || batch.questions.len() > MAX_QUESTIONS
            || batch.memory.chars().count() > MAX_MEMORY
            || (!batch.questions.is_empty()
                && !matches!(batch.kind.as_str(), "question" | "clarification"))
        {
            return Err("Invalid conversation classification; earlier answers were retained.");
        }
        let mut raw_ids = HashSet::new();
        for q in &batch.questions {
            if q.id.is_empty()
                || q.id.len() > 48
                || !q.id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
                || !raw_ids.insert(q.id.clone())
                || q.question.trim().is_empty()
                || q.question.chars().count() > MAX_QUESTION_CHARS
                || q.answer.trim().is_empty()
                || q.answer.chars().count() > MAX_ANSWER_CHARS
                || q.answer
                    .trim()
                    .eq_ignore_ascii_case("No question detected.")
            {
                return Err("Invalid conversation question/answer; earlier answers were retained.");
            }
            if batch.kind == "clarification" && !self.questions.iter().any(|old| old.id == q.id) {
                return Err(
                    "Clarification referred to an unknown question; earlier answers were retained.",
                );
            }
        }
        // Stage the next ledger without touching `self`, then verify the
        // normalized ids/questions are unique before committing.
        let mut questions = self.questions.clone();
        let mut number = self.number;
        let mut accepted: Vec<Question> = Vec::with_capacity(batch.questions.len());
        for q in &batch.questions {
            let existing = questions.iter().position(|old| {
                old.id == q.id || old.question.trim().eq_ignore_ascii_case(q.question.trim())
            });
            let normalized = match existing {
                Some(index) => {
                    let mut updated = q.clone();
                    updated.id = questions[index].id.clone();
                    questions[index] = updated.clone();
                    updated
                }
                None => {
                    number += 1;
                    let mut created = q.clone();
                    created.id = format!("conversation-{number}");
                    questions.push_back(created.clone());
                    created
                }
            };
            accepted.push(normalized);
        }
        let mut seen_ids = HashSet::new();
        let mut seen_questions = HashSet::new();
        for q in &accepted {
            if !seen_ids.insert(q.id.clone())
                || !seen_questions.insert(q.question.trim().to_ascii_lowercase())
            {
                return Err("Duplicate conversation question; earlier answers were retained.");
            }
        }
        while questions.len() > MAX_LEDGER {
            questions.pop_front();
        }
        self.questions = questions;
        self.number = number;
        self.memory.clone_from(&batch.memory);
        Ok(Batch {
            questions: accepted,
            ..batch
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn batch(kind: &str, questions: serde_json::Value) -> String {
        serde_json::json!({
            "version": 1, "kind": kind, "keep_listening": false,
            "memory": "Known context", "questions": questions,
        })
        .to_string()
    }

    #[test]
    fn keeps_chatter_and_responses_out_of_answers_and_reuses_question_ids() {
        let mut c = Conversation::default();
        let q = serde_json::json!([{"id": "new-1", "question": "Explain closures", "answer": "**Lexical scope** is retained."}]);
        let first = c.accept(&batch("question", q.clone())).unwrap();
        assert_eq!(first.questions[0].id, "conversation-1");
        assert_eq!(
            c.accept(&batch("question", q)).unwrap().questions[0].id,
            "conversation-1"
        );
        assert!(
            c.accept(&batch("interviewee_response", serde_json::json!([])))
                .unwrap()
                .questions
                .is_empty()
        );
        assert_eq!(c.questions.len(), 1);
        assert!(
            c.input("And memory?", "", "practice", false)
                .contains("Explain closures")
        );
    }

    #[test]
    fn rejects_invalid_batches_atomically_and_never_executes_model_actions() {
        let mut c = Conversation::default();
        assert!(c.accept("```json\n{}\n```").is_err());
        assert!(
            c.accept(&batch(
                "chatter",
                serde_json::json!([{"id": "x", "question": "x", "answer": "bad"}])
            ))
            .is_err()
        );
        assert!(
            c.accept(&batch(
                "clarification",
                serde_json::json!([{"id": "unknown", "question": "x", "answer": "bad"}])
            ))
            .is_err()
        );
        assert!(c.questions.is_empty());
        assert!(c
            .accept(&batch("question", serde_json::json!([{"id": "new", "question": "x", "answer": "No question detected."}])))
            .is_err());
        assert!(c.memory.is_empty());
    }

    #[test]
    fn duplicate_normalized_ids_and_questions_are_rejected_without_mutation() {
        let mut c = Conversation::default();
        // Two different raw ids that normalize to the same stable id (same text).
        let duplicate_text = serde_json::json!([
            {"id": "a", "question": "Same text", "answer": "First"},
            {"id": "b", "question": "same text", "answer": "Second"},
        ]);
        assert!(c.accept(&batch("question", duplicate_text)).is_err());
        assert!(c.questions.is_empty());
        assert_eq!(c.number, 0);
        // A clarification may only refine an id that already exists.
        assert!(
            c.accept(&batch(
                "clarification",
                serde_json::json!([{"id": "conversation-9", "question": "x", "answer": "y"}])
            ))
            .is_err()
        );
        assert!(c.questions.is_empty());
    }

    #[test]
    fn memory_and_counter_only_advance_on_success() {
        let mut c = Conversation::default();
        assert!(
            c.accept(&batch(
                "question",
                serde_json::json!([{"id": "n", "question": "Q", "answer": "A"}])
            ))
            .is_ok()
        );
        assert_eq!(c.memory, "Known context");
        assert_eq!(c.number, 1);
        // A failed batch must not overwrite the retained memory or counter.
        let failed = serde_json::json!({
            "version": 1, "kind": "question", "keep_listening": false,
            "memory": "Poisoned", "questions": [{"id": "n", "question": "Q", "answer": ""}],
        })
        .to_string();
        assert!(c.accept(&failed).is_err());
        assert_eq!(c.memory, "Known context");
        assert_eq!(c.number, 1);
    }

    #[test]
    fn unicode_context_stays_under_provider_budget_and_fresh_is_empty() {
        let mut c = Conversation::default();
        for _ in 0..100 {
            let payload = c.input(&"🙂".repeat(10000), &"界".repeat(10000), "mixed", false);
            assert!(payload.len() <= INPUT_BUDGET);
            assert_ne!(payload, "{}");
            assert!(payload.starts_with('{') && payload.ends_with('}'));
        }
        assert!(c.speech.len() <= MAX_SPEECH_CHUNKS);
        assert!(Conversation::default().questions.is_empty());
    }

    #[test]
    fn clarification_refines_an_existing_question_and_keeps_its_stable_id() {
        let mut c = Conversation::default();
        let first = c
            .accept(&batch(
                "question",
                serde_json::json!([{"id": "new-1", "question": "Explain closures", "answer": "Short."}]),
            ))
            .unwrap();
        assert_eq!(first.questions[0].id, "conversation-1");
        // A clarification reuses the existing id and replaces its answer.
        let refined = c
            .accept(&batch(
                "clarification",
                serde_json::json!([{"id": "conversation-1", "question": "Explain closures", "answer": "Longer and clearer."}]),
            ))
            .unwrap();
        assert_eq!(refined.questions.len(), 1);
        assert_eq!(refined.questions[0].id, "conversation-1");
        assert_eq!(refined.questions[0].answer, "Longer and clearer.");
        assert_eq!(c.questions.len(), 1);
        assert_eq!(c.number, 1);
    }

    #[test]
    fn oversized_unknown_field_and_overlong_batches_are_rejected_atomically() {
        let mut c = Conversation::default();
        // A response above the byte budget is refused before parsing.
        assert!(c.accept(&"x".repeat(RESPONSE_BUDGET + 1)).is_err());
        // Unknown top-level and per-question fields are refused.
        let unknown_top = serde_json::json!({
            "version": 1, "kind": "question", "keep_listening": false,
            "memory": "", "questions": [], "extra": true,
        })
        .to_string();
        assert!(c.accept(&unknown_top).is_err());
        let unknown_question = serde_json::json!({
            "version": 1, "kind": "question", "keep_listening": false, "memory": "",
            "questions": [{"id": "n", "question": "Q", "answer": "A", "extra": 1}],
        })
        .to_string();
        assert!(c.accept(&unknown_question).is_err());
        // More than six questions and an overlong memory are both refused.
        let too_many: Vec<serde_json::Value> = (0..7)
            .map(|n| serde_json::json!({"id": format!("n{n}"), "question": "Q", "answer": "A"}))
            .collect();
        assert!(
            c.accept(&batch("question", serde_json::json!(too_many)))
                .is_err()
        );
        let long_memory = serde_json::json!({
            "version": 1, "kind": "question", "keep_listening": false,
            "memory": "m".repeat(MAX_MEMORY + 1), "questions": [],
        })
        .to_string();
        assert!(c.accept(&long_memory).is_err());
        assert!(c.questions.is_empty());
        assert_eq!(c.number, 0);
        assert!(c.memory.is_empty());
    }

    #[test]
    fn input_carries_previous_questions_and_memory_within_budget() {
        let mut c = Conversation::default();
        for n in 0..20 {
            c.accept(&batch(
                "question",
                serde_json::json!([{"id": format!("n{n}"), "question": format!("Question {n}"), "answer": format!("Answer {n}")}]),
            ))
            .unwrap();
        }
        let payload = c.input("Follow-up", "screen text", "practice", false);
        assert!(payload.len() <= INPUT_BUDGET);
        let value: serde_json::Value = serde_json::from_str(&payload).unwrap();
        assert_eq!(value["version"], 1);
        assert_eq!(value["explicit_request"], false);
        assert_eq!(value["new_utterance"], "Follow-up");
        assert_eq!(value["source_role"], "practice");
        assert_eq!(value["conversation_memory"], "Known context");
        // Only the most recent twelve pairs are offered as context.
        assert_eq!(value["previous_questions"].as_array().unwrap().len(), 12);
        assert!(payload.contains("Question 19"));
    }

    #[test]
    fn keep_listening_round_trips_through_accept() {
        let mut c = Conversation::default();
        let raw = serde_json::json!({
            "version": 1, "kind": "incomplete", "keep_listening": true,
            "memory": "", "questions": [],
        })
        .to_string();
        let accepted = c.accept(&raw).unwrap();
        assert!(accepted.keep_listening);
        assert!(accepted.questions.is_empty());
        assert_eq!(accepted.kind, "incomplete");
    }

    #[test]
    fn worst_case_escaping_never_returns_an_empty_payload() {
        let mut c = Conversation::default();
        // Control characters serialize to six bytes each, the worst case for
        // the fixed fields. The payload must stay valid and bounded.
        let control = "\u{1}".repeat(4000);
        for _ in 0..8 {
            let payload = c.input(&control, &control, "practice", true);
            assert!(payload.len() <= INPUT_BUDGET, "{}", payload.len());
            let value: serde_json::Value = serde_json::from_str(&payload).unwrap();
            assert_eq!(value["version"], 1);
            assert_eq!(value["explicit_request"], true);
        }
    }
}
