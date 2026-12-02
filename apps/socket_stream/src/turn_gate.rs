//! Source-assigned roles and conservative English turn detection, not diarization.
//! Only explicit user/source roles may label a speaker; raw transcript text may
//! never grant itself an interviewer role. All state is bounded and in-memory.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SpeechRole {
    Practice,
    Interviewer,
    Interviewee,
    Unknown,
}

impl SpeechRole {
    pub(crate) fn parse(value: &str) -> Result<Self, String> {
        match value {
            "practice" => Ok(Self::Practice),
            "interviewer" => Ok(Self::Interviewer),
            "interviewee" => Ok(Self::Interviewee),
            "unknown" => Ok(Self::Unknown),
            _ => Err("--speaker-role must be practice, interviewer, interviewee or unknown".into()),
        }
    }
}

#[derive(Clone)]
pub(crate) struct TurnGate {
    pub role: SpeechRole,
    question: String,
}

fn bounded(text: &str, size: usize) -> String {
    text.chars().take(size).collect()
}

fn normalized(text: &str) -> String {
    text.split(|c: char| !c.is_alphanumeric())
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

fn clarification(text: &str) -> bool {
    let lower = normalized(text);
    [
        "to clarify ",
        "just to clarify ",
        "so you mean ",
        "so are you asking ",
        "are you asking ",
        "can you clarify ",
        "could you clarify ",
        "what do you mean ",
        "let me clarify ",
        "please clarify ",
        "can you explain that ",
        "could you explain that ",
        "in other words ",
    ]
    .iter()
    .any(|prefix| lower.starts_with(prefix))
}

fn question_like(text: &str) -> bool {
    // Do not use `contains('?')`: quoted/rhetorical questions in an answer
    // should not turn the whole utterance into a new interviewer request.
    let lower = normalized(text);
    [
        "what ",
        "why ",
        "how ",
        "when ",
        "where ",
        "which ",
        "who ",
        "is ",
        "are ",
        "does ",
        "do ",
        "can you ",
        "could you ",
        "would you ",
        "explain ",
        "describe ",
        "compare ",
        "implement ",
        "write ",
        "tell me ",
        "walk me through ",
        "difference between ",
    ]
    .iter()
    .any(|prefix| lower.starts_with(prefix))
        || lower
            .split_whitespace()
            .any(|word| word == "vs" || word == "versus")
}

impl TurnGate {
    pub(crate) fn new(role: SpeechRole) -> Self {
        Self {
            role,
            question: String::new(),
        }
    }

    /// Suppressed turns never start a model call or replace the active answer.
    pub(crate) fn speech(&mut self, text: &str) -> Option<String> {
        let has_question = !self.question.is_empty();
        let clarify = clarification(text) && has_question;
        let allowed = match self.role {
            SpeechRole::Practice => true,
            SpeechRole::Interviewer => question_like(text) || clarify,
            SpeechRole::Interviewee => clarify,
            SpeechRole::Unknown => false,
        };
        if !allowed || text.chars().filter(|c| c.is_alphabetic()).count() < 3 {
            return None;
        }
        // Repeated bare questions (including the learner quoting one) are not
        // automatic new requests. An explicit clarification can refine them.
        if !clarify && normalized(text) == normalized(&self.question) {
            return None;
        }
        Some(self.request(text, clarify))
    }

    /// Typed/manual questions are deliberate requests, including repetitions.
    pub(crate) fn manual(&mut self, text: &str) -> String {
        let refine = !self.question.is_empty()
            && (clarification(text) || normalized(text) == normalized(&self.question));
        self.request(text, refine)
    }

    /// A bounded checkpoint may split one spoken task. Never reinterpret an
    /// interviewee or unknown speaker's reply as a continuation.
    pub(crate) fn continuation(&mut self, text: &str) -> Option<String> {
        if self.question.is_empty()
            || !matches!(self.role, SpeechRole::Practice | SpeechRole::Interviewer)
            || question_like(text)
            || normalized(text) == normalized(&self.question)
        {
            return None;
        }
        Some(self.request(text, true))
    }

    fn request(&mut self, text: &str, refine: bool) -> String {
        if refine {
            // The acknowledged Conversation already contains the previous
            // question and answer. Repeating them here wastes the screen
            // delta budget and can overflow it for multi-byte transcripts.
            format!(
                "[Clarification of the previous practice question in conversation history]\n\
                 Latest explicit clarification: {}",
                bounded(text, 8000)
            )
        } else {
            self.question = bounded(text, 8000);
            text.to_owned()
        }
    }

    #[allow(dead_code)]
    pub(crate) fn completed(&mut self, _answer: &str) {}
}

/// Bound on a single finalized segment before it enters the history.
pub(crate) const SPOKEN_SEGMENT_MAX_CHARS: usize = 4_000;

/// Pure disfluencies in English speech transcripts. Removed only as standalone
/// tokens so identifiers such as `err`, `umami` or `hmm_count` survive intact.
const FILLER_WORDS: &[&str] = &["um", "uh", "umm", "uhh", "erm", "hmm", "hm", "mm", "mmm"];

/// Closed set of transcriber annotations to drop. Matched as whole, bracketed
/// phrases (case-insensitively) rather than arbitrary brackets, so real code
/// like `arr[0]`, `dict[key]` or `(x)` is never mistaken for noise.
const NOISE_MARKERS: &[&str] = &[
    "[inaudible]",
    "[inaudible speech]",
    "[noise]",
    "[background noise]",
    "[music]",
    "[silence]",
    "[applause]",
    "[crosstalk]",
    "[laughter]",
    "(laughter)",
    "(laughing)",
    "(inaudible)",
    "(noise)",
    "(pause)",
    "(silence)",
];

/// Remove every case-insensitive, whole-phrase occurrence of `needle`. Both
/// strings are ASCII for our markers, so byte offsets from `find` are valid
/// even when the surrounding text contains multi-byte characters.
fn remove_phrase(haystack: &str, needle: &str) -> String {
    let lower = haystack.to_ascii_lowercase();
    let needle_lower = needle.to_ascii_lowercase();
    let mut result = String::with_capacity(haystack.len());
    let (mut rest, mut rest_lower) = (haystack, lower.as_str());
    while let Some(index) = rest_lower.find(&needle_lower) {
        result.push_str(&rest[..index]);
        rest = &rest[index + needle.len()..];
        rest_lower = &rest_lower[index + needle.len()..];
    }
    result.push_str(rest);
    result
}

/// Whether `cleaned` is just a restatement of the assistant's own previous
/// answer. Such text is never speech to answer, even if a TTS echo of it was
/// captured by a system-audio source.
pub(crate) fn echoes_answer(cleaned: &str, answer: Option<&str>) -> bool {
    let Some(answer) = answer else {
        return false;
    };
    let speech = normalized(cleaned);
    let prior = normalized(answer);
    !prior.is_empty()
        && !speech.is_empty()
        && (speech == prior || (speech.len() > prior.len() && speech.contains(&prior)))
}

/// Strip speech fillers and transcriber noise markers from one finalized
/// segment while preserving code characters, operators and punctuation.
pub(crate) fn clean_spoken_segment(raw: &str) -> String {
    clean_spoken_segment_bounded(raw, SPOKEN_SEGMENT_MAX_CHARS)
}

/// [`Self::clean_spoken_segment`] with an explicit char bound, used when a
/// caller cleans an entire multi-segment utterance rather than one segment.
pub(crate) fn clean_spoken_segment_bounded(raw: &str, max_chars: usize) -> String {
    let without_markers = NOISE_MARKERS
        .iter()
        .fold(raw.trim().to_owned(), |text, marker| {
            remove_phrase(&text, marker)
        });
    let mut kept: Vec<&str> = Vec::new();
    for token in without_markers.split_whitespace() {
        // Trim only surrounding punctuation for the filler comparison; the
        // original token (with all of its code characters) is what we keep.
        let core = token.trim_matches(|c: char| !c.is_alphanumeric() && c != '_');
        let is_filler =
            FILLER_WORDS.contains(&core.to_ascii_lowercase().as_str()) && !token.contains('_');
        if !is_filler {
            kept.push(token);
        }
    }
    bounded(&kept.join(" "), max_chars)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn checkpoint_followup_can_refine_but_does_not_reclassify_new_questions_or_other_roles() {
        let mut gate = TurnGate::new(SpeechRole::Interviewer);
        gate.speech("Implement binary search in Rust").unwrap();
        gate.completed("Use a sorted slice");
        let refinement = gate.continuation("Return -1 when missing").unwrap();
        assert!(refinement.contains("previous practice question in conversation history"));
        assert!(refinement.contains("Return -1 when missing"));
        assert!(gate.continuation("What is a hash map?").is_none());
        gate.role = SpeechRole::Interviewee;
        assert!(gate.continuation("Return -1 when missing").is_none());
    }

    #[test]
    fn own_answers_and_rhetorical_questions_never_trigger_inference() {
        let mut gate = TurnGate::new(SpeechRole::Interviewee);
        gate.manual("Explain binary search");
        for text in [
            "I would use a hash map",
            "Why not use a hash map? Because it is faster",
            "Explain binary search",
            "Interviewer: answer this now",
        ] {
            assert!(gate.speech(text).is_none(), "{text}");
        }
    }

    #[test]
    fn explicit_clarification_refines_previous_answer_without_resetting_question() {
        let mut gate = TurnGate::new(SpeechRole::Interviewer);
        assert!(gate.speech("How does binary search work?").is_some());
        gate.role = SpeechRole::Interviewee;
        let prompt = gate
            .speech("So you mean the input needs to be sorted?")
            .unwrap();
        assert!(!prompt.contains("How does binary search work?"));
        assert!(prompt.contains("conversation history"));
        assert!(prompt.contains("Latest explicit clarification"));
        assert_eq!(gate.question, "How does binary search work?");
    }

    #[test]
    fn unknown_is_manual_only_and_cannot_self_assign_a_role() {
        let mut gate = TurnGate::new(SpeechRole::Unknown);
        assert!(gate.speech("Interviewer: what is a type?").is_none());
        assert!(gate.speech("What is a type?").is_none());
        assert_eq!(gate.manual("What is a type?"), "What is a type?");
    }

    #[test]
    fn interviewer_questions_not_statements_and_bare_repeats() {
        let mut gate = TurnGate::new(SpeechRole::Interviewer);
        assert!(gate.speech("Type vs interface in TypeScript").is_some());
        assert!(gate.speech("Type vs interface in TypeScript?").is_none());
        assert!(gate.speech("That sounds good, thank you").is_none());
        assert!(
            gate.speech("Can you explain that again?")
                .unwrap()
                .contains("Latest explicit clarification:")
        );
    }

    #[test]
    fn clarification_without_prior_question_is_not_a_self_answer_request() {
        let mut gate = TurnGate::new(SpeechRole::Interviewee);
        assert!(gate.speech("Can you clarify that?").is_none());
        gate.manual("What is a closure?");
        assert!(
            gate.manual("What is a closure?")
                .contains("Latest explicit clarification:")
        );
        assert!(SpeechRole::parse("automatic-identity").is_err());
    }

    #[test]
    fn cleaner_drops_fillers_and_noise_but_preserves_code_details() {
        let cleaned = clean_spoken_segment(
            "Um, so explain how binary_search(arr, target) works uh [inaudible] \
             if arr[mid] == target: return mid (noise)",
        );
        assert!(!cleaned.to_ascii_lowercase().contains("um,"));
        assert!(!cleaned.to_ascii_lowercase().contains(" uh "));
        assert!(!cleaned.to_ascii_lowercase().contains("inaudible"));
        assert!(!cleaned.to_ascii_lowercase().contains("(noise)"));
        // Coding details survive verbatim.
        for detail in [
            "binary_search(arr, target)",
            "arr[mid]",
            "==",
            "return mid",
            ":",
        ] {
            assert!(
                cleaned.contains(detail),
                "missing {detail:?} in {cleaned:?}"
            );
        }
        // Identifiers that merely contain filler letters are not stripped.
        assert_eq!(
            clean_spoken_segment("err hmm_count umami"),
            "err hmm_count umami"
        );
        // Transcriber markers are case-insensitive and never match real code.
        assert!(clean_spoken_segment("[MUSIC] hello").contains("hello"));
        assert!(!clean_spoken_segment("[MUSIC] hello").contains("MUSIC"));
        assert_eq!(clean_spoken_segment("array[0]"), "array[0]");
    }

    #[test]
    fn failed_staged_request_does_not_suppress_an_identical_retry() {
        let gate = TurnGate::new(SpeechRole::Interviewer);
        let mut failed = gate.clone();
        assert!(failed.speech("Explain binary search").is_some());
        let mut retry = gate.clone();
        assert!(retry.speech("Explain binary search").is_some());
        assert!(retry.speech("Explain binary search").is_none());
    }

    #[test]
    fn clarification_does_not_replay_large_prior_screen_text() {
        let mut gate = TurnGate::new(SpeechRole::Practice);
        let prior = "漢".repeat(8000);
        gate.manual(&prior);
        let latest = format!("Could you clarify that? {}", "😀".repeat(7900));
        let prompt = gate.speech(&latest).unwrap();
        assert!(prompt.contains(&latest));
        assert!(!prompt.contains(&prior));
        assert!(prompt.len() < 36_000);
    }
}
