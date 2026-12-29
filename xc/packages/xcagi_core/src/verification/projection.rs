//! Codex agent/control/completion.rs routes completion by the original child
//! and parent status. In XCAGI accepting a child can still leave its effect open.
use super::{business_completion, verdict::passed_assignment, Report};
use crate::dimensions::RunData;

pub enum Projection<R> {
    Original,
    Blocked(bool),
    Running(R),
    Delivery(R),
    Admission(R),
    Observed(bool),
}

pub fn enterprise<R: RunData + Report>(
    step: &R,
    trusted: impl FnOnce() -> Result<Option<R>, R::Error>,
) -> Result<bool, R::Error> {
    if !step.attr("tool_id")?.equals("enterprise_cognition")?
        || !step.attr("action")?.equals("plan")?
        || !step.attr("status")?.equals("completed")?
    {
        return Ok(false);
    }
    let Some(report) = trusted()? else {
        return Ok(false);
    };
    if report.text("status", "verified")? {
        if let Some(checks) = report.get("checks")? {
            for check in checks.entries()? {
                let check = check?;
                if check.text("source", "enterprise_authority")?
                    && check.text("status", "passed")?
                {
                    let proof = check.field("evidence")?;
                    if proof.yes("admission_verified")?
                        && proof.no("business_execution_verified")?
                    {
                        return Ok(true);
                    }
                }
            }
        }
    }
    Ok(false)
}

fn employee<R: Report + RunData>(
    run: &R,
    step: &R,
    report: &R,
) -> Result<Option<Projection<R>>, R::Error> {
    let Some(checks) = report.get("checks")? else {
        return Ok(None);
    };
    for check in checks.entries()? {
        let check = check?;
        if passed_assignment(&run.attr("metadata")?, &step.attr("node_id")?, &check)? {
            let proof = check.field("evidence")?;
            if proof.yes("business_effect_verified")? {
                if let Some(data) = proof.object("verified_delivery")? {
                    if business_completion(report)? {
                        return Ok(Some(Projection::Delivery(data)));
                    }
                    break;
                }
            }
        }
    }
    for check in checks.entries()? {
        let check = check?;
        if check.text("source", "canonical_employee_run")? && check.text("status", "passed")? {
            let proof = check.field("evidence")?;
            if proof.text("scope", "task_admission")?
                && proof.text("current_child_status", "waiting_approval")?
                && proof.yes("admission_verified")?
                && proof.no("business_effect_verified")?
            {
                return Ok(Some(Projection::Admission(proof)));
            }
        }
    }
    Ok(None)
}

pub fn project<R: Report + RunData>(
    run: &R,
    step: &R,
    call: &R,
    blocked: bool,
    accepted: impl Fn() -> Result<bool, R::Error>,
    pending: impl FnOnce() -> Result<bool, R::Error>,
    observe: impl Fn(bool) -> Result<bool, R::Error>,
) -> Result<Projection<R>, R::Error> {
    if blocked {
        return Ok(Projection::Blocked(!call.is_null() && pending()?));
    }
    if call.is_null() {
        return Ok(Projection::Original);
    }
    let tool = step.attr("tool_id")?;
    let action = step.attr("action")?;
    let report = call.attr("metadata")?.field("verification")?;
    match (tool.string(), action.string()) {
        (Some("desktop_automation"), Some("open_app")) if accepted()? => {
            for check in report.item("checks")?.entries()? {
                let check = check?;
                let state = check.field("evidence")?;
                if check.text("source", "application_process")?
                    && check.text("status", "passed")?
                    && state.yes("running")?
                {
                    return Ok(Projection::Running(state.item("accessibility_trusted")?));
                }
            }
        }
        (Some("employee"), Some("execute")) if accepted()? => {
            if let Some(out) = employee(run, step, &report)? {
                return Ok(out);
            }
        }
        _ => (),
    }
    if (pending()? || observe(false)?)
        && report.text("status", "verified")?
        && !(tool.equals("enterprise_cognition")? && action.equals("plan")? && observe(true)?)
    {
        return Ok(Projection::Observed(business_completion(&report)?));
    }
    Ok(Projection::Original)
}

