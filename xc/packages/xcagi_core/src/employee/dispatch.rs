//! Codex tools/registry.rs resolves a registered handler before entering its
//! execution boundary. XCAGI checks the whole declaration before any effect.
#[derive(Debug, PartialEq)]
pub enum Route {
    Refuse,
    Agent,
    Specialized,
    Direct,
    Text,
    Unsupported,
}

pub fn conflict(handlers: &[&str]) -> bool {
    handlers.contains(&"agent") && handlers.len() != 1
        || handlers
            .iter()
            .filter(|s| **s == "direct_python")
            .nth(1)
            .is_some()
}

fn text_handler(name: &str) -> bool {
    matches!(name, "echo" | "llm_md")
}

pub fn routes<E>(
    handlers: &[&str],
    (pack, skill, development): (bool, bool, bool),
    specialized: impl FnOnce() -> Result<bool, E>,
) -> Result<Vec<Route>, E> {
    use Route::*;
    if conflict(handlers) {
        return Ok(vec![Refuse]);
    }
    // An admitted development operation retains its original invocation.
    if !pack && (skill || handlers != ["agent"] || development) && specialized()? {
        return Ok(vec![Specialized]);
    }
    Ok(handlers
        .iter()
        .map(|s| match *s {
            "agent" => Agent,
            "direct_python" => Direct,
            name if text_handler(name) => Text,
            _ => Unsupported,
        })
        .collect())
}

/// Codex thread_spawn binds the originating call to the parent turn.
/// A management assignment also requires a live local step and unchanged parameters.
pub fn management_call<R: crate::plan::Record>(
    step: &R,
    call: &R,
    employee: &R,
) -> Result<bool, R::Error> {
    use crate::plan::required;
    if step.is_null()
        || call.is_null()
        || !required!(step, "tool_id").equals("employee")?
        || !matches!(
            required!(step, "action").string(),
            Some("execute" | "context")
        )
        || !required!(step, "status").equals("running")?
        || !required!(call, "status").equals("running")?
    {
        return Ok(false);
    }
    for field in ["step_id", "node_id", "tool_id", "action", "params"] {
        if required!(call, field).different(&required!(step, field))? {
            return Ok(false);
        }
    }
    required!(step, "params")
        .field("employee_id")?
        .same(employee)
}

#[test]
fn authorize_before_selecting_a_local_handler() {
    use Route::*;
    let ordinary = (false, false, false);
    let never = || -> Result<bool, ()> { panic!("attempted an unbound tool selection") };
    for h in [["agent", "echo"], ["direct_python", "direct_python"]] {
        assert_eq!(routes(&h, ordinary, never), Ok(vec![Refuse]));
    }
    assert_eq!(routes(&["agent"], ordinary, never), Ok(vec![Agent]));
    assert_eq!(
        routes(&["direct_python"], (true, true, true), never),
        Ok(vec![Direct])
    );
    assert_eq!(
        routes::<()>(&["agent"], (false, false, true), || Ok(true)),
        Ok(vec![Specialized])
    );
}

