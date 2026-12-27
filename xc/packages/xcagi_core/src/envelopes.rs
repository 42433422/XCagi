//! Walk only protocol result fields. Generic business rows (orders, sheets,
//! customers) must never create or settle a task by reporting their own status.
use pyo3::{
    intern,
    prelude::*,
    types::{PyBool, PyDict, PyList, PyType},
};
use std::collections::HashSet;

// A native read-only assessment may reject its subject. Preserve the status
// if it also attests execution, even when an explicit marker is null.
#[rustfmt::skip]
fn evidence(key: &str, business: bool) -> bool {
    match key {
        "success" | "ok" | "error" => business,
        "agent_run_id" | "run_id" | "agent_status" | "run_status" | "execution" | "effect"
        | "committed" | "unknown" | "in_flight" | "approval_request_id" => !business,
        "outcome" | "execution_state" | "execution_status" | "execution_outcome" | "exit_status"
        | "outcome_unknown" | "reconciliation_required" | "requires_reconciliation" | "requires_token"
        | "pending_approval" | "needs_user_input" | "task_id" | "execution_id" => true,
        _ => false,
    }
}

enum Source {
    Root,
    Wrapper,
    HostStep,
    Handler,
    Data(Py<PyDict>),
    Native(Py<PyDict>),
}

type Row = Py<PyDict>;

#[pyclass(module = "xcagi_core")]
pub(crate) struct ResultEnvelopes {
    pending: Vec<(Row, Source)>,
    expand: Option<(Row, Source)>,
    seen: HashSet<usize>,
    start: usize,
    steps: Py<PyType>,
    execution: bool,
    #[pyo3(get)]
    read_only_verdict: bool,
}

#[pymethods]
impl ResultEnvelopes {
    #[new]
    fn new(data: Row, steps: Py<PyType>, execution: bool) -> Self {
        Self {
            pending: vec![(data, Source::Root)],
            expand: None,
            seen: HashSet::new(),
            start: 0,
            steps,
            execution,
            read_only_verdict: false,
        }
    }
    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&mut self, py: Python<'_>) -> PyResult<Option<Row>> {
        // Look up children on resumption, just as for a suspended generator.
        if let Some((row, source)) = self.expand.take() {
            self.children(row.bind(py), source)?;
        }
        while let Some((row, source)) = self.pending.pop() {
            if matches!(source, Source::HostStep) {
                self.start = self.seen.len();
            }
            if !self.seen.insert(row.as_ptr() as usize) {
                continue;
            }
            if self.seen.len() - self.start > 256 {
                self.pending.clear();
                self.read_only_verdict = false;
                let error = PyDict::new(py);
                error.set_item("error", "任务结果层级超限，需核对原结果")?;
                error.set_item("requires_reconciliation", true)?;
                return Ok(Some(error.unbind()));
            }
            let view = self.view(row.bind(py), &source)?;
            self.expand = Some((row, source));
            return Ok(Some(view.unbind()));
        }
        Ok(None)
    }
}

impl ResultEnvelopes {
    fn children(&mut self, row: &Bound<'_, PyDict>, source: Source) -> PyResult<()> {
        use Source::*;
        let py = row.py();
        let start = self.pending.len();
        let mut push = |value: Bound<'_, PyAny>, kind| {
            if let Ok(child) = value.cast_into::<PyDict>() {
                self.pending.push((child.unbind(), kind));
            }
        };
        macro_rules! children {
            ($($key:literal => $kind:expr),+ $(,)?) => {
                $(if let Some(v) = row.get_item(intern!(py, $key))? { push(v, $kind); })+
            }
        }
        children!(
            "result" => Wrapper,
            "output" => if matches!(source, Handler) { Native(row.clone().unbind()) } else { Wrapper },
            "data" => Data(row.clone().unbind()),
            "payload" => Wrapper,
            "final_output" => Wrapper,
            "business_result" => Wrapper,
            "chat_payload" => Wrapper,
        );
        if self.execution {
            children!("execution" => Wrapper);
        }
        for key in [intern!(py, "outputs"), intern!(py, "node_outputs")] {
            let Some(values) = row.get_item(key)? else {
                continue;
            };
            if let Ok(map) = values.cast::<PyDict>() {
                for (_, v) in map.iter() {
                    push(v, Wrapper);
                }
            } else if let Ok(list) = values.cast::<PyList>() {
                let host = matches!(source, Root) && list.is_instance(self.steps.bind(py))?;
                let handler =
                    key == "outputs" && dict_field!(row, "handlers").eq(vec!["direct_python"])?;
                let kind = || {
                    if host {
                        HostStep
                    } else if handler {
                        Handler
                    } else {
                        Wrapper
                    }
                };
                for v in list.iter() {
                    push(v, kind());
                }
            }
        }
        for key in [
            intern!(py, "tool_records"),
            intern!(py, "legacy_tool_records"),
            intern!(py, "_tool_records"),
        ] {
            if let Some(rows) = row
                .get_item(key)?
                .and_then(|v| v.cast_into::<PyList>().ok())
            {
                for entry in rows.iter() {
                    if let Ok(r) = entry.cast::<PyDict>() {
                        push(dict_field!(r, "output"), Wrapper);
                    }
                }
            }
        }
        self.pending[start..].reverse();
        Ok(())
    }

    fn view<'py>(
        &mut self,
        row: &Bound<'py, PyDict>,
        source: &Source,
    ) -> PyResult<Bound<'py, PyDict>> {
        let py = row.py();
        let yes = PyBool::new(py, true);
        let business = match source {
            Source::Data(parent) => {
                let parent = parent.bind(py);
                for k in ["run_id", "agent_run_id"] {
                    if let Some(id) = row.get_item(k)? {
                        if id.is_truthy()?
                            && id.ne(dict_field!(parent, "run_id"))?
                            && id.ne(dict_field!(parent, "agent_run_id"))?
                        {
                            return Ok(row.clone());
                        }
                    }
                }
                true
            }
            Source::Native(parent) => {
                let parent = parent.bind(py);
                if !dict_field!(parent, "handler").eq("direct_python")?
                    || !dict_field!(parent, "read_only").is(yes)
                    || !dict_field!(parent, "ok").is(yes)
                    || !dict_field!(row, "ok").is(yes)
                    || !dict_field!(row, "read_only").is(yes)
                    || !dict_field!(row, "side_effects").eq(PyList::empty(py))?
                    || !matches!(
                        dict_field!(row, "status").extract::<&str>(),
                        Ok("rejected" | "blocked")
                    )
                {
                    return Ok(row.clone());
                }
                self.read_only_verdict = true;
                false
            }
            _ => return Ok(row.clone()),
        };
        if row
            .iter()
            .any(|(key, _)| key.extract::<&str>().is_ok_and(|k| evidence(k, business)))
        {
            return Ok(row.clone());
        }
        let view = row.copy()?;
        let status = intern!(py, "status");
        let state = intern!(py, "state");
        if view.contains(status)? {
            view.del_item(status)?;
        }
        if business && view.contains(state)? {
            view.del_item(state)?;
        }
        Ok(view)
    }
}
