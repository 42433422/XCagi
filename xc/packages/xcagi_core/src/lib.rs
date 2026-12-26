//! XCAGI native turn reduction. See NOTICE for Codex 0.171.0 provenance.
#[cfg(feature = "python")]
use pyo3::prelude::*;
use std::collections::HashSet;

// Codex app-server-protocol v2/{turn,item}.rs. Only statusless variants
// may derive their status from the authenticated notification.
pub const TURN_ENDS: [&str; 3] = ["completed", "failed", "interrupted"];
pub const ITEM_ENDS: [&str; 4] = [TURN_ENDS[0], TURN_ENDS[1], TURN_ENDS[2], "declined"];

#[cfg_attr(feature = "python", pyfunction)]
pub fn observation_status(kind: &str, started: bool, status: Option<&str>) -> Option<&'static str> {
    match status {
        Some("inProgress") if started => Some("inProgress"),
        Some(value) if !started => {
            let allowed: &[&str] = if kind == "turn" {
                &TURN_ENDS
            } else {
                &ITEM_ENDS
            };
            allowed.iter().copied().find(|&s| s == value)
        }
        None => match kind {
            "agentMessage" | "contextCompaction" | "enteredReviewMode" | "exitedReviewMode"
            | "functionCallOutput" | "hookPrompt" | "imageView" | "plan" | "reasoning"
            | "sleep" | "subAgentActivity" | "userMessage" | "webSearch" => {
                Some(if started { "inProgress" } else { "completed" })
            }
            _ => None,
        },
        _ => None,
    }
}

// Adapted from Codex core/src/stream_events_utils.rs::assistant_message_is_final.
// Unrecognized phases must not become a public reply.
fn assistant_message_is_final(phase: Option<&str>, text: &str) -> bool {
    match phase {
        Some("final_answer") => true,
        Some(_) => false,
        None => !text.trim().is_empty(),
    }
}

/// One instance per admitted turn. Only the host can attest a durable completion.
#[derive(Default)]
#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct TurnMessages {
    pending: HashSet<String>,
    completed: HashSet<String>,
    explicit: bool,
    answer: String,
}

#[cfg_attr(feature = "python", pymethods)]
impl TurnMessages {
    #[cfg(feature = "python")]
    #[new]
    fn new() -> Self {
        Self::default()
    }

    pub fn delta(&mut self, id: &str) {
        if !self.completed.contains(id) && !self.pending.contains(id) {
            self.pending.insert(id.to_owned());
        }
    }

    pub fn pending(&self, id: &str) -> bool {
        self.pending.contains(id)
    }

    pub fn unsettled(&self) -> bool {
        !self.pending.is_empty()
    }

    // Online form of sdk/python/_run.py::_final_assistant_response_from_items:
    // last explicit final wins, otherwise keep the last visible unphased message.
    pub fn complete(&mut self, id: &str, text: &str, phase: Option<&str>, settled: bool) {
        self.pending.remove(id);
        if !self.completed.insert(id.to_owned()) {
            return;
        }
        if !settled {
            self.answer.clear();
            return;
        }
        if assistant_message_is_final(phase, text) && (phase.is_some() || !self.explicit) {
            self.explicit = phase.is_some();
            text.clone_into(&mut self.answer);
        }
    }

    pub fn response(&self) -> &str {
        if self.unsettled() {
            ""
        } else {
            &self.answer
        }
    }
}

/// Reject *all* occurrences of an ambiguous identity, including its first appearance.
#[cfg_attr(feature = "python", pyfunction)]
pub fn duplicate_ids(ids: Vec<String>) -> HashSet<String> {
    let mut seen = HashSet::with_capacity(ids.len());
    let mut duplicates = HashSet::new();
    for id in ids {
        if seen.contains(&id) {
            duplicates.insert(id);
        } else {
            seen.insert(id);
        }
    }
    duplicates
}

#[cfg(feature = "python")]
#[pymodule]
fn xcagi_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use pyo3::types::PyFrozenSet;
    m.add("TURN_ENDS", PyFrozenSet::new(m.py(), TURN_ENDS)?)?;
    m.add("ITEM_ENDS", PyFrozenSet::new(m.py(), ITEM_ENDS)?)?;
    m.add_function(wrap_pyfunction!(observation_status, m)?)?;
    m.add_class::<TurnMessages>()?;
    m.add_function(wrap_pyfunction!(duplicate_ids, m)?)
}

#[test]
fn only_settled_answers_survive() {
    let mut turn = TurnMessages::default();
    turn.complete("a", "draft", Some("partial_answer"), true);
    assert_eq!(turn.response(), "");
    turn.complete("b", "legacy", None, true);
    turn.delta("c");
    assert_eq!(turn.response(), "");
    turn.complete("c", "确认", Some("final_answer"), true);
    turn.delta("c");
    turn.complete("d", "late", None, true);
    assert_eq!(turn.response(), "确认");
}

#[test]
fn observations_require_original_status() {
    assert_eq!(
        observation_status("agentMessage", true, None),
        Some("inProgress")
    );
    assert_eq!(observation_status("mcpToolCall", false, None), None);
    assert_eq!(observation_status("turn", false, Some("declined")), None);
    assert_eq!(
        observation_status("fileChange", false, Some("declined")),
        Some("declined")
    );
    assert_eq!(
        observation_status("agentMessage", false, Some("inProgress")),
        None
    );
}