#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::memory_graph::object;
    use crate::verification::{flag, text, Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet, PyString},
    };
    type Obj<'a> = Bound<'a, PyAny>;

    fn tokens<'a>(names: &'a [Obj<'_>]) -> Vec<&'a str> {
        // Preserve an unsupported opaque name verbatim in its error receipt.
        names
            .iter()
            .map(|n| n.extract::<&str>().unwrap_or(""))
            .collect()
    }

    #[pyfunction]
    fn employee_capability_text<'py>(manifest: &Row<'py>, config: &Row<'py>) -> PyResult<Obj<'py>> {
        use crate::context::View;
        let py = manifest.py();
        let cognition = config.as_any().field("cognition")?;
        let role = cognition.field("agent")?.field("role")?;
        let mut parts = Vec::new();
        let mut push = |value: Obj<'py>| -> PyResult<()> {
            let text = value.str()?;
            if text.is_truthy()? {
                parts.push(text);
            }
            Ok(())
        };
        let mut append = |row: Obj<'py>, keys: &[&'static str]| -> PyResult<()> {
            if keys.is_empty() || !row.is_object() {
                return push(row);
            }
            for &key in keys {
                let value = row.field(key)?;
                if value.is_truthy()? {
                    push(value)?;
                }
            }
            Ok(())
        };
        for (rows, keys) in [
            (
                manifest.as_any().field("employee")?.field("capabilities")?,
                &["label", "description"][..],
            ),
            (role.field("expertise")?, &[]),
            (cognition.field("skills")?, &["name", "brief"]),
        ] {
            if rows.is_truthy()? {
                for row in rows.try_iter()? {
                    append(row?, keys)?;
                }
            }
        }
        let identity = config.as_any().field("identity")?;
        if identity.is_object() {
            append(identity, &["domain", "area", "description", "name"])?;
        }
        append(manifest.clone().into_any(), &["description"])?;
        intern!(py, " ")
            .call_method1("join", (parts,))?
            .call_method0("lower")
    }

    // Codex core-plugins/src/loader.rs intersects the declared and allowed
    // tools. Only an absent declaration may consult the employee role hints.
    #[pyfunction(signature = (manifest, config, *, chat=false))]
    fn employee_tool_scope<'py>(
        manifest: &Row<'py>,
        config: &Row<'py>,
        chat: bool,
    ) -> PyResult<Row<'py>> {
        use super::super::{employee_default_tools, employee_explicit_tools, employee_read_only};
        let py = manifest.py();
        let allowed = match employee_explicit_tools(config, manifest)? {
            Some(tools) => Some(PyList::new(py, tools)?),
            None if chat => None,
            None => {
                let hints = employee_capability_text(manifest, config)?;
                Some(PyList::new(py, employee_default_tools(hints.extract()?))?)
            }
        };
        let readonly = chat || employee_read_only(manifest, config)?;
        Ok(object!(py; allowed_tools:allowed,read_only:readonly,
            exclude_tools:PySet::new(py, ["employee"])?))
    }

    #[pyfunction]
    fn employee_management_call<'py>(
        step: &Obj<'py>,
        call: &Obj<'py>,
        employee: &Obj<'py>,
    ) -> PyResult<bool> {
        management_call(step, call, employee)
    }

    #[pyfunction]
    fn employee_handlers_conflict(handlers: Vec<Obj<'_>>) -> bool {
        conflict(&tokens(&handlers))
    }

    #[pyfunction]
    fn employee_cognition(
        handlers: Vec<Obj<'_>>,
        conversation: (bool, bool),
        skill: (bool, bool),
        direct_input: bool,
        deterministic: &Obj<'_>,
    ) -> PyResult<(bool, bool, bool, bool)> {
        let names = tokens(&handlers);
        let (chat, context) = conversation;
        let explicit = skill == (true, true) && !context;
        let text = !names.is_empty() && names.iter().all(|s| text_handler(s));
        let reply = context || !explicit && (chat || text);
        let defer = reply || !explicit && names.contains(&"agent");
        let direct = names == ["direct_python"];
        let skip = explicit
            || !reply
                && direct
                && (direct_input || skill.0 || deterministic.call0()?.is_truthy()?);
        Ok((reply, defer, skip, direct))
    }

    // Only a trusted installed contract can attest read-only execution.
    #[pyfunction]
    fn employee_handler_receipt<'py>(
        output: &Obj<'py>,
        contract: Option<(Row<'py>, String)>,
    ) -> PyResult<Row<'py>> {
        let py = output.py();
        let handler = if contract.is_some() {
            "direct_python"
        } else {
            "specialized"
        };
        let receipt = object!(py; handler:handler,ok:true,output:output);
        if let Ok(row) = output.cast::<PyDict>() {
            let mut ok = row.get_item("ok")?;
            if let Some((cfg, module)) = contract {
                if ok.is_none() {
                    ok = row.get_item("success")?;
                }
                if flag(&cfg, "read_only", true)?
                    && text(&cfg, "execution_mode", "deterministic")?
                    && text(&cfg, "module", &module)?
                {
                    receipt.set_item("read_only", true)?;
                }
                let path = dict_field!(row, "output_path");
                if path.is_instance_of::<PyString>() && path.is_truthy()? {
                    receipt.set_item("output_path", path.str()?)?;
                }
            }
            if let Some(value) = ok {
                receipt.set_item("ok", value.is_truthy()?)?;
            }
        }
        Ok(receipt)
    }

    #[pyfunction]
    fn employee_local_actions<'py>(
        task: &Obj<'py>,
        mut handlers: Vec<Obj<'py>>,
        reasoning: &Obj<'py>,
        policy: (bool, bool, bool),
        runners: (Obj<'py>, Obj<'py>, Obj<'py>),
    ) -> PyResult<Row<'py>> {
        use Route::*;
        let py = task.py();
        let (agent, specialized, direct) = runners;
        let plan = routes(&tokens(&handlers), policy, || -> PyResult<bool> {
            let Ok(row) = reasoning.cast::<PyDict>() else {
                return Ok(false);
            };
            let Some(input) = crate::verification::child(row, "input")? else {
                return Ok(false);
            };
            let name = dict_field!(&input, "handler");
            Ok(name.is_truthy()?
                && name
                    .str()?
                    .call_method0("strip")?
                    .eq(intern!(py, "specialized"))?)
        })?;
        let mut outputs = Vec::with_capacity(plan.len());
        let mut summary = format!("executed {} handlers", plan.len());
        for (i, route) in plan.into_iter().enumerate() {
            outputs.push(match route{
                Refuse=>{
                    summary="unsupported execution handler configuration".into();
                    let evidence=object!(py; outcome:"not_executed",committed:false);
                    object!(py; handler:"configuration",ok:false,error_code:"employee_runtime_handlers_unsupported",
                            error:"执行器配置包含重复执行或混合 Agent，未执行",retryable:false,execution:evidence).into_any()
                }
                Specialized=>{
                    summary="executed specialized handler".into();
                    handlers=vec![intern!(py,"specialized").clone().into_any()];
                    employee_handler_receipt(&specialized.call0()?,None)?.into_any()
                }
                Agent=>agent.call0()?,
                Direct=>direct.call0()?,
                Text=>object!(py; handler:&handlers[i],output:reasoning.call_method1("get",("reasoning",""))?).into_any(),
                Unsupported=>object!(py; handler:&handlers[i],ok:false,retryable:false,
                    error:"unsupported handler in FHD local executor").into_any()
            });
        }
        Ok(object!(py; task:task,handlers:handlers,outputs:outputs,summary:summary))
    }
    native_functions!(pub(crate) register;
        employee_cognition, employee_management_call, employee_handlers_conflict,
        employee_local_actions, employee_handler_receipt, employee_capability_text, employee_tool_scope,
    );
}

#[cfg(feature = "python")]
pub(crate) use host::register;
