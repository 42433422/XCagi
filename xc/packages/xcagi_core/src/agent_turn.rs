//! A turn follows Codex session/turn.rs: drain observations before advancing,
//! and let new input supersede an answer. Only the host can attest a receipt.
use crate::TurnMessages;

#[cfg(feature = "python")]
mod host;
#[cfg(feature = "python")]
pub(crate) use host::{native_terminal_observed, read_field, register};

pub(crate) const WAITING: &[&str] = &[
    "waiting_user",
    "waiting_approval",
    "pending_approval",
    "waiting_auth",
];
pub(crate) const ACTIVE: &[&str] = &[
    "queued",
    "planning",
    "running",
    "retrying",
    "submitted",
    "accepted",
];
const DELTA: &str = "item/agentMessage/delta";

#[derive(Debug, PartialEq, Eq)]
pub enum Phase {
    Running,
    Readback,
    Completed,
    Stopped,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Next {
    Hold,
    Resume,
    Review,
}

#[cfg_attr(feature = "python", pyo3::pyclass(module = "xcagi_core"))]
pub struct AgentTurn {
    thread: String,
    turn_id: String,
    phase: Phase,
    messages: TurnMessages,
}

impl AgentTurn {
    pub fn new(thread: String) -> Self {
        Self {
            thread,
            turn_id: String::new(),
            phase: Phase::Running,
            messages: TurnMessages::default(),
        }
    }

    pub fn needs_lease(method: &str) -> bool {
        !matches!(
            method,
            DELTA | "item/reasoning/textDelta" | "item/reasoning/summaryTextDelta"
        )
    }

    pub fn bind(&mut self, thread: &str, id: &str) -> Result<(), &'static str> {
        if thread != self.thread {
            return Err("运行事件不属于当前会话");
        }
        if self.turn_id.is_empty() {
            id.clone_into(&mut self.turn_id);
        } else if !id.is_empty() && id != self.turn_id {
            return Err("运行事件不属于当前轮次");
        }
        Ok(())
    }

    pub fn turn_id(&self) -> &str {
        &self.turn_id
    }
    pub fn phase(&self) -> &Phase {
        &self.phase
    }

    pub fn delta(&mut self, id: &str) {
        if self.phase == Phase::Running {
            self.messages.delta(id);
        }
    }

    pub fn accepts_snapshot(
        &self,
        method: &str,
        id: &str,
        kind: &str,
        status: Option<&str>,
        prior_kind: Option<&str>,
    ) -> bool {
        self.phase == Phase::Readback
            && method == "item/completed"
            && !id.is_empty()
            && match prior_kind {
                Some(original) => original == kind,
                None => kind == "agentMessage" && self.messages.pending(id),
            }
            && crate::observation_status(kind, false, status).is_some()
    }

    /// Apply only committed messages, never an uncommitted draft or delta.
    pub fn commit_message(&mut self, id: &str, content: &str, phase: Option<&str>, settled: bool) {
        if matches!(self.phase, Phase::Running | Phase::Readback) {
            self.messages.complete(id, content, phase, settled);
        }
    }

    pub fn terminal(&mut self, status: &str, pending: bool) {
        if self.phase == Phase::Running {
            self.phase = match (status, pending) {
                ("completed", true) => Phase::Readback,
                ("completed", false) => Phase::Completed,
                _ => Phase::Stopped,
            };
        }
    }

    /// Neither a turn completion nor an empty iterator proves that all
    /// tools settled. The final ledger read must still match this turn.
    pub fn drain(&mut self, ledger_turn: &str, settled: bool) -> Option<&str> {
        self.finish(settled && self.turn_id == ledger_turn)
    }

    fn finish(&mut self, settled: bool) -> Option<&str> {
        if !settled || self.turn_id.is_empty() || self.messages.unsettled() {
            return None;
        }
        if self.phase == Phase::Readback {
            self.phase = Phase::Completed;
        }
        (self.phase == Phase::Completed).then(|| self.messages.response())
    }

    /// Supersession is independent of whether the next request may start.
    pub fn next_turn(&self, feedback: bool, held: bool) -> Next {
        if self.phase != Phase::Completed || held {
            Next::Hold
        } else if feedback {
            Next::Resume
        } else {
            Next::Review
        }
    }
}

pub fn blocks_follow_up(state: &str) -> bool {
    state == "unknown" || ACTIVE.contains(&state) || WAITING.contains(&state)
}

#[test]
fn only_the_original_turn_can_finish_a_pending_reply() {
    let mut turn = AgentTurn::new("thread".into());
    turn.bind("thread", "turn").unwrap();
    assert!(turn.bind("other", "turn").is_err());
    assert!(turn.bind("thread", "other").is_err());
    turn.delta("msg");
    turn.terminal("completed", true);
    assert_eq!(turn.drain("turn", true), None);
    assert!(!turn.accepts_snapshot("item/completed", "new", "agentMessage", None, None));
    assert!(turn.accepts_snapshot("item/completed", "msg", "agentMessage", None, None));
    assert!(!turn.accepts_snapshot(
        "item/completed",
        "msg",
        "agentMessage",
        None,
        Some("commandExecution")
    ));
    assert_eq!(turn.next_turn(true, false), Next::Hold);
    turn.commit_message("msg", "reply", Some("final_answer"), true);
    assert_eq!(turn.drain("old", true), None);
    assert_eq!(turn.drain("turn", false), None);
    assert_eq!(turn.drain("turn", true), Some("reply"));
    assert_eq!(
        turn.next_turn(true, blocks_follow_up("waiting_approval")),
        Next::Hold
    );
    assert_eq!(
        turn.next_turn(true, blocks_follow_up("completed")),
        Next::Resume
    );
    assert_eq!(
        turn.next_turn(false, blocks_follow_up("completed")),
        Next::Review
    );
}
