//! Normalize and deduplicate screen text before any model call.
use std::collections::{HashMap, HashSet, VecDeque};
use std::hash::{Hash, Hasher};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ScreenContext {
    pub text: String,
    pub origin: String,
    pub confidence: Option<u8>,
}

impl ScreenContext {
    pub fn new(text: impl Into<String>, origin: impl Into<String>) -> Self {
        Self {
            text: normalize_text(&text.into()),
            origin: origin.into(),
            confidence: None,
        }
    }
}

pub fn normalize_text(input: &str) -> String {
    input
        .replace("\r\n", "\n")
        .lines()
        .map(str::trim_end)
        .collect::<Vec<_>>()
        .join("\n")
        .trim_end_matches('\n')
        .to_owned()
}

pub fn fingerprint(input: &str) -> u64 {
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    normalize_text(input).hash(&mut hasher);
    hasher.finish()
}

/// A rendered accessibility tree is a long, line-oriented outline. Real pages
/// keep mutating one or two lines on their own — a countdown, a rotating hint,
/// a live "N users" badge — while the question and its options stay put. Below
/// this many lines the input is treated as a short, hand-written string and
/// only exact repeats are deduplicated.
const VOLATILE_MIN_LINES: usize = 40;

/// Only lines at least this long feed the content signature. A question and its
/// options are long; timers, buttons, tab titles and rotating hints are short,
/// so this alone discards most self-updating chrome before any learning.
const SIGNATURE_MIN_LINE_CHARS: usize = 32;

/// How many recent observations are inspected when deciding whether a long
/// line is self-updating.
const VOLATILE_HISTORY: usize = 4;

/// A line index that changed in at least this many recent observations is
/// treated as self-updating chrome and excluded from the content signature. A
/// one-off change — the user moving to a new question — stays in the signature.
const VOLATILE_MIN_CHANGES: usize = 2;

pub struct Deduplicator {
    answered: VecDeque<u64>,
    capacity: usize,
    previous: Vec<String>,
    /// Line indices that changed in each of the most recent observations.
    history: VecDeque<Vec<usize>>,
    last_signature: Option<u64>,
}

impl Deduplicator {
    pub fn new(capacity: usize) -> Self {
        Self {
            answered: VecDeque::new(),
            capacity: capacity.max(1),
            previous: Vec::new(),
            history: VecDeque::new(),
            last_signature: None,
        }
    }

    /// Update the volatility history from a fresh reading and return its
    /// content signature plus whether that signature matches the previous
    /// observation (i.e. the screen has stopped animating).
    ///
    /// Callers that must keep learning while a model call is in flight can call
    /// this every tick and gate only the answer on [`Self::is_new`].
    pub fn observe(&mut self, text: &str) -> (u64, bool) {
        let normalized = normalize_text(text);
        let lines: Vec<&str> = normalized.lines().collect();
        let volatile = self.track(&lines);
        let signature = if lines.len() >= VOLATILE_MIN_LINES {
            content_signature(&lines, &volatile)
        } else {
            fingerprint(&normalized)
        };
        // Short inputs never wait for stability; they are compared exactly.
        let stable = lines.len() < VOLATILE_MIN_LINES || self.last_signature == Some(signature);
        self.last_signature = Some(signature);
        (signature, stable)
    }

    /// Screen-sampling variant of [`Self::observe`], used by automatic capture.
    ///
    /// A hand-written string is read once, so short text keeps exact dedup.
    /// A screen is read on a timer and usually carries self-updating chrome,
    /// so every reading after the first must repeat before it is answered, and
    /// the signature is always content-based: a countdown that lives on a short
    /// line cannot make the same question look new on every tick.
    pub fn observe_screen(&mut self, text: &str) -> (u64, bool) {
        let normalized = normalize_text(text);
        let lines: Vec<&str> = normalized.lines().collect();
        let volatile = self.track(&lines);
        let signature = screen_signature(&lines, &volatile);
        let stable = match self.last_signature {
            // The first reading of a session has nothing to compare against;
            // keep the previous long/short split so a cold, half-rendered page
            // is not answered before it settles.
            None => lines.len() < VOLATILE_MIN_LINES,
            Some(previous) => previous == signature,
        };
        self.last_signature = Some(signature);
        (signature, stable)
    }

