//! A published digest is a scheduling hint, never an execution grant.
//! As in Codex tools/parallel.rs, anything not explicitly independent
//! holds the exclusive lane. SQL checks the live ToolSpec again on claim.
use indexmap::IndexMap;

#[derive(Default)]
pub struct Publication {
    entries: IndexMap<String, String>,
    projected: IndexMap<String, String>,
    parallel: IndexMap<String, String>,
}
impl Publication {
    pub fn record(&mut self, key: String, digest: String, projected: bool, parallel: bool) {
        self.entries.shift_remove(&key);
        self.entries.insert(key.clone(), digest.clone());
        if projected {
            self.projected.insert(key.clone(), digest.clone());
        }
        self.parallel.shift_remove(&key);
        if parallel {
            self.parallel.insert(key, digest);
        }
    }
    pub fn finish(&mut self) {
        if self.entries.len() > 512 {
            self.entries.drain(..self.entries.len() - 512);
        }
        for current in [&mut self.parallel, &mut self.projected] {
            current.retain(|k, v| self.entries.get(k) == Some(v));
        }
    }
    pub fn eligible(&self, name: &str, key: &str, digest: &str) -> bool {
        let Some(expected) = self.parallel.get(key) else {
            return false;
        };
        !expected.is_empty()
            && self.entries.get(key) == Some(expected)
            && match name {
                "execute_read" => digest.is_empty() && self.projected.get(key) == Some(expected),
                "execute_action" => digest.is_empty() || digest == expected,
                _ => false,
            }
    }
}

#[cfg(feature = "python")]
pub(super) mod host {
    use super::*;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyInt, PyString},
    };
    type Row<'a> = Bound<'a, PyDict>;

    fn entries<'py>(metadata: &Row<'py>, field: &str) -> PyResult<Option<Row<'py>>> {
        let snapshot = dict_field!(metadata, "published_contracts");
        let Ok(snapshot) = snapshot.cast::<PyDict>() else {
            return Ok(None);
        };
        let current = dict_field!(metadata, "generation");
        let saved = dict_field!(snapshot, "generation");
        if !current.is_exact_instance_of::<PyInt>()
            || !saved.is_exact_instance_of::<PyInt>()
            || saved.ne(current)?
        {
            return Ok(None);
        }
        Ok(snapshot
            .get_item(field)?
            .and_then(|m| m.cast_into::<PyDict>().ok()))
    }

    // Single-call checks should not walk or copy the other 511 contracts.
    #[pyfunction(signature=(metadata,key,field="entries"))]
    pub fn published_digest<'py>(
        metadata: &Row<'py>,
        key: &Bound<'py, PyString>,
        field: &str,
    ) -> PyResult<Option<Bound<'py, PyString>>> {
        let Some(values) = entries(metadata, field)? else {
            return Ok(None);
        };
        Ok(values
            .get_item(key)?
            .and_then(|v| v.cast_into::<PyString>().ok()))
    }
    fn fields(metadata: &Row<'_>, field: &str) -> PyResult<IndexMap<String, String>> {
        let mut out = IndexMap::new();
        if let Some(values) = entries(metadata, field)? {
            for (key, digest) in values.iter() {
                if key.is_instance_of::<PyString>() && digest.is_instance_of::<PyString>() {
                    out.insert(key.extract()?, digest.extract()?);
                }
            }
        }
        Ok(out)
    }
    fn load(metadata: &Row<'_>) -> PyResult<Publication> {
        Ok(Publication {
            entries: fields(metadata, "entries")?,
            projected: fields(metadata, "read_entries")?,
            parallel: fields(metadata, "parallel_entries")?,
        })
    }
    #[pyfunction]
    pub fn publish_contracts(
        metadata: &Row<'_>,
        contracts: &Bound<'_, pyo3::types::PyList>,
        projection: bool,
    ) -> PyResult<()> {
        let mut catalog = load(metadata)?;
        if projection {
            catalog.projected.clear();
        }
        for item in contracts.iter() {
            let (key, digest, projected, parallel) = item.extract()?;
            catalog.record(key, digest, projected, parallel);
        }
        catalog.finish();
        let snapshot = PyDict::new(metadata.py());
        snapshot.set_item("generation", dict_field!(metadata, "generation"))?;
        for (field, entries) in [
            ("entries", catalog.entries),
            ("read_entries", catalog.projected),
            ("parallel_entries", catalog.parallel),
        ] {
            let data = PyDict::new(metadata.py());
            for (key, value) in entries {
                data.set_item(key, value)?;
            }
            snapshot.set_item(field, data)?;
        }
        metadata.set_item("published_contracts", snapshot)
    }
    #[pyfunction]
    pub fn host_read_eligible(spec: &Bound<'_, PyAny>) -> PyResult<bool> {
        Ok(spec.getattr("read_only")?.is_truthy()?
            && spec.getattr("idempotent")?.is_truthy()?
            && !spec.getattr("approval_required")?.is_truthy()?
            && spec.getattr("risk")?.eq("low")?)
    }
    #[pyfunction]
    pub fn parallel_read_eligible(spec: &Bound<'_, PyAny>, metadata: &Row<'_>) -> PyResult<bool> {
        let budget = dict_field!(metadata, "ai_cost_budget_units");
        Ok(host_read_eligible(spec)?
            && !(spec.getattr("tool_id")?.eq("employee")?
                && spec.getattr("action")?.eq("context")?)
            && (spec.getattr("cost_units")?.eq(0)?
                || (budget.is_exact_instance_of::<PyInt>() && budget.ge(0)?)))
    }

    #[pyclass(frozen, module = "xcagi_core")]
    pub struct ReadWindow(Publication, Py<PyAny>);
    #[pymethods]
    impl ReadWindow {
        #[new]
        fn new(metadata: &Row<'_>, digest: Py<PyAny>) -> PyResult<Self> {
            Ok(Self(load(metadata)?, digest))
        }
        fn __call__(
            &self,
            py: Python<'_>,
            name: &str,
            tool: &str,
            action: &str,
            digest: &str,
        ) -> PyResult<bool> {
            let key: String = self.1.call1(py, (vec![tool, action],))?.extract(py)?;
            Ok(self.0.eligible(name, &key, digest))
        }
    }
}
#[test]
fn hints_expire_on_replacement_and_eviction() {
    let mut c = Publication::default();
    c.record("a".into(), "one".into(), true, true);
    assert!(c.eligible("execute_read", "a", ""));
    assert!(!c.eligible("execute_action", "a", "other"));
    c.record("a".into(), "two".into(), false, true);
    c.finish();
    assert!(!c.eligible("execute_read", "a", ""));
    assert!(c.eligible("execute_action", "a", "two"));
    c.record("a".into(), "two".into(), false, false);
    assert!(!c.eligible("execute_action", "a", "two"));
    for n in 0..513 {
        c.record(n.to_string(), "r".into(), true, true)
    }
    c.finish();
    assert_eq!(c.entries.len(), 512);
    assert!(!c.eligible("execute_read", "0", ""));
    assert!(c.eligible("execute_read", "1", ""));
}
