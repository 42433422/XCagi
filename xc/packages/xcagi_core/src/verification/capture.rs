//! Freeze the original tool identity before execution, as in Codex
//! tools/{registry,orchestrator}.rs. An aliased import can additionally
//! require a baseline, but cannot change the declared scope or authority.
use crate::context::View;

/// Reuse the readback registry for actions whose evidence must exist first.
/// Sales and purchase action sets remain owned by the host ledger adapters.
pub fn baseline(raw: (&str, &str)) -> &'static str {
    match super::readback_routes(raw, raw) {
        (kind @ ("memory" | "rebuild"), _) => kind,
        (_, "document") if raw.1 == "rollback_version" => "rollback",
        (_, kind @ ("document" | "preview" | "delivery")) => kind,
        _ => match raw {
            ("reports", "export") => "report",
            ("sales", _) => "sales",
            ("purchase", _) => "purchase",
            ("finance", "delete_transaction") => "finance",
            ("employee", "execute") => "employee",
            ("excel_vector_index", "execute" | "delete") => "vector",
            _ => "",
        },
    }
}

/// Only the registered tool can select result semantics. Waiting on a
/// browser is a control operation even if the provider reports a result.
pub fn registered_semantics(action: &str, registered: bool) -> bool {
    registered && action != "browser_wait_for"
}

/// Resolve each identity independently. Keep original historical scalar
/// types until the host applies its exact string representation.
pub fn identities<V: View>(
    context: &V,
    metadata: &V,
    owner: V,
    id: V,
    blank: V,
    get: impl Fn(&V, &'static str) -> Result<V, V::Error>,
) -> Result<[V; 4], V::Error> {
    let original = get(metadata, "runtime_context")?;
    let task = get(metadata, "task_context")?;
    let binding = get(context, "_mod_authorization")?;
    let first = |values: &[(&V, &'static str)], fallback: V| -> Result<V, V::Error> {
        for (row, key) in values {
            if row.truthy()? {
                let v = get(row, key)?;
                if v.truthy()? {
                    return Ok(v);
                }
            }
        }
        Ok(fallback)
    };
    Ok([
        first(
            &[(context, "tenant_id"), (&task, "tenant_id")],
            blank.clone(),
        )?,
        first(&[(context, "actor_id"), (context, "user_id")], owner)?,
        first(
            &[
                (&binding, "mod_id"),
                (context, "mod_id"),
                (context, "active_mod_id"),
            ],
            blank,
        )?,
        first(&[(&task, "task_id"), (&original, "task_id")], id)?,
    ])
}

#[cfg(feature = "python")]
pub(crate) use host::{register, verification_contract_scope};
#[cfg(feature = "python")]
mod host {
    use super::*;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyString},
    };
    type Obj<'p> = Bound<'p, PyAny>;

    fn field<'p>(row: &Obj<'p>, key: &'static str) -> PyResult<Obj<'p>> {
        if row.is_object() {
            row.field(key)
        } else {
            row.call_method1("get", (key,))
        }
    }

    #[pyfunction]
    pub(crate) fn verification_contract_scope<'p>(
        run: &Obj<'p>,
        context: &Obj<'p>,
        digest: &Obj<'p>,
    ) -> PyResult<Bound<'p, PyDict>> {
        let py = run.py();
        let row = PyDict::new(py);
        let id = run.getattr("run_id")?;
        let owner = run.getattr("user_id")?;
        let values = identities(
            context,
            &run.getattr("metadata")?,
            owner.clone(),
            id.clone(),
            PyString::new(py, "").into_any(),
            field,
        )?;
        row.set_item("run_id", id)?;
        row.set_item("owner_id", owner)?;
        for (key, value) in ["tenant_id", "actor_id", "mod_id", "task_id"]
            .into_iter()
            .zip(values)
        {
            row.set_item(key, value.str()?)?;
        }
        let grant = field(context, "_credential_authorization")?;
        let grant = if grant.truthy()? {
            grant
        } else {
            PyDict::new(py).into_any()
        };
        row.set_item("credential_scope_sha256", digest.call1((grant,))?)?;
        Ok(row)
    }
    #[pyfunction]
    fn verification_capture<'p>(
        raw: (&str, &str),
        spec: &Obj<'p>,
    ) -> PyResult<(&'static str, Obj<'p>)> {
        let default = PyString::new(spec.py(), "control").into_any();
        let semantics = if registered_semantics(raw.1, spec.is_truthy()?) {
            spec.getattr("policy")?
                .call_method1("get", ("result_semantics", default))?
        } else {
            default
        };
        Ok((baseline(raw), semantics))
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(verification_contract_scope, m)?)?;
        m.add_function(wrap_pyfunction!(verification_capture, m)?)
    }
}
#[test]
fn declaration_and_effective_target_are_distinct() {
    use serde_json::json;
    let meta = json!({"task_context":{"tenant_id":"t"},"runtime_context":{"task_id":"prior"}});
    let ctx = json!({"actor_id":0,"user_id":"operator","mod_id":"fallback","_mod_authorization":{"mod_id":"selected"}});
    let id = json!("root");
    let blank = json!("");
    let parts = identities(&&ctx, &&meta, &id, &id, &blank, View::field).unwrap();
    assert_eq!(
        parts.map(|v| v.as_str().unwrap()),
        ["t", "operator", "selected", "prior"]
    );
    assert_eq!(baseline(("memory_v2", "confirm")), "memory");
    assert_eq!(baseline(("memory_v2", "read")), "");
    assert_eq!(baseline(("dataset_rag", "rollback_version")), "rollback");
    assert_eq!(baseline(("dataset_rag", "cancel_rebuild")), "rebuild");
    assert_eq!(baseline(("elt_import", "execute")), "");
    assert!(!registered_semantics("browser_wait_for", true));
}
