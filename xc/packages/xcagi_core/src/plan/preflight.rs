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

    use crate::{memory_graph::object, outcomes::message, runtime_receipts::attr};
    use pyo3::{
        exceptions::PyValueError,
        types::{PyBool, PyList},
    };

    // A completed non-idempotent action in any earlier revision still belongs
    // to this run. Losing its live registration cannot make it safe to retry.
    #[pyfunction]
    pub(crate) fn plan_reconcile<'p>(
        run: &Obj<'p>,
        reason: &str,
        lookup: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyList>> {
        let py = run.py();
        let mut ids = std::collections::BTreeSet::<String>::new();
        for step in attr!(run, "steps").try_iter()? {
            let step = step?;
            if !attr!(step, "status").eq("completed")? {
                continue;
            }
            let spec = lookup.call1((attr!(step, "tool_id"), attr!(step, "action")))?;
            if !attr!(step, "idempotent").is_truthy()?
                || spec.is_none()
                || !attr!(spec, "idempotent").is(PyBool::new(py, true))
            {
                ids.insert(attr!(step, "step_id").str()?.extract()?);
            }
        }
        if ids.is_empty() {
            return Ok(PyList::empty(py));
        }
        let meta = attr!(run, "metadata").cast_into::<PyDict>()?;
        let state = "manual_reconciliation_required";
        if let Ok(previous) = dict_field!(&meta, "recovery").cast_into::<PyDict>() {
            if dict_field!(&previous, "state").eq(state)? {
                if let Some(old) = previous.get_item("step_ids")? {
                    for item in old.try_iter()? {
                        ids.insert(item?.str()?.extract()?);
                    }
                }
            }
        }
        ids.remove("");
        let saved = PyList::new(py, ids)?;
        let code = if reason.is_empty() {
            "workflow_plan_rejected"
        } else {
            reason
        };
        meta.set_item("non_retryable", true)?;
        meta.set_item(
            "recovery",
            object!(py; state:state,error_code:code,step_ids:&saved),
        )?;
        Ok(saved)
    }

    #[pyfunction]
    pub(crate) fn resume_plan_error<'p>(
        plan: &Obj<'p>,
        active: &Obj<'p>,
        context: &Obj<'p>,
        authorize: &Obj<'p>,
        validate: &Obj<'p>,
    ) -> PyResult<&'static str> {
        Ok(
            match plan_preflight(plan, active, context, authorize, validate)?.0 {
                "" => "",
                "nodes" => "持久化计划与执行步骤不一致，拒绝续跑",
                "call" => "持久化计划参数或依赖已变化，拒绝续跑",
                "denied" => "计划权限复核未通过，拒绝续跑",
                "invalid" => "计划不再符合当前工具注册表或参数契约，拒绝续跑",
                "approvals" => "计划审批节点清单无效，拒绝续跑",
                "policy" => "计划风险或幂等属性与当前工具契约不一致，拒绝续跑",
                _ => return Err(PyValueError::new_err("unexpected plan audit result")),
            },
        )
    }

    type Bindings<'p> = (Bound<'p, PyDict>, Bound<'p, PySet>, Bound<'p, PyDict>);

    // Like Codex tools/registry::fail_before_execution, distinguish refusal
    // before a handler starts from a failed invocation. Keep prior receipts.
    #[pyfunction]
    pub(crate) fn execution_plan<'p>(
        run: &Obj<'p>,
        plan: &Obj<'p>,
        active: &Obj<'p>,
        context: &Bound<'p, PyDict>,
        checks: (Obj<'p>, Obj<'p>, Obj<'p>),
        projection: (Obj<'p>, Obj<'p>),
    ) -> PyResult<Option<Bindings<'p>>> {
        let (authorize, validate, lookup) = checks;
        let py = run.py();
        let run_id = attr!(run, "run_id");
        let rejected = "workflow.graph_rejected";
        let block = |msg: &str| -> PyResult<()> {
            run.setattr("status", "blocked")?;
            run.setattr("error", msg)
        };
        if plan.is_none() || !attr!(plan, "nodes").is_truthy()? {
            block("持久化计划图缺失，拒绝执行")?;
            plan_reconcile(run, "workflow_plan_missing", &lookup)?;
            run.call_method1(
                "add_event",
                (rejected, attr!(run, "error"), object!(py; run_id:run_id)),
            )?;
            return Ok(None);
        }
        let (key, steps, approvals, node, detail) =
            plan_preflight(plan, active, context.as_any(), &authorize, &validate)?;
        let error = || PyValueError::new_err("incomplete plan preflight");
        let data = object!(py; run_id:&run_id);
        let mut audit_message = None;
        let (msg, reason): (String, String) = match key {
            "" => {
                let approved = approvals.ok_or_else(error)?;
                let nodes = PyDict::new(py);
                for item in attr!(plan, "nodes").try_iter()? {
                    let item = item?;
                    nodes.set_item(attr!(item, "node_id"), item)?;
                }
                let ids: Vec<String> = approved
                    .extract::<std::collections::BTreeSet<String>>()?
                    .into_iter()
                    .collect();
                for id in &ids {
                    nodes.as_any().get_item(id)?.setattr("risk", "high")?;
                }
                let (snapshot, hash) = projection;
                let saved = snapshot.call1((plan,))?;
                let evidence = object!(py; run_id:run_id,plan_sha256:hash.call1((&saved,))?,
                    node_count:nodes.len(),execution_started:false,permissions_preflighted:true,
                    approval_required_node_ids:ids);
                run.call_method1(
                    "add_event",
                    (
                        "workflow.plan_audited",
                        "完整计划已通过服务端注册表和参数预检",
                        evidence,
                    ),
                )?;
                attr!(run, "metadata").set_item("plan", saved)?;
                return Ok(Some((steps.ok_or_else(error)?, approved, nodes)));
            }
            "nodes" => (
                "计划图节点与已保存执行步骤不一致，拒绝执行".into(),
                "workflow_node_set_mismatch".into(),
            ),
            "approvals" => (
                "审批计划节点清单无效，拒绝执行".into(),
                "approval_plan_invalid".into(),
            ),
            "invalid" => (
                format!("执行前计划审核未通过：{}", detail.ok_or_else(error)?.str()?),
                "workflow_plan_audit_rejected".into(),
            ),
            "call" | "policy" | "denied" => {
                let node = node.ok_or_else(error)?;
                let id = attr!(node, "node_id");
                data.set_item("node_id", &id)?;
                let step = steps.ok_or_else(error)?.as_any().get_item(&id)?;
                if key == "call" {
                    (
                        "计划节点与已持久化执行步骤不一致，拒绝执行".into(),
                        "workflow_plan_mismatch".into(),
                    )
                } else if key == "policy" {
                    if approvals.ok_or_else(error)?.contains(&id)? {
                        data.set_item("expected_risk", "high")?;
                    } else {
                        data.set_item("expected_risk", attr!(node, "risk"))?;
                    }
                    data.set_item("step_risk", attr!(step, "risk"))?;
                    data.set_item("plan_idempotent", attr!(node, "idempotent"))?;
                    data.set_item("step_idempotent", attr!(step, "idempotent"))?;
                    (
                        "计划风险/幂等策略与持久化执行步骤不一致，拒绝执行".into(),
                        "workflow_policy_mismatch".into(),
                    )
                } else {
                    let denial = detail.ok_or_else(error)?.cast_into::<PyDict>()?;
                    let code = message(&denial, &["error_code"], "tool_permission_denied")?;
                    let msg = message(&denial, &["message"], "权限校验失败")?;
                    block(&msg)?;
                    let tool = attr!(node, "tool_id");
                    let action = attr!(node, "action");
                    let facts = object!(py;tool_id:&tool,action:&action,reason:message(&denial,&["reason"],&code)?,
                       user_id:message(context,&["user_id"],"")?);
                    let status = attr!(step, "status");
                    if status.eq("pending")? || status.eq("waiting_user")? {
                        let output = facts.copy()?;
                        output.update(
                            object!(py;success:false,error_code:&code,message:&msg,task_id:run_id)
                                .as_mapping(),
                        )?;
                        step.setattr("error", &msg)?;
                        step.setattr("output", output)?;
                    }
                    facts.set_item("step_id", attr!(step, "step_id"))?;
                    facts.set_item("execution_started", false)?;
                    run.call_method1("add_event", ("tool.permission_denied", &msg, facts))?;
                    audit_message = Some("完整计划权限预检未通过，未执行任何节点");
                    data.set_item("tool_id", tool)?;
                    data.set_item("action", action)?;
                    data.set_item("error_code", &code)?;
                    (msg, code)
                }
            }
            _ => return Err(error()),
        };
        block(&msg)?;
        let unsafe_steps = plan_reconcile(run, &reason, &lookup)?;
        let event = if key == "nodes" {
            rejected
        } else {
            data.set_item("execution_started", false)?;
            "workflow.plan_audit_rejected"
        };
        data.set_item("reconciliation_required", !unsafe_steps.is_empty())?;
        data.set_item("completed_non_idempotent_step_ids", unsafe_steps)?;
        run.call_method1("add_event", (event, audit_message.unwrap_or(&msg), data))?;
        Ok(None)
    }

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