pub fn effect<R: Report + RunData>(
    step: &R,
    call: &R,
    accepted: impl Fn() -> Result<bool, R::Error>,
    unknown: impl FnOnce(&R) -> Result<bool, R::Error>,
    projected: impl FnOnce() -> Result<R, R::Error>,
) -> Result<bool, R::Error> {
    if !step.attr("status")?.equals("completed")?
        || call.is_null()
        || !call.attr("status")?.equals("completed")?
        || !call
            .attr("metadata")?
            .field("verification")?
            .text("status", "verified")?
        || !accepted()?
    {
        return Ok(false);
    }
    let out = call.attr("output")?;
    Ok(!unknown(&out)?
        && (step.attr("output")?.yes("success")? && out.yes("success")?
            || projected()?.yes("success")?))
}

#[cfg(feature = "python")]
pub(crate) use host::register;
#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{prelude::*, types::PyType};
    type Obj<'p> = Bound<'p, PyAny>;

    #[pyfunction]
    fn verified_enterprise_plan<'p>(
        run: &Obj<'p>,
        step: &Obj<'p>,
        latest: &Obj<'p>,
        accepted: &Obj<'p>,
    ) -> PyResult<bool> {
        enterprise(step, || {
            let call = latest.call1((run, step))?;
            if call.is_none() || !accepted.call1((run, step, &call))?.is_truthy()? {
                return Ok(None);
            }
            call.getattr("metadata")?.get_item("verification").map(Some)
        })
    }

    #[pyfunction]
    fn verified_projection<'p>(
        run: &Obj<'p>,
        step: &Obj<'p>,
        call: &Obj<'p>,
        blocked: bool,
        accepted: &Obj<'p>,
        steps: &Bound<'p, PyType>,
        observers: (Obj<'p>, Obj<'p>),
    ) -> PyResult<(&'static str, Option<Obj<'p>>)> {
        let output = || call.getattr("output");
        let result = project(
            run,
            step,
            call,
            blocked,
            || accepted.call1((run, step, call))?.is_truthy(),
            || Ok(crate::step::receipt_retention(output()?.cast()?, false, steps)?.0),
            |admission| {
                if admission {
                    observers.1.call1((output()?,))?.is_truthy()
                } else {
                    observers.0.call1((run, step, call))?.is_truthy()
                }
            },
        )?;
        Ok(match result {
            Projection::Original => ("original", None),
            Projection::Blocked(true) => ("pending", None),
            Projection::Blocked(false) => ("unknown", None),
            Projection::Running(v) => ("running", Some(v)),
            Projection::Delivery(v) => ("delivery", Some(v)),
            Projection::Admission(v) => ("admission", Some(v)),
            Projection::Observed(true) => ("completed", None),
            Projection::Observed(false) => ("receipt", None),
        })
    }

    #[pyfunction]
    fn verified_effect<'p>(
        run: &Obj<'p>,
        step: &Obj<'p>,
        call: &Obj<'p>,
        accepted: &Obj<'p>,
        steps: &Bound<'p, PyType>,
        projected: &Obj<'p>,
    ) -> PyResult<bool> {
        effect(
            step,
            call,
            || accepted.call1((run, step, call))?.is_truthy(),
            |output| {
                Ok(crate::outcomes::Outcome::scan(
                    crate::envelopes::python_rows(output.cast()?, steps, true),
                    false,
                    true,
                )?
                .project()
                .2)
            },
            || projected.call1((run, step, call)),
        )
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(verified_enterprise_plan, m)?)?;
        m.add_function(wrap_pyfunction!(verified_projection, m)?)?;
        m.add_function(wrap_pyfunction!(verified_effect, m)?)
    }
}

#[test]
fn acknowledged_child_is_not_a_delivered_effect() {
    use serde_json::json;
    let run = json!({"metadata":{}});
    let step = json!({"node_id":"s","tool_id":"employee","action":"execute","status":"completed"});
    let call = json!({"status":"completed","output":{},"metadata":{"verification":{
        "status":"verified","checks":[{"source":"canonical_employee_run","status":"passed",
        "evidence":{"scope":"task_admission","task_id":"t","current_child_status":"waiting_approval",
        "admission_verified":true,"business_effect_verified":false}}]
    }}});
    let outcome = project(
        &&run,
        &&step,
        &&call,
        false,
        || Ok(true),
        || unreachable!(),
        |_| unreachable!(),
    )
    .unwrap();
    assert!(matches!(outcome,Projection::Admission(data) if data["task_id"]=="t"));
    assert!(!effect(&&step, &&call, || Ok(true), |_| Ok(true), || unreachable!()).unwrap());
    assert!(matches!(
        project(
            &&run,
            &&step,
            &&call,
            true,
            || unreachable!(),
            || Ok(false),
            |_| unreachable!()
        ),
        Ok(Projection::Blocked(false))
    ));
}
