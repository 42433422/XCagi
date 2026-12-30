//! Codex tools/parallel.rs separates admission from interruption. Here the
//! original worker and I/O evidence also fence retries of business mutations.
pub mod process;
use crate::execution::{tool_return, tool_settlement};

/// Cleanup has precedence unless the worker exited early. Never turn a
/// resource failure into a known refusal once the start signal was released.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn worker_disposition(
    clean: bool,
    early_exit: bool,
    resource: bool,
    received: bool,
    armed: bool,
) -> &'static str {
    match () {
        _ if !clean && !early_exit => "tool_cleanup_failed",
        _ if resource => "resource",
        _ if received => "receipt",
        _ if !armed => "tool_worker_not_started",
        _ if early_exit => "tool_worker_exited",
        _ => "tool_worker_incomplete",
    }
}

/// A provider refusal excludes only its own outcome from the uncertainty
/// check. The original nested I/O evidence remains authoritative.
#[derive(Debug, PartialEq, Eq)]
pub enum Receipt {
    Normalize,
    KeepUnknown,
    Interrupted(&'static str),
}

pub fn receipt<E>(
    timely: bool,
    returned: bool,
    uncertain_io: bool,
    http_timeout: bool,
    code: Option<&str>,
    unresolved: impl FnOnce(bool) -> Result<bool, E>,
) -> Result<Receipt, E> {
    let outcome = tool_return(timely, !returned || uncertain_io, http_timeout, code);
    if !matches!(outcome, "receipt" | "query_refusal") {
        return Ok(Receipt::Interrupted(outcome));
    }
    Ok(if unresolved(outcome == "query_refusal")? {
        Receipt::KeepUnknown
    } else {
        Receipt::Normalize
    })
}

/// The step action may differ from the resolved operation. Only the host
/// attests a stale desktop observation or an employee lookup refusal.
pub struct Settlement<'a> {
    pub tool: &'a str,
    pub action: &'a str,
    pub operation: &'a str,
    pub read_only: bool,
    pub success: bool,
    pub stale: bool,
    /// None means uncertain, otherwise (admitted, wait, reconcile, lost).
    pub retention: Option<(bool, &'a str, bool, bool)>,
}

impl Settlement<'_> {
    /// Check interruption again after the live readback. A new I/O failure
    /// cannot be erased by a valid admission or a known no-effect receipt.
    pub fn resolve<T, E>(
        &self,
        mut interrupted: impl FnMut() -> Result<bool, E>,
        attest: impl FnOnce() -> Result<Option<T>, E>,
    ) -> Result<(Option<T>, bool), E> {
        let target = (self.tool, self.action);
        let verify = match target {
            ("desktop_automation", "computer_execute") => {
                self.retention.is_some() && self.stale && !interrupted()?
            }
            ("employee", _) => matches!(self.operation, "execute" | "context") && !self.success,
            _ => false,
        };
        let proof = if verify { attest()? } else { None };
        let admitted =
            proof.is_some() || self.success && target == ("enterprise_cognition", "plan");
        let facts = self.retention.and_then(|(pending, wait, reconcile, lost)| {
            (!pending).then_some((wait, "", lost, reconcile))
        });
        let preserve = tool_settlement(
            interrupted()? || self.retention.is_none(),
            admitted,
            self.read_only,
            self.success,
            facts,
        ) == "preserve";
        Ok((proof, preserve))
    }
}

/// Project each absolute retry deadline onto the original monotonic clock.
/// File workers use the inherited ceiling beyond their initial dispatch.
pub fn deadline<E>(
    started: f64,
    timeout: f64,
    inherited: f64,
    retries: impl Iterator<Item = Result<Option<f64>, E>>,
    mut clock: impl FnMut() -> Result<f64, E>,
) -> Result<Option<(f64, f64)>, E> {
    let mut ceiling = started + inherited;
    for retry in retries {
        let Some(at) = retry?.filter(|at| at.is_finite()) else {
            return Ok(None);
        };
        ceiling = ceiling.min(started + at - clock()?);
    }
    Ok(Some(((started + timeout).min(ceiling), ceiling)))
}

