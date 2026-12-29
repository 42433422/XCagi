#![recursion_limit = "512"]
//! XCAGI native agent runtime rules. See NOTICE for Codex 0.171.0 provenance.
#[cfg(feature = "python")]
use pyo3::prelude::*;
use std::collections::{HashMap, HashSet};

#[cfg(feature = "python")]
macro_rules! dict_field {
    ($row:expr, $key:literal) => {{
        let row = $row;
        row.get_item(pyo3::intern!(row.py(), $key))?
            .unwrap_or_else(|| row.py().None().into_bound(row.py()))
    }};
}

pub mod actionable;
pub mod admission;
pub mod agent_thread;
pub mod agent_turn;
pub mod arguments;
pub mod attention;
pub mod audit;
pub mod breaker;
pub mod complexity;
pub mod condense;
pub mod configuration;
pub mod context;
pub mod continuation;
pub mod contract_samples;
pub mod cost;
pub mod delimited_utf8;
pub mod development;
pub mod diagnostics;
pub mod dialogue;
pub mod dimensions;
pub mod discovery;
pub mod dispatch;
pub mod dispatcher;
pub mod elt_header_matching;
pub mod elt_ledger_evidence;
pub mod elt_row_roles;
pub mod employee;
pub mod employee_catalog;
pub mod employee_spawn;
pub mod employee_wait;
pub mod envelopes;
pub mod evaluation;
pub mod events;
pub mod evolution;
pub mod excel_exact_diff;
pub mod execution;
pub mod executor;
pub mod failure;
pub mod feedback;
pub mod goal_admission;
pub mod goal_receipts;
pub mod hierarchy;
pub mod history;
pub mod host;
pub mod input_schemas;
pub mod learning;
pub mod lifecycle;
pub mod manifest;
pub mod mcp;
pub mod memory;
pub mod memory_graph;
#[cfg(feature = "python")]
mod metric_answer;
pub mod migration;
pub mod model_tools;
pub mod outcomes;
pub mod output_schemas;
pub mod permission;
pub mod persy;
pub mod plan;
pub mod progress;
pub mod projection;
pub mod provider;
pub mod quality;
pub mod queue;
pub mod queue_state;
pub mod recall;
pub mod record;
pub mod recovery;
pub mod relations;
pub mod repair;
pub mod request;
pub mod reverify;
pub mod review_batches;
pub mod review_schedule;
pub mod review_schema;
mod risk;
pub mod rpc;
pub mod run_result;
pub mod runtime_receipts;
pub mod schedule;
mod schema;
pub mod selection;
pub mod stale;
pub mod step;
mod stream;
pub mod stuck;
pub mod subtasks;
pub mod surface;
pub mod task;
pub mod time_budget;
pub mod traffic;
pub mod tutorial;
pub mod verification;
pub mod wire;
pub mod workbook;
pub mod workbook_write;
pub mod workspace;
pub use stream::delta_channel;

fn digest_text(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| matches!(b,b'0'..=b'9'|b'a'..=b'f'))
}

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

/// Identity-only observations. Transport notifications and committed receipts
/// use separate instances so a network event cannot authorize a public reply.
#[derive(Default)]
#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct TurnItems {
    pending: HashMap<String, String>,
    completed: HashSet<String>,
}

#[cfg_attr(feature = "python", pymethods)]
impl TurnItems {
    #[cfg(feature = "python")]
    #[new]
    fn new() -> Self {
        Self::default()
    }

    pub fn start(&mut self, id: &str, kind: &str) {
        if !self.completed.contains(id) && !self.pending.contains_key(id) {
            self.pending.insert(id.to_owned(), kind.to_owned());
        }
    }

    pub fn finish(&mut self, id: &str) -> bool {
        let key = self
            .pending
            .remove_entry(id)
            .map_or_else(|| id.to_owned(), |(key, _)| key);
        self.completed.insert(key)
    }

    #[cfg(feature = "python")]
    fn readback_indices(
        &self,
        expected: &str,
        turn: &Bound<'_, pyo3::types::PyDict>,
    ) -> PyResult<Vec<usize>> {
        recovery::readback(self, expected, turn.as_any())
    }

    pub fn pending_kind(&self, id: &str) -> Option<&str> {
        self.pending.get(id).map(String::as_str)
    }

    pub fn unsettled(&self) -> bool {
        !self.pending.is_empty()
    }
}

