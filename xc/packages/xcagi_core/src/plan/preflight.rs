//! Codex tools/registry.rs checks for denial again after hooks and review.
//! The XCAGI unit of authorization is the entire graph, including later writes.
use super::{required, same_call, Record};

#[derive(Debug, PartialEq)]
pub enum Audit<R, A> {
    Changed(R),
    Denied(R, R),
    Invalid(R),
    InvalidApprovals,
    Policy(R, A),
    Ready(A),
}

fn matches_policy<R: Record>(node: &R, step: &R, approved: bool) -> Result<bool, R::Error> {
    let risk = required!(step, "risk");
    Ok((if approved {
        risk.equals("high")?
    } else {
        !risk.different(&required!(node, "risk"))?
    }) && !required!(step, "idempotent").different(&required!(node, "idempotent"))?)
}

/// Inputs are one-to-one bindings in declaration order. Contract lookup may
/// refresh risk and idempotency, but may never silently rewrite a bound call.
pub fn audit<R: Record, A>(
    pairs: &[(R, R)],
    mut denial: impl FnMut(&R, &R) -> Result<Option<R>, R::Error>,
    validate: impl FnOnce() -> Result<Option<R>, R::Error>,
    approvals: impl FnOnce() -> Result<Option<A>, R::Error>,
    mut approved: impl FnMut(&A, &R) -> Result<bool, R::Error>,
) -> Result<Audit<R, A>, R::Error> {
    for (node, step) in pairs {
        if !same_call(node, step)? {
            return Ok(Audit::Changed(node.clone()));
        }
    }
    for (node, step) in pairs {
        if node
            .attribute("tool_id")?
            .is_some_and(|v| v.string() == Some("clarify"))
            && node
                .attribute("action")?
                .is_some_and(|v| v.string() == Some("ask"))
        {
            continue;
        }
        if let Some(reason) = denial(node, step)? {
            return Ok(Audit::Denied(node.clone(), reason));
        }
    }
    if let Some(error) = validate()? {
        return Ok(Audit::Invalid(error));
    }
    let Some(ids) = approvals()? else {
        return Ok(Audit::InvalidApprovals);
    };
    for (node, step) in pairs {
        if !same_call(node, step)? {
            return Ok(Audit::Changed(node.clone()));
        }
        if !matches_policy(node, step, approved(&ids, node)?)? {
            return Ok(Audit::Policy(node.clone(), ids));
        }
    }
    Ok(Audit::Ready(ids))
}

#[cfg(feature = "python")]
pub(super) mod python {
    use super::super::{plan_approvals, plan_bindings};
    use super::{audit, Audit};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PySet},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    type Ticket<'p> = (
        &'static str,
        Option<Bound<'p, PyDict>>,
        Option<Bound<'p, PySet>>,
        Option<Obj<'p>>,
        Option<Obj<'p>>,
    );

    #[pyfunction]
    pub(crate) fn plan_preflight<'p>(
        plan: &Obj<'p>,
        active: &Obj<'p>,
        context: &Obj<'p>,
        authorize: &Obj<'p>,
        validate: &Obj<'p>,
    ) -> PyResult<Ticket<'p>> {
        let py = plan.py();
        let nodes = plan.getattr(intern!(py, "nodes"))?;
        let mismatch = ("nodes", None, None, None, None);
        let Some(index) = plan_bindings(&nodes, active)? else {
            return Ok(mismatch);
        };
        let id = intern!(py, "node_id");
        let mut pairs = Vec::with_capacity(index.len());
        for node in nodes.try_iter()? {
            let node = node?;
            let step = index.as_any().get_item(node.getattr(id)?)?;
            pairs.push((node, step));
        }
        let outcome = audit(
            &pairs,
            |node, step| {
                let denied = authorize.call1((
                    node.getattr(intern!(py, "tool_id"))?,
                    node.getattr(intern!(py, "action"))?,
                    context,
                    step.getattr(intern!(py, "params"))?,
                ))?;
                Ok((!denied.is_none()).then_some(denied))
            },
            || {
                let error = validate.call0()?;
                Ok(error.is_truthy()?.then_some(error))
            },
            || plan_approvals(plan.getattr("metadata")?.cast()?, Some(&index)),
            |ids, node| ids.contains(node.getattr(id)?),
        )?;
        let (key, approvals, node, detail) = match outcome {
            Audit::Changed(node) => ("call", None, Some(node), None),
            Audit::Denied(node, why) => ("denied", None, Some(node), Some(why)),
            Audit::Invalid(error) => ("invalid", None, None, Some(error)),
            Audit::InvalidApprovals => ("approvals", None, None, None),
            Audit::Policy(node, ids) => ("policy", Some(ids), Some(node), None),
            Audit::Ready(ids) => {
                // A callback must not swap a node under an already checked ID.
                let now = plan.getattr(intern!(py, "nodes"))?;
                if now.len()? != pairs.len() || active.len()? != index.len() {
                    return Ok(mismatch);
                }
                for (i, (_, original)) in index.iter().enumerate() {
                    if !active.get_item(i)?.is(&original) {
                        return Ok(mismatch);
                    }
                }
                for (i, (node, step)) in pairs.iter().enumerate() {
                    if !now.get_item(i)?.is(node)
                        || !node.getattr(id)?.eq(step.getattr(id)?)?
                        || !index
                            .get_item(node.getattr(id)?)?
                            .is_some_and(|s| s.is(step))
                    {
                        return Ok(mismatch);
                    }
                }
                ("", Some(ids), None, None)
            }
        };
        Ok((key, Some(index), approvals, node, detail))
    }
}

#[test]
fn all_bindings_precede_live_authority_and_contract_review() {
    use serde_json::json;
    let read = json!({"node_id":"r","tool_id":"customers","action":"query",
        "depends_on":[],"params":{},"risk":"low","idempotent":true});
    let mut changed = read.clone();
    changed["params"] = json!({"target":"other"});
    let bad = audit(
        &[(&read, &read), (&read, &changed)],
        |_, _| panic!(),
        || panic!(),
        || Ok(Some(())),
        |_, _| panic!(),
    )
    .unwrap();
    assert_eq!(bad, Audit::Changed(&read));
    let denied = audit(
        &[(&read, &read)],
        |_, _| Ok(Some(&changed)),
        || panic!(),
        || Ok(Some(())),
        |_, _| panic!(),
    )
    .unwrap();
    assert_eq!(denied, Audit::Denied(&read, &changed));
    for needs_review in [false, true] {
        let result = audit(
            &[(&read, &read)],
            |_, _| Ok(None),
            || Ok(None),
            || Ok(Some(())),
            |_, _| Ok(needs_review),
        )
        .unwrap();
        assert_eq!(
            result,
            if needs_review {
                Audit::Policy(&read, ())
            } else {
                Audit::Ready(())
            }
        );
    }
}