    /// Whether this signature has not been answered yet.
    pub fn is_new(&self, signature: u64) -> bool {
        !self.answered.contains(&signature)
    }

    /// Drop the stale stability decision of a paused session without losing
    /// what is known about the screen.
    ///
    /// The next reading after Resume must be judged on its own content instead
    /// of a pre-pause sample, yet a screen that was already acknowledged must
    /// not be answered a second time — and the learned self-updating-line
    /// history must survive, because forgetting it would give the same stable
    /// screen a different signature and a spurious new answer.
    pub fn rearm(&mut self) {
        self.last_signature = None;
    }

    /// Record that a signature has been answered.
    pub fn remember(&mut self, signature: u64) {
        self.answered.push_back(signature);
        if self.answered.len() > self.capacity {
            self.answered.pop_front();
        }
    }

    /// Return true only for genuinely new, settled content.
    ///
    /// A reading is processed once it is new and has repeated unchanged since
    /// the previous observation. This answers a page once, even when a timer or
    /// a rotating hint keeps changing, while a genuine change to the question
    /// still produces a new signature once it settles.
    pub fn should_process(&mut self, text: &str) -> bool {
        if text.trim().is_empty() {
            return false;
        }
        let (signature, stable) = self.observe(text);
        if !stable || !self.is_new(signature) {
            return false;
        }
        self.remember(signature);
        true
    }

    /// Record which line indices changed since the previous observation and
    /// return the indices that look self-updating.
    fn track(&mut self, lines: &[&str]) -> HashSet<usize> {
        if self.previous.len() == lines.len() && !self.previous.is_empty() {
            let changed: Vec<usize> = lines
                .iter()
                .enumerate()
                .filter(|(index, line)| self.previous[*index] != **line)
                .map(|(index, _)| index)
                .collect();
            self.history.push_back(changed);
            if self.history.len() > VOLATILE_HISTORY {
                self.history.pop_front();
            }
        } else {
            // A different number of lines is a different screen, not a tick.
            self.history.clear();
        }
        self.previous = lines.iter().map(|line| (*line).to_owned()).collect();
        let mut counts: HashMap<usize, usize> = HashMap::new();
        for transition in &self.history {
            for &index in transition {
                *counts.entry(index).or_default() += 1;
            }
        }
        counts
            .into_iter()
            .filter(|(_, count)| *count >= VOLATILE_MIN_CHANGES)
            .map(|(index, _)| index)
            .collect()
    }
}

/// Hash the long lines that are not known to be self-updating. The lines are
/// sorted so a question is recognised regardless of where it sits in the tree.
/// If nothing is long enough, every non-volatile line is used instead.
fn content_signature(lines: &[&str], volatile: &HashSet<usize>) -> u64 {
    let long_lines = |minimum: usize| -> Vec<&str> {
        lines
            .iter()
            .enumerate()
            .filter(|(index, line)| {
                !volatile.contains(index) && line.trim().chars().count() >= minimum
            })
            .map(|(_, line)| *line)
            .collect()
    };
    let mut selected = long_lines(SIGNATURE_MIN_LINE_CHARS);
    if selected.is_empty() {
        selected = long_lines(1);
    }
    selected.sort_unstable();
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    for line in selected {
        line.hash(&mut hasher);
    }
    hasher.finish()
}

