//! Codex rollout-trace/model/runtime.rs separates tool identity from visible calls.
//! Repeated arguments alone are diagnostic. Only a repeated verified effect fails.
use crate::{context::View, outcomes::Receipt};
use pyo3::{
    prelude::*,
    types::{PyList, PySet, PyTuple},
};

const CHECKS: [&str; 7] = [
    "original_request_preserved",
    "observation_complete",
    "plan_dependencies_valid",
    "tool_receipts_bound",
    "no_duplicate_write_receipts",
    "original_goal_verified",
    "model_usage_settled",
];
type Verdict = (
    &'static str,
    Option<f64>,
    Vec<&'static str>,
    usize,
    usize,
    usize,
);

#[pyfunction]
fn trace_grade<'py>(
    run: &Bound<'py, PyAny>,
    evidence: (Option<bool>, String, bool),
    verification: &Bound<'py, PyAny>,
    outcome: (bool, bool, bool),
    children: &Bound<'py, PyList>,
    digest: &Bound<'py, PyAny>,
) -> PyResult<Verdict> {
    let py = run.py();
    let (request, observation, plan) = evidence;
    let (goal, settled, succeeded) = outcome;
    let calls = run.getattr("tool_calls")?;
    let ids = PySet::empty(py)?;
    let writes = PySet::empty(py)?;
    let signatures = PySet::empty(py)?;
    let mut effects = 0;
    for call in calls.try_iter()? {
        let call = call?;
        ids.add(call.getattr("call_id")?)?;
        let args = (
            call.getattr("tool_id")?,
            call.getattr("action")?,
            call.getattr("params")?,
        );
        signatures.add(digest.call1((args,))?)?;
        if call.getattr("status")?.eq("completed")? {
            let contract = call.getattr("metadata")?.field("verification_contract")?;
            if contract.no("read_only")? && call.getattr("output")?.yes("success")? {
                writes.add((call.getattr("step_id")?, contract.field("input_sha256")?))?;
                effects += 1;
            }
        }
    }
    let count = calls.len()?;
    let duplicates = effects - writes.len();
    let reused = children.len() - PySet::new(py, children.iter())?.len();
    let verdict = |failed, accepted| match (failed, accepted) {
        (true, _) => "FAIL",
        (_, true) => "PASS",
        _ => "BLOCKED",
    };
    let checks = vec![
        verdict(request == Some(false), request == Some(true)),
        verdict(observation == "FAIL", observation == "PASS"),
        verdict(!plan, true),
        verdict(
            ids.len() != count || verification.field("status")?.eq("failed")?,
            count == 0 && run.getattr("steps")?.len()? == 0 || verification.yes("accepted")?,
        ),
        verdict(duplicates + reused != 0, true),
        verdict(false, goal),
        verdict(false, settled),
    ];
    let passed = checks.iter().filter(|&&v| v == "PASS").count();
    let status = verdict(
        checks.contains(&"FAIL"),
        succeeded && passed == checks.len(),
    );
    let score = (request == Some(true) && observation != "BLOCKED")
        .then(|| (10000. * passed as f64 / checks.len() as f64).round() / 100.);
    Ok((
        status,
        score,
        checks,
        count - signatures.len(),
        duplicates,
        reused,
    ))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("TRACE_CHECKS", PyTuple::new(m.py(), CHECKS)?)?;
    m.add_function(wrap_pyfunction!(trace_grade, m)?)
}