/// Rebind an employee action to exactly one persisted node before dispatch.
/// Codex resume also uses the original parent. A matching node alone cannot
/// confer the authority of another step, employee, or workspace.
pub fn employee_call<R: crate::plan::Record>(
    run: &R,
    ctx: &R,
    source: &R,
    validate: impl FnOnce(&R) -> Result<bool, R::Error>,
    digest: impl FnOnce(&R) -> Result<R, R::Error>,
) -> Result<bool, R::Error> {
    use crate::plan::required;
    let metadata = required!(run, "metadata");
    let plan = metadata.field("plan")?;
    let binding = plan.field("metadata")?;
    let (id, node) = (ctx.field("step_id")?, ctx.field("node_id")?);
    let steps = required!(run, "steps");
    let Some(rows) = steps.list() else {
        return Ok(false);
    };
    let mut bound = None;
    for step in rows {
        let matches = required!(step, "step_id").same(&id)?;
        if matches != required!(step, "node_id").same(&node)?
            || (matches && bound.replace(step).is_some())
        {
            return Ok(false);
        }
    }
    let Some(step) = bound else { return Ok(false) };
    Ok(validate(&step)?
        && binding.field("source")?.same(source)?
        && metadata.field("plan_sha256")?.same(&digest(&plan)?)?
        && binding
            .field("employee_id")?
            .same(&ctx.field("employee_id")?)?
        && binding
            .field("employee_gate_contract")?
            .same(&ctx.field("_employee_gate_contract")?)?)
}

#[cfg(feature = "python")]
pub(crate) use python::register;