/// Ignore recognized UI countdowns, but keep short explicit questions even
/// when surrounded by longer instructions. A question that changes several
/// times during rapid navigation is not a self-updating status line.
fn screen_signature(lines: &[&str], volatile: &HashSet<usize>) -> u64 {
    let content = |line: &str| {
        let line = line.trim();
        let lower = line.to_ascii_lowercase();
        ![
            "answer time",
            "time remaining",
            "time left",
            "interview in progress",
        ]
        .iter()
        .any(|label| {
            lower.match_indices(label).any(|(start, _)| {
                let prefix = lower[..start].trim();
                let suffix = lower[start + label.len()..].trim_start_matches(|c: char| {
                    c.is_whitespace() || matches!(c, ':' | '·' | '–' | '—' | '-')
                });
                !line.ends_with('?')
                    && (prefix.is_empty()
                        || matches!(
                            prefix,
                            "label"
                                | "static"
                                | "statictext"
                                | "text"
                                | "paragraph"
                                | "status"
                                | "group"
                                | "container"
                        ))
                    && suffix.split_whitespace().next().is_some_and(|token| {
                        let parts: Vec<_> = token.split(':').collect();
                        (2..=3).contains(&parts.len())
                            && parts.iter().all(|part| {
                                (1..=2).contains(&part.len())
                                    && part.bytes().all(|b| b.is_ascii_digit())
                            })
                    })
            })
        })
    };
    let eligible: Vec<_> = lines
        .iter()
        .enumerate()
        .filter_map(|(index, &line)| {
            let question = line.trim_end().ends_with('?');
            (content(line) && (!volatile.contains(&index) || question)).then_some((line, question))
        })
        .collect();
    let mut selected: Vec<_> = eligible
        .iter()
        .filter_map(|&(line, question)| {
            (question || line.trim().chars().count() >= SIGNATURE_MIN_LINE_CHARS).then_some(line)
        })
        .collect();
    if selected.is_empty() {
        selected.extend(eligible.into_iter().map(|(line, _)| line));
    }
    selected.sort_unstable();
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    for line in selected {
        line.hash(&mut hasher);
    }
    hasher.finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_windows_newlines_without_removing_code_indent() {
        assert_eq!(
            normalize_text("  code()  \r\n  next() \r\n"),
            "  code()\n  next()"
        );
    }

    #[test]
    fn duplicate_text_does_not_trigger_twice() {
        let mut d = Deduplicator::new(2);
        assert!(d.should_process("foo"));
        assert!(!d.should_process("foo  "));
        assert!(!d.should_process("  "));
        assert!(d.should_process("bar"));
        assert!(d.should_process("baz"));
        assert!(d.should_process("foo"));
    }

    #[test]
    fn dedup_capacity_never_zero() {
        let mut d = Deduplicator::new(0);
        assert!(d.should_process("one"));
        assert!(d.should_process("two"));
        assert!(d.should_process("one"));
    }

    /// A 40+ line outline with one self-updating line and one question line.
    fn tree_with(volatile_line: &str, question: &str) -> String {
        let mut text = String::from("window Practice\n  group\n");
        for index in 0..50 {
            text.push_str(&format!("  statictext filler {index}\n"));
        }
        text.push_str(&format!("  statictext {volatile_line}\n"));
        text.push_str(&format!("  statictext {question}\n"));
        text
    }

    #[test]
    fn a_rotating_hint_is_answered_once_and_a_new_question_after_settling() {
        let mut d = Deduplicator::new(8);
        // The first sighting establishes the signature but is not yet settled.
        assert!(!d.should_process(&tree_with("Hint one", "What is binary search?")));
        // The hint keeps rotating, but it is short chrome and does not change
        // the signature, so the screen is now settled and answered once.
        assert!(d.should_process(&tree_with("Hint two", "What is binary search?")));
        assert!(
            !d.should_process(&tree_with("Hint three", "What is binary search?")),
            "a rotating hint must not look like a new question"
        );
        assert!(!d.should_process(&tree_with("Hint four", "What is binary search?")));
        // A genuinely different question is a new signature, answered once it
        // has been seen twice.
        assert!(!d.should_process(&tree_with("Hint five", "What is a hash map?")));
        assert!(d.should_process(&tree_with("Hint six", "What is a hash map?")));
        assert!(!d.should_process(&tree_with("Hint seven", "What is a hash map?")));
    }

    #[test]
    fn observe_reports_stability_without_consuming_the_signature() {
        let mut d = Deduplicator::new(8);
        let first = tree_with("Hint one", "What is binary search?");
        let second = tree_with("Hint two", "What is binary search?");
        let (signature, stable) = d.observe(&first);
        assert!(!stable, "first sighting is not yet settled");
        assert!(d.is_new(signature));
        let (again, stable) = d.observe(&second);
        assert_eq!(
            signature, again,
            "rotating hint must not change the signature"
        );
        assert!(stable, "second sighting is settled");
        assert!(d.is_new(again));
        d.remember(again);
        assert!(!d.is_new(again));
    }

    #[test]
    fn short_texts_are_deduplicated_exactly() {
        let mut d = Deduplicator::new(8);
        assert!(d.should_process("What is 2 + 2?"));
        assert!(!d.should_process("What is 2 + 2? "));
        assert!(d.should_process("What is 3 + 3?"));
    }

    /// Compact quiz page: the readable lines are far fewer than the 40-line
    /// threshold, which is exactly the shape of a native quiz or a small SPA.
    fn compact_question(clock: &str, question: &str) -> String {
        format!(
            "frame\n  label {clock}\n  paragraph {question}\n  \
             paragraph Which option below is the best answer for this task?\n  \
             radio button First option\n  radio button Second option\n  \
             push button Submit answer"
        )
    }

    #[test]
    fn a_short_question_with_a_countdown_is_answered_once() {
        let mut d = Deduplicator::new(8);
        let first = compact_question("Time remaining: 04:59", "Search a sorted array for a key.");
        let second = compact_question("Time remaining: 04:58", "Search a sorted array for a key.");
        let third = compact_question("Time remaining: 04:57", "Search a sorted array for a key.");
        let (signature, stable) = d.observe_screen(&first);
        assert!(stable, "a short reading can be answered immediately");
        assert!(d.is_new(signature));
        d.remember(signature);
        for reading in [&second, &third] {
            let (again, stable) = d.observe_screen(reading);
            assert_eq!(signature, again, "a countdown is not new question content");
            assert!(stable);
            assert!(
                !d.is_new(again),
                "the same question must not be answered again while the clock ticks"
            );
        }
    }

    #[test]
    fn interview_countdown_does_not_hide_a_changing_short_follow_up() {
        let mut d = Deduplicator::new(8);
        let reading = |clock: &str, question: &str| {
            format!(
                "heading {question}\nparagraph Think aloud and explain your reasoning as you work through the problem.\nstatictext Answer time · {clock} until the next prompt."
            )
        };
        let (first, stable) = d.observe_screen(&reading("00:59", "Why Rust?"));
        assert!(stable);
        d.remember(first);
        assert_eq!(
            d.observe_screen(&reading("00:58", "Why Rust?")),
            (first, true)
        );
        let (second, stable) = d.observe_screen(&reading("00:57", "Why Swift?"));
        assert_ne!(first, second);
        assert!(!stable);
        assert_eq!(
            d.observe_screen(&reading("00:56", "Why Swift?")),
            (second, true)
        );
        d.remember(second);
        let (third, stable) = d.observe_screen(&reading("00:55", "Why Go?"));
        assert_ne!(second, third);
        assert!(!stable);
        assert_eq!(
            d.observe_screen(&reading("00:54", "Why Go?")),
            (third, true)
        );
        assert!(d.is_new(third));
    }

    #[test]
    fn countdown_like_exam_text_is_not_discarded() {
        let mut d = Deduplicator::new(8);
        let reading = |clock| {
            format!(
                "heading Time remaining: {clock} — how many seconds are left?\nparagraph Explain how to convert from minutes to seconds."
            )
        };
        let (first, _) = d.observe_screen(&reading("04:59"));
        let (second, _) = d.observe_screen(&reading("04:58"));
        assert_ne!(first, second);
    }

    #[test]
    fn a_new_short_question_is_answered_once_after_settling() {
        let mut d = Deduplicator::new(8);
        let first = compact_question("Time remaining: 04:59", "Search a sorted array for a key.");
        let (signature, _) = d.observe_screen(&first);
        d.remember(signature);
        let changed =
            compact_question("Time remaining: 04:50", "Explain why a hash map is faster.");
        let (next, stable) = d.observe_screen(&changed);
        assert_ne!(signature, next, "a new question is new content");
        assert!(
            !stable,
            "a changed reading must settle before it is answered"
        );
        assert!(d.is_new(next));
        let (again, stable) = d.observe_screen(&changed);
        assert_eq!(next, again);
        assert!(stable);
        assert!(d.is_new(again));
    }

    #[test]
    fn a_cold_long_reading_still_settles_before_it_is_answered() {
        let mut d = Deduplicator::new(8);
        let (_, stable) = d.observe_screen(&tree_with("Hint one", "What is binary search?"));
        assert!(
            !stable,
            "a long first reading must not be answered as it loads"
        );
    }

    #[test]
    fn observe_screen_does_not_change_hand_written_short_dedup() {
        let mut d = Deduplicator::new(8);
        assert!(d.should_process("What is 2 + 2?"));
        assert!(!d.should_process("What is 2 + 2?"));
        assert!(d.should_process("What is 3 + 3?"));
    }

    #[test]
    fn resume_rearms_stability_without_forgetting_acknowledged_questions() {
        let mut answered = Deduplicator::new(8);
        let first = compact_question("Time remaining: 04:59", "Search a sorted array for a key.");
        let (signature, stable) = answered.observe_screen(&first);
        assert!(stable);
        answered.remember(signature);
        answered.rearm();
        let (again, stable) = answered.observe_screen(&first);
        assert_eq!(signature, again);
        assert!(
            stable,
            "the first reading after Resume is judged on its own"
        );
        assert!(
            !answered.is_new(again),
            "a screen acknowledged before Pause must not be answered again"
        );

        // A screen that changed while paused is new content and is answered.
        let mut fresh = Deduplicator::new(8);
        let (signature, _) = fresh.observe_screen(&first);
        fresh.remember(signature);
        fresh.rearm();
        let changed =
            compact_question("Time remaining: 03:40", "Explain why a hash map is faster.");
        let (next, stable) = fresh.observe_screen(&changed);
        assert!(stable, "resume must not cost an extra settle tick");
        assert_ne!(signature, next);
        assert!(fresh.is_new(next));
    }

    #[test]
    fn resume_keeps_learned_self_updating_lines_out_of_the_signature() {
        let mut d = Deduplicator::new(8);
        let reading = |counter: &str, question: &str| {
            let mut text = String::from("window Practice\n  group\n");
            for index in 0..50 {
                text.push_str(&format!("  statictext filler {index}\n"));
            }
            text.push_str(&format!(
                "  statictext Live viewers connected right now: {counter}\n"
            ));
            text.push_str(&format!("  statictext {question}\n"));
            text
        };
        let (first, _) = d.observe_screen(&reading("0001", "What is binary search?"));
        let (second, _) = d.observe_screen(&reading("0002", "What is binary search?"));
        assert_ne!(
            first, second,
            "the counter still counts until it is learned as self-updating"
        );
        let (third, _) = d.observe_screen(&reading("0003", "What is binary search?"));
        let (fourth, stable) = d.observe_screen(&reading("0004", "What is binary search?"));
        assert!(stable);
        assert_eq!(
            third, fourth,
            "a learned live counter no longer changes the signature"
        );
        d.remember(fourth);
        d.rearm();
        let (after, _) = d.observe_screen(&reading("0005", "What is binary search?"));
        assert_eq!(
            fourth, after,
            "forgetting the learned volatile line would invent a new question"
        );
        assert!(
            !d.is_new(after),
            "an acknowledged screen is not answered again after Resume"
        );
        let (settled, stable) = d.observe_screen(&reading("0006", "What is binary search?"));
        assert!(stable);
        assert_eq!(fourth, settled);
        assert!(!d.is_new(settled));
    }
}