#[derive(Default)]
#[cfg_attr(feature = "python", pyclass(module = "xcagi_core"))]
pub struct TurnMessages {
    items: TurnItems,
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
        self.items.start(id, "agentMessage");
    }

    pub fn pending(&self, id: &str) -> bool {
        self.items.pending_kind(id).is_some()
    }

    pub fn unsettled(&self) -> bool {
        self.items.unsettled()
    }

    // Online form of sdk/python/_run.py::_final_assistant_response_from_items:
    // last explicit final wins, otherwise keep the last visible unphased message.
    pub fn complete(&mut self, id: &str, text: &str, phase: Option<&str>, settled: bool) {
        if !self.items.finish(id) {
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

#[cfg(feature = "python")]
#[pymodule]
fn xcagi_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    use pyo3::types::PyFrozenSet;
    m.add("TURN_ENDS", PyFrozenSet::new(m.py(), TURN_ENDS)?)?;
    m.add("ITEM_ENDS", PyFrozenSet::new(m.py(), ITEM_ENDS)?)?;
    m.add_function(wrap_pyfunction!(observation_status, m)?)?;
    lifecycle::register(m)?;
    agent_turn::register(m)?;
    m.add_class::<agent_turn::sampling::Sampling>()?;
    goal_receipts::register(m)?;
    reverify::register(m)?;
    development::register(m)?;
    cost::register(m)?;
    continuation::register(m)?;
    queue_state::register(m)?;
    diagnostics::register(m)?;
    stale::register(m)?;
    failure::register(m)?;
    surface::register(m)?;
    audit::register(m)?;
    dimensions::register(m)?;
    progress::register(m)?;
    run_result::register(m)?;
    arguments::register(m)?;
    schema::validation::register(m)?;
    metric_answer::register(m)?;
    m.add_function(wrap_pyfunction!(review_schema::goal_review_schemas, m)?)?;
    provider::register(m)?;
    executor::register(m)?;
    step::register(m)?;
    dispatcher::register(m)?;
    attention::register(m)?;
    m.add_class::<breaker::BreakerWindow>()?;
    m.add_class::<breaker::BreakerState>()?;
    m.add_function(wrap_pyfunction!(discovery::discovery_order, m)?)?;
    m.add_function(wrap_pyfunction!(discovery::merge_recall, m)?)?;
    m.add_function(wrap_pyfunction!(discovery::dense::descriptor_matches, m)?)?;
    m.add_function(wrap_pyfunction!(discovery::dense::cosine_similarity, m)?)?;
    m.add_class::<discovery::CapabilityLexicon>()?;
    m.add_class::<envelopes::ResultEnvelopes>()?;
    events::register(m)?;
    history::register(m)?;
    evolution::register(m)?;
    traffic::register(m)?;
    configuration::register(m)?;
    m.add_class::<condense::HistoryCuts>()?;
    dialogue::register(m)?;
    persy::register(m)?;
    recall::register(m)?;
    context::register(m)?;
    request::register(m)?;
    model_tools::register(m)?;
    m.add_function(wrap_pyfunction!(actionable::actionable_policy, m)?)?;
    m.add_function(wrap_pyfunction!(actionable::step_guidance, m)?)?;
    m.add_class::<hierarchy::GoalTree>()?;
    hierarchy::register(m)?;
    goal_admission::register(m)?;
    feedback::register(m)?;
    review_batches::register(m)?;
    m.add_function(wrap_pyfunction!(employee_catalog::starter_templates, m)?)?;
    m.add_function(wrap_pyfunction!(tutorial::tutorial_courses, m)?)?;
    m.add_function(wrap_pyfunction!(tutorial::observed_tutorial_execution, m)?)?;
    manifest::register(m)?;
    runtime_receipts::register(m)?;
    wire::register(m)?;
    workspace::register(m)?;
    m.add_class::<rpc::RuntimeRouter>()?;
    selection::register(m)?;
    migration::register(m)?;
    learning::register(m)?;
    quality::register(m)?;
    verification::register(m)?;
    workbook::register(m)?;
    delimited_utf8::register(m)?;
    elt_header_matching::register(m)?;
    elt_row_roles::register(m)?;
    elt_ledger_evidence::register(m)?;
    excel_exact_diff::register(m)?;
    input_schemas::register(m)?;
    mcp::register(m)?;
    permission::register(m)?;
    projection::register(m)?;
    record::register(m)?;
    subtasks::register(m)?;
    execution::register(m)?;
    m.add_function(wrap_pyfunction!(execution::step_disposition, m)?)?;
    m.add_function(wrap_pyfunction!(execution::catalog_receipt_matches, m)?)?;
    m.add_function(wrap_pyfunction!(execution::tool_return, m)?)?;
    m.add_function(wrap_pyfunction!(execution::tool_settlement, m)?)?;
    m.add_function(wrap_pyfunction!(execution::tool_claim_route, m)?)?;
    m.add_function(wrap_pyfunction!(execution::tool_dispatch_route, m)?)?;
    m.add_function(wrap_pyfunction!(execution::tool_failure_policy, m)?)?;
    m.add_function(wrap_pyfunction!(evaluation::compare_complexity, m)?)?;
    complexity::register(m)?;
    review_schedule::register(m)?;
    risk::register(m)?;
    plan::register(m)?;
    repair::register(m)?;
    relations::register(m)?;
    schedule::register(m)?;
    m.add_class::<schedule::WorkflowGate>()?;
    m.add_class::<schedule::WorkflowSchedule>()?;
    stream::register(m)?;
    m.add_function(wrap_pyfunction!(input_schemas::input_schemas, m)?)?;
    m.add_function(wrap_pyfunction!(contract_samples::contract_samples, m)?)?;
    m.add_function(wrap_pyfunction!(contract_samples::default_fixture, m)?)?;
    m.add_function(wrap_pyfunction!(output_schemas::output_schemas, m)?)?;
    time_budget::register(m)?;
    m.add_function(wrap_pyfunction!(schema::clone_contract, m)?)?;
    m.add_function(wrap_pyfunction!(schema::type_matches, m)?)?;
    m.add_function(wrap_pyfunction!(schema::allows_empty_value, m)?)?;
    m.add("TASK_TERMINAL", PyFrozenSet::new(m.py(), task::TERMINAL)?)?;
    m.add("TASK_WAITING", PyFrozenSet::new(m.py(), task::WAITING)?)?;
    m.add_function(wrap_pyfunction!(task::task_transition, m)?)?;
    m.add_function(wrap_pyfunction!(task::receipt_recovery, m)?)?;
    m.add_function(wrap_pyfunction!(task::task_backoff, m)?)?;
    m.add_function(wrap_pyfunction!(task::task_state, m)?)?;
    m.add_function(wrap_pyfunction!(task::adapted_task_transition, m)?)?;
    dispatch::register(m)?;
    m.add_function(wrap_pyfunction!(host::host_services, m)?)?;
    m.add_function(wrap_pyfunction!(host::core_modules, m)?)?;
    m.add_function(wrap_pyfunction!(host::ordered_mod_ids, m)?)?;
    m.add_function(wrap_pyfunction!(host::package_exports, m)?)?;

    outcomes::register(m)?;
    m.add(
        "RETRYABLE_CODES",
        PyFrozenSet::new(m.py(), queue::RETRYABLE)?,
    )?;
    m.add_function(wrap_pyfunction!(queue::queue_claim, m)?)?;
    m.add_function(wrap_pyfunction!(queue::queue_settle, m)?)?;
    m.add_class::<memory::MemoryQuery>()?;
    m.add_function(wrap_pyfunction!(memory::memory_transitions, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_adjust_patterns, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_slot_similarity, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_best_pattern, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_pattern_key, m)?)?;
    m.add_function(wrap_pyfunction!(memory::prior_observation, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_delivery, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_task_issue, m)?)?;
    m.add_function(wrap_pyfunction!(memory_graph::memory_graph, m)?)?;
    m.add_function(wrap_pyfunction!(memory_graph::merge_memory_graph, m)?)?;
    m.add_function(wrap_pyfunction!(memory_graph::persy_strength, m)?)?;
    m.add_function(wrap_pyfunction!(memory::rank_recall, m)?)?;
    m.add_function(wrap_pyfunction!(memory::relation_score, m)?)?;
    m.add_function(wrap_pyfunction!(memory::exact_identifiers, m)?)?;
    m.add_function(wrap_pyfunction!(memory::exact_matches, m)?)?;
    m.add_function(wrap_pyfunction!(memory::table_batches, m)?)?;
    m.add_class::<TurnItems>()?;
    m.add_class::<TurnMessages>()?;
    m.add_function(wrap_pyfunction!(stuck::detect_tool_loop, m)?)?;
    admission::register(m)?;
    agent_thread::register(m)?;
    employee::register(m)?;
    employee_spawn::register(m)?;
    employee_wait::register(m)?;
    m.add(
        "WORKFORCE_DEFAULTS_JSON",
        employee_catalog::WORKFORCE_DEFAULTS,
    )?;
    m.add("GOAL_INSTRUCTIONS", employee_catalog::goal_instructions())?;
    m.add_function(wrap_pyfunction!(employee_catalog::intent_catalog, m)?)?;
    m.add("EMPLOYEE_TOOLS_JSON", employee_catalog::TOOLS)?;
    m.add_function(wrap_pyfunction!(employee_catalog::employee_models, m)?)?;
    m.add_function(wrap_pyfunction!(recovery::python::project_notice, m)?)?;
    m.add_class::<recovery::Compaction>()?;
    m.add_function(wrap_pyfunction!(recovery::python::notice_scope, m)?)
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