#[cfg(feature = "python")]
mod python {
    use super::*;
    use crate::{
        memory_graph::object,
        runtime_receipts::{attr, unknown_output},
        step::receipt_retention,
        verification::{flag, text, Row},
    };
    use pyo3::{
        intern,
        prelude::*,
        types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString},
    };

    // Codex shell_environment::create_env filters inherited names before spawn.
    // Keep XCAGI's own configuration and preserve opaque OS values verbatim.
    #[pyfunction]
    fn worker_environment<'py>(source: &Row<'py>) -> PyResult<Row<'py>> {
        const BLOCKED: [&str; 6] = [
            "TOKEN",
            "SECRET",
            "PASSWORD",
            "API_KEY",
            "PRIVATE_KEY",
            "COOKIE",
        ];
        let py = source.py();
        let result = PyDict::new(py);
        for (key, value) in source.iter() {
            let upper = key.call_method0(intern!(py, "upper"))?;
            let name = upper.cast::<PyString>()?.to_string_lossy();
            if name.starts_with("XCAGI_") || !BLOCKED.iter().any(|part| name.contains(part)) {
                result.set_item(key, value)?;
            }
        }
        Ok(result)
    }

    // Only an accepted, drained receipt may reach the host's invocation budget.
    #[pyfunction]
    fn worker_interruption<'py>(
        py: Python<'py>,
        clean: bool,
        early_exit: bool,
        armed: bool,
        received: bool,
        resource: Option<Witnesses<'py>>,
    ) -> PyResult<Option<Row<'py>>> {
        let status = worker_disposition(clean, early_exit, resource.is_some(), received, armed);
        let result = match (status, resource) {
            ("receipt", _) => return Ok(None),
            ("resource", Some((code, limit, rss))) => {
                let outcome = if armed { "unknown" } else { "not_started" };
                object!(py; success: false, error_code: code, retryable: false, outcome: outcome,
                    execution_status: outcome, reconciliation_required: armed,
                    memory_limit_bytes: limit, observed_rss_bytes: rss)
            }
            ("tool_worker_not_started", _) => {
                object!(py; success: false, error_code: status, retryable: false)
            }
            _ => object!(py; outcome: "unknown", error_code: status, retryable: false),
        };
        Ok(Some(result))
    }

    #[pyfunction]
    fn executor_employee_call<'py>(
        run: &Value<'py>,
        ctx: &Value<'py>,
        source: &Value<'py>,
        request: (Value<'py>, Value<'py>, Value<'py>),
        validate: &Value<'py>,
        digest: &Value<'py>,
    ) -> PyResult<bool> {
        let (tool, action, params) = &request;
        employee_call(
            run,
            ctx,
            source,
            |step| {
                let raw = attr!(step, "params");
                let call = validate.call1((attr!(step, "tool_id"), attr!(step, "action"), &raw))?;
                let normalized = attr!(call, "normalized_params");
                Ok(attr!(call, "ok").is_truthy()?
                    && attr!(call, "tool_id").eq(tool)?
                    && attr!(call, "action").eq(action)?
                    && (if normalized.is_truthy()? {
                        normalized
                    } else {
                        raw
                    })
                    .eq(params)?)
            },
            |plan| digest.call1((plan,)),
        )
    }

    #[pyfunction]
    fn executor_deadline(
        started: f64,
        timeout: f64,
        inherited: f64,
        history: &Value<'_>,
        clock: &Value<'_>,
    ) -> PyResult<Option<(f64, f64)>> {
        let retries = history.try_iter()?.filter_map(|item| {
            let repair = match item {
                Ok(row) => row,
                Err(err) => return Some(Err(err)),
            };
            let get = |field| repair.call_method1(intern!(history.py(), "get"), (field,));
            match get("source").and_then(|v| v.eq("tool_spec.automatic_retry")) {
                Ok(false) => None,
                Err(e) => Some(Err(e)),
                Ok(true) => Some(get("deadline_at").and_then(|value| {
                    if !value.is_instance_of::<PyBool>()
                        && (value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>())
                    {
                        value.extract().map(Some)
                    } else {
                        Ok(None)
                    }
                })),
            }
        });
        deadline(started, timeout, inherited, retries, || {
            clock.call0()?.extract()
        })
    }

    /// None means the host may use its normalized receipt after live rechecks.
    /// Preserve the original evidence, including objects that cannot be serialized.
    #[pyfunction]
    fn executor_receipt<'py>(
        result: &Bound<'py, PyAny>,
        io: &Bound<'py, PyList>,
        timely: bool,
        returned: bool,
        steps: &Bound<'py, PyAny>,
        unknown: &Row<'py>,
        messages: &Row<'py>,
    ) -> PyResult<Option<Row<'py>>> {
        let py = result.py();
        let receipt = result.cast::<PyDict>().ok();
        let code = receipt
            .map(|row| row.call_method1(intern!(py, "get"), ("error_code",)))
            .transpose()?;
        let token = code.as_ref().map(|v| v.extract().unwrap_or_default());
        let mut timeout = false;
        if timely {
            for item in io.iter() {
                let kind = item.call_method1(intern!(py, "get"), ("kind",))?;
                if kind.eq("http_timeout")? {
                    timeout = true;
                    break;
                }
            }
        }
        let decision = super::receipt(
            timely,
            returned,
            !io.is_empty(),
            timeout,
            token,
            |query_refusal| {
                let mut evidence = result.clone();
                if query_refusal {
                    let copy = result.cast::<PyDict>()?.copy()?;
                    copy.set_item("outcome", py.None())?;
                    evidence = copy.into_any();
                }
                unknown_output(&evidence, steps)
            },
        )?;
        let outcome = match decision {
            Receipt::Normalize => return Ok(None),
            Receipt::KeepUnknown => {
                let out = result.cast::<PyDict>()?.copy()?;
                out.update(unknown.as_mapping())?;
                return Ok(Some(out));
            }
            Receipt::Interrupted(code) => code,
        };
        let out = unknown.copy()?;
        out.set_item("error_code", outcome)?;
        out.set_item(
            "reconciliation_evidence",
            receipt.cloned().unwrap_or_else(|| PyDict::new(py)),
        )?;
        out.set_item("io_reconciliation", io)?;
        out.set_item("message", messages.as_any().get_item(outcome)?)?;
        Ok(Some(out))
    }

    type Value<'py> = Bound<'py, PyAny>;
    type Witnesses<'py> = (Value<'py>, Value<'py>, Value<'py>);

    #[pyfunction(signature = (failure, exception_type, category=None))]
    fn executor_failure<'py>(
        failure: &Row<'py>,
        exception_type: &str,
        category: Option<&str>,
    ) -> PyResult<Row<'py>> {
        use crate::execution::tool_failure_policy;
        let py = failure.py();
        let out = if let Some(category) = category {
            let field = |key: &str| failure.as_any().get_item(key)?.extract::<bool>();
            let reconcile = field("reconciliation_required")?;
            let (code, strategy, stop) =
                tool_failure_policy(category, field("retryable")?, reconcile);
            if stop {
                failure.set_item("retryable", false)?;
                failure.set_item("recovery_action", "stop")?;
            }
            object!(py; success: false, error_code: code, message: "工具执行失败",
                exception_type: exception_type, failure_category: if reconcile { "unknown_side_effects" } else { category },
                recovery_strategy: strategy)
        } else {
            object!(py; success: false, error_code: "tool_exception", error_type: exception_type, message: "工具执行失败")
        };
        out.update(failure.as_mapping())?;
        Ok(out)
    }

    #[pyfunction]
    fn executor_unknown(result: &Row<'_>, steps: &Value<'_>) -> PyResult<bool> {
        if unknown_output(result.as_any(), steps)? {
            return Ok(true);
        }
        let code = dict_field!(result, "error_code");
        Ok(code.is_truthy()?
            && code
                .str()?
                .call_method0(intern!(code.py(), "lower"))?
                .contains("unknown")?)
    }

    // Preserve an adapter's explicit retry refusal, even for HTTP 429 or 503.
    fn http_failure(output: &Row<'_>) -> PyResult<Option<(&'static str, bool)>> {
        use pyo3::exceptions::{PyTypeError, PyValueError};
        let py = output.py();
        let status = intern!(py, "status_code");
        let http = intern!(py, "http_status");
        let raw = if output.is_exact_instance_of::<PyDict>() {
            match output.get_item(status)? {
                Some(value) => value,
                None => match output.get_item(http)? {
                    Some(value) => value,
                    None => return Ok(None),
                },
            }
        } else {
            let get = intern!(py, "get");
            output.call_method1(get, (status, output.call_method1(get, (http,))?))?
        };
        if raw.is_none() || raw.eq("")? {
            return Ok(None);
        }
        match py.get_type::<PyInt>().call1((raw,)) {
            Ok(code) => crate::permission::tool_http_error(code.cast()?),
            Err(e)
                if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) =>
            {
                Ok(None)
            }
            Err(e) => Err(e),
        }
    }

    // The original deadline wins over cancellation. As in Codex run_attempt,
    // this check precedes dispatch and cannot settle a previous attempt.
    #[pyfunction]
    fn executor_interruption<'py>(
        context: &Value<'py>,
        clock: &Value<'py>,
        messages: &Row<'py>,
    ) -> PyResult<Option<Row<'py>>> {
        let py = context.py();
        let get = |key| context.call_method1(intern!(py, "get"), (key,));
        let deadline = get("deadline_monotonic")?;
        if (deadline.is_instance_of::<PyInt>() || deadline.is_instance_of::<PyFloat>())
            && clock.call0()?.extract::<f64>()? > deadline.extract::<f64>()?
        {
            let code = tool_return(false, false, false, None);
            return Ok(Some(
                object!(py; success: false, error_code: code, outcome: "unknown",
                retryable: false, execution_status: "timeout", message: messages.as_any().get_item(code)?),
            ));
        }
        if get("cancel_requested")?.is(PyBool::new(py, true)) {
            return Ok(Some(
                object!(py; success: false, error_code: "tool_cancelled", retryable: false,
                execution_status: "cancelled", message: "工具调用已取消"),
            ));
        }
        Ok(None)
    }

    #[pyfunction]
    fn executor_validation_failure<'py>(check: &Value<'py>) -> PyResult<Row<'py>> {
        Ok(
            object!(check.py(); success: false, error_code: attr!(check, "error_code"),
            message: attr!(check, "message"), tool_id: attr!(check, "tool_id"), action: attr!(check, "action")),
        )
    }

    /// Classify the original return before schema diagnostics replace its evidence.
    /// Only an uninterrupted, certain read can release a malformed receipt.
    #[pyfunction]
    fn executor_output<'py>(
        output: &Value<'py>,
        tool: &Bound<'py, PyString>,
        action: &Bound<'py, PyString>,
        read_only: bool,
        steps: &Value<'py>,
        unresolved: &Row<'py>,
        witnesses: Witnesses<'py>,
    ) -> PyResult<Row<'py>> {
        use crate::{
            envelopes::python_rows, outcomes::Outcome,
            permission::turn::reject_empty_business_result,
        };
        let (recover, validate, interrupted) = witnesses;
        let py = output.py();
        let Ok(output) = output.cast::<PyDict>() else {
            let result = unresolved.copy()?;
            result.set_item("error_code", "tool_result_not_object")?;
            result.set_item("message", "工具返回值必须是 object")?;
            result.set_item("tool_id", tool)?;
            result.set_item("action", action)?;
            result.set_item("raw_result_type", output.get_type().name()?)?;
            return Ok(result);
        };
        let mut result = output.clone();
        if let Some((code, retry)) = http_failure(output)? {
            result = output.copy()?;
            result.set_item("success", false)?;
            result.set_item("error_code", code)?;
            result.set_item("retryable", retry && !flag(output, "retryable", false)?)?;
            result.update(recover.call1((&result,))?.cast()?)?;
        }
        if let Some(empty) = reject_empty_business_result(
            &result,
            if read_only { "read" } else { action.extract()? },
        )? {
            empty.set_item("outcome", "unknown")?;
            empty.set_item("reconciliation_required", true)?;
            result = empty;
        }
        let check = validate.call1((tool, action, &result))?;
        if attr!(check, "ok").is_truthy()? {
            return Ok(result);
        }
        let retain = !read_only
            || interrupted.call0()?.is_truthy()?
            || executor_unknown(&result, steps)?
            || Outcome::scan(python_rows(&result, steps.cast()?, false), false, false)?
                .project()
                .3;
        let keys = PyList::empty(py);
        for key in result.keys() {
            keys.append(key.str()?)?;
        }
        keys.sort()?;
        let message = dict_field!(&result, "message");
        let failure = executor_validation_failure(&check)?;
        failure.set_item("raw_success", dict_field!(&result, "success"))?;
        let detail = if message.is_truthy()? {
            message
        } else {
            dict_field!(&result, "error")
        };
        failure.set_item("raw_message", detail)?;
        failure.set_item("raw_error_code", dict_field!(&result, "error_code"))?;
        failure.set_item("output_keys", keys)?;
        if retain {
            failure.update(unresolved.as_mapping())?;
        }
        Ok(failure)
    }

    /// Reuse the admission scan's wait and reconciliation facts. Live proof is
    /// consulted only for an eligible refusal and never overrides uncertain I/O.
    #[pyfunction]
    fn executor_settlement<'py>(
        step: &Value<'py>,
        action: &str,
        output: &Row<'py>,
        read_only: bool,
        steps: &Value<'py>,
        unresolved: &Row<'py>,
        witnesses: Witnesses<'py>,
    ) -> PyResult<Row<'py>> {
        let (interrupted, attest, context) = witnesses;
        let tool = attr!(step, "tool_id");
        let requested = attr!(step, "action");
        let attempt = Settlement {
            tool: tool.extract().unwrap_or_default(),
            action: requested.extract().unwrap_or_default(),
            operation: action,
            read_only,
            success: flag(output, "success", true)?,
            stale: text(output, "error_code", "stale_observation")?,
            retention: if executor_unknown(output, steps)? {
                None
            } else {
                Some(receipt_retention(output, true, steps.cast()?)?)
            },
        };
        let (proof, preserve) = attempt.resolve(
            || interrupted.call0()?.is_truthy(),
            || {
                attest
                    .call1((step, output, context))?
                    .extract::<Option<Row<'py>>>()
                    .map_err(PyErr::from)
            },
        )?;
        let receipt = proof.as_ref().unwrap_or(output);
        if preserve {
            return Ok(receipt.clone());
        }
        let result = receipt.copy()?;
        result.update(unresolved.as_mapping())?;
        Ok(result)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        super::process::register(m)?;
        native_functions!(m;
            executor_employee_call, executor_deadline, executor_unknown, executor_settlement,
            executor_interruption, executor_validation_failure,
            worker_disposition, executor_receipt, executor_failure, worker_environment, worker_interruption, executor_output,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timeout_does_not_consume_a_late_receipt() {
        let late = receipt::<()>(false, true, false, false, Some(""), |_| panic!());
        assert_eq!(late, Ok(Receipt::Interrupted("tool_timeout_unknown")));
        let refusal = receipt::<()>(true, true, false, false, Some("tool_permission_denied"), Ok);
        assert_eq!(refusal, Ok(Receipt::KeepUnknown));
        let retries = [Ok::<_, ()>(Some(109.0)), Ok(Some(105.0))];
        let bounds = deadline(10.0, 3.0, 8.0, retries.into_iter(), || Ok(100.0));
        assert_eq!(bounds, Ok(Some((13.0, 15.0))));
    }

    #[test]
    fn live_proof_never_erases_an_interruption_or_an_unknown_effect() {
        let mut step = Settlement {
            tool: "desktop_automation",
            action: "computer_execute",
            operation: "computer_execute",
            read_only: false,
            success: false,
            stale: true,
            retention: Some((false, "", true, false)),
        };
        let mut polls = [false, true].into_iter();
        let decision = step.resolve::<_, ()>(|| Ok(polls.next().unwrap()), || Ok(Some("attested")));
        assert_eq!(decision, Ok((Some("attested"), false)));
        step.stale = false;
        for (retention, expected) in [
            (None, false),
            (Some((true, "", false, false)), true),
            (Some((false, "approval", false, false)), true),
            (Some((false, "", true, false)), false),
        ] {
            step.retention = retention;
            assert_eq!(
                step.resolve::<(), ()>(|| Ok(false), || panic!()),
                Ok((None, expected))
            );
        }
    }
}
