//! A turn follows Codex session/turn.rs: drain observations before advancing,
//! and let new input supersede an answer. Only the host can attest a receipt.
use crate::TurnMessages;

#[cfg(feature = "python")]
mod host;
pub mod sampling;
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
    Ready,
    Running,
    Readback,
    Completed,
    Drained,
    Reviewing,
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
    attempt: usize,
    limit: usize,
}

impl AgentTurn {
    pub fn new(thread: String) -> Self {
        Self {
            thread,
            turn_id: String::new(),
            phase: Phase::Running,
            messages: TurnMessages::default(),
            attempt: 1,
            limit: 1,
        }
    }

    /// Start an execution on one thread. The durable admission check still
    /// runs on every iteration, including when resuming a previous checkpoint.
    pub fn session(thread: String, execution: usize, repair: usize) -> Self {
        Self {
            attempt: 0,
            limit: execution.saturating_add(repair),
            phase: Phase::Ready,
            ..Self::new(thread)
        }
    }

    pub fn begin(&mut self) -> Result<Option<usize>, &'static str> {
        if self.phase != Phase::Ready {
            return Ok(None);
        }
        if self.attempt >= self.limit {
            self.phase = Phase::Stopped;
            return Err("react_repair_budget_exhausted");
        }
        self.attempt += 1;
        self.phase = Phase::Running;
        self.turn_id.clear();
        self.messages = TurnMessages::default();
        Ok(Some(self.attempt))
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
        if matches!(self.phase, Phase::Readback | Phase::Completed) {
            self.phase = Phase::Drained;
        }
        (self.phase == Phase::Drained).then(|| self.messages.response())
    }

    /// Supersession is independent of whether the next request may start.
    pub fn next_turn(&mut self, feedback: bool, held: bool) -> Next {
        if self.phase != Phase::Drained {
            return Next::Hold;
        }
        if held {
            self.phase = Phase::Stopped;
            Next::Hold
        } else if feedback {
            self.phase = Phase::Ready;
            Next::Resume
        } else {
            self.phase = Phase::Reviewing;
            Next::Review
        }
    }

    /// Never consume an allowance for a raw SQL refusal. The admission
    /// callback writes to the same SQL checkpoint as model verification.
    pub fn direct<E>(
        &mut self,
        numeric: bool,
        missing_file: bool,
        needs_evidence: bool,
        raw_sql: bool,
        reserve: impl FnOnce(bool) -> Result<bool, E>,
    ) -> Result<&'static str, E> {
        if self.phase != Phase::Reviewing {
            return Ok("hold");
        }
        let action = if numeric {
            if self.repair(reserve(false)?) {
                "correct"
            } else {
                "numeric_conflict"
            }
        } else if needs_evidence && raw_sql {
            "raw_sql_refused"
        } else if (needs_evidence || missing_file) && self.repair(reserve(true)?) {
            "request_evidence"
        } else if needs_evidence {
            "tool_evidence_missing"
        } else {
            "deliver"
        };
        if self.phase == Phase::Reviewing && action != "deliver" {
            self.phase = Phase::Stopped;
        }
        Ok(action)
    }

    pub fn recovery<'a>(
        &mut self,
        channel: &'a str,
        duplicate: bool,
        unchanged_business: bool,
    ) -> Option<&'a str> {
        let channel = crate::progress::recovery(channel, duplicate, unchanged_business)?;
        self.repair(true).then_some(channel)
    }

    /// Only consult the durable repair checkpoint after a negative review.
    /// A late result cannot revive a stopped or already resumed execution.
    pub fn compensate<T, E>(
        &mut self,
        verdict: &str,
        read: impl FnOnce() -> Result<Option<T>, E>,
    ) -> Result<Option<T>, E> {
        if self.phase != Phase::Reviewing {
            return Ok(None);
        }
        let feedback = if verdict == "needs_work" {
            read()?
        } else {
            None
        };
        self.repair(feedback.is_some());
        Ok(feedback)
    }

    /// A compensation is legal only once and only for the inspected answer.
    fn repair(&mut self, authorized: bool) -> bool {
        if self.phase != Phase::Reviewing {
            return false;
        }
        self.phase = if authorized {
            Phase::Ready
        } else {
            Phase::Stopped
        };
        authorized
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
    assert_eq!(turn.next_turn(true, false), Next::Hold);
    assert!(!turn.repair(true));
}

#[test]
fn continuation_requires_drained_evidence_and_preserves_budget() {
    let mut turn = AgentTurn::session("thread".into(), 2, 1);
    for i in 1..=3 {
        assert_eq!(turn.begin(), Ok(Some(i)));
        assert!(turn.turn_id().is_empty());
        assert_eq!(turn.begin(), Ok(None));
        turn.bind("thread", &i.to_string()).unwrap();
        turn.terminal("completed", false);
        assert_eq!(turn.next_turn(true, false), Next::Hold);
        assert_eq!(turn.drain(&i.to_string(), true), Some(""));
        if i == 1 {
            assert_eq!(turn.next_turn(true, false), Next::Resume);
        } else {
            assert_eq!(turn.next_turn(false, false), Next::Review);
            if i == 2 {
                assert_eq!(turn.recovery("reply", false, true), Some("reply"));
            } else {
                assert_eq!(
                    turn.compensate("needs_work", || Ok::<_, ()>(Some("retry"))),
                    Ok(Some("retry"))
                );
                assert_eq!(
                    turn.compensate("needs_work", || -> Result<Option<()>, ()> { panic!() }),
                    Ok(None)
                );
            }
        }
        assert!(!turn.repair(true));
    }
    assert_eq!(turn.begin(), Err("react_repair_budget_exhausted"));
    assert_eq!(turn.begin(), Ok(None));
}

#[test]
fn refusals_do_not_spend_retries_or_reopen_a_settled_turn() {
    let mut turn = AgentTurn::session("t".into(), 2, 0);
    for i in 1..=2 {
        assert_eq!(turn.begin(), Ok(Some(i)));
        turn.bind("t", "x").unwrap();
        turn.terminal("completed", false);
        turn.drain("x", true);
        assert_eq!(turn.next_turn(false, false), Next::Review);
        let decision = turn.direct(false, false, true, i == 2, |evidence| {
            assert!(i == 1 && evidence);
            Ok::<_, ()>(true)
        });
        assert_eq!(
            decision,
            Ok(if i == 1 {
                "request_evidence"
            } else {
                "raw_sql_refused"
            })
        );
        assert_eq!(
            turn.direct(false, true, false, false, |_| -> Result<bool, ()> {
                panic!()
            }),
            Ok("hold")
        );
    }
    assert_eq!(turn.begin(), Ok(None));
}

#[test]
fn direct_delivery_keeps_review_open_for_compensation() {
    let mut turn = AgentTurn::session("t".into(), 2, 0);
    assert_eq!(turn.begin(), Ok(Some(1)));
    turn.bind("t", "x").unwrap();
    turn.terminal("completed", false);
    turn.drain("x", true);
    assert_eq!(turn.next_turn(false, false), Next::Review);
    assert_eq!(
        turn.direct(false, false, false, false, |_| -> Result<bool, ()> {
            panic!()
        }),
        Ok("deliver")
    );
    assert_eq!(
        turn.compensate("needs_work", || Ok::<_, ()>(Some("retry"))),
        Ok(Some("retry"))
    );
    assert_eq!(
        turn.compensate("needs_work", || -> Result<Option<()>, ()> { panic!() }),
        Ok(None)
    );
    assert_eq!(turn.begin(), Ok(Some(2)));
}
