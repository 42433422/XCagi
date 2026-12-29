//! A finished call can release successors only after its effects settle.
//! Preserve missing route evidence separately from an explicit rejection.
use super::*;
use crate::context::View;

pub fn halted<V: View>(state: &V) -> Result<bool, V::Error> {
    let failure = state.field("failure")?;
    Ok(failure.truthy()?
        && (failure.field("halt")?.truthy()? || !failure.field("isolated")?.truthy()?))
}

pub type Next<'a> = (Option<&'a str>, Vec<&'a str>, bool);

impl WorkflowSchedule {
    pub fn advance<E>(
        &self,
        done: HashSet<String>,
        blocked: HashSet<String>,
        mut receipt: impl FnMut(&str, bool) -> Result<Decision, E>,
    ) -> Result<Option<Next<'_>>, E> {
        let mut selected = HashMap::new();
        for id in &done {
            match receipt(id, !blocked.contains(id))? {
                Decision::Hold => return Ok(None),
                Decision::Pass => (),
                Decision::Selected(target) => {
                    selected.insert(id.clone(), target);
                }
            }
        }
        Ok(Some(self.ready(done, blocked, selected)))
    }
}
#[derive(Clone)]
pub enum Decision {
    Hold,
    Pass,
    Selected(Option<String>),
}

#[cfg(feature = "python")]
pub(crate) use host::{interaction, register, settled};
#[cfg(feature = "python")]
mod host {
    use super::*;
    use crate::{
        envelopes::python_rows,
        outcomes::{workflow_wait, Outcome},
    };
    use pyo3::types::{PyDict, PyType};
    type Obj<'p> = Bound<'p, PyAny>;
    type Steps<'p> = Bound<'p, PyType>;

    pub(crate) fn interaction<'p>(
        output: &Obj<'p>,
        steps: &Steps<'p>,
    ) -> PyResult<Option<&'static str>> {
        workflow_wait(python_rows(output.cast()?, steps, true))
    }

    #[pyfunction(name = "workflow_settled")]
    pub(crate) fn settled<'p>(
        success: &Obj<'p>,
        output: &Obj<'p>,
        steps: &Steps<'p>,
    ) -> PyResult<bool> {
        Ok(success.is_true()
            && Outcome::scan(python_rows(output.cast()?, steps, false), true, true)?
                .project()
                .1
                .is_empty()
            && interaction(output, steps)?.is_none())
    }

    #[pyfunction]
    fn workflow_branch<'p>(node: &Obj<'p>, output: &Obj<'p>) -> PyResult<Option<String>> {
        let branches = node.getattr("branches")?;
        if branches.is_truthy()? {
            for b in branches.try_iter()? {
                let b = b?;
                let cond = b.getattr("condition")?;
                let key = cond.field("key")?;
                if !key.is_string() {
                    continue;
                }
                let actual = match output.cast::<PyDict>() {
                    Ok(row) => row.get_item(key)?.unwrap_or_else(|| output.null()),
                    Err(_) => output.null(),
                };
                let expected = match cond.get("equals")? {
                    Some(v) => v,
                    None => cond.field("value")?,
                };
                if actual.eq(expected)? {
                    return Ok(Some(b.getattr("target")?.str()?.to_string()));
                }
            }
        }
        Ok(None)
    }

    fn lookup<'p>(outputs: &Obj<'p>, id: &str) -> PyResult<Option<Obj<'p>>> {
        if !outputs.truthy()? {
            return Ok(None);
        }
        Ok(outputs
            .cast::<PyDict>()?
            .get_item(id)?
            .filter(View::is_object))
    }

    #[pyfunction]
    fn workflow_release<'p>(state: &Obj<'p>, id: &str, steps: &Steps<'p>) -> PyResult<bool> {
        if halted(state)? {
            return Ok(false);
        }
        let blocked = state.field("blocked")?;
        if blocked.truthy()? && blocked.contains(id)? {
            return Ok(false);
        }
        match lookup(&state.field("node_outputs")?, id)? {
            None => Ok(false),
            Some(out) => settled(&out.field("success")?, &out, steps),
        }
    }

    #[pyfunction]
    fn workflow_advance<'s, 'p>(
        schedule: &'s WorkflowSchedule,
        state: &Obj<'p>,
        nodes: &Bound<'p, PyDict>,
        steps: &Steps<'p>,
    ) -> PyResult<Option<Next<'s>>> {
        if halted(state)? {
            return Ok(None);
        }
        let ids = |key| -> PyResult<HashSet<String>> {
            let value = state.field(key)?;
            if !value.truthy()? {
                return Ok(HashSet::new());
            }
            value.try_iter()?.map(|v| v?.extract()).collect()
        };
        let outputs = state.field("node_outputs")?;
        schedule.advance(ids("executed")?, ids("blocked")?, |id, live| {
            let Some(out) = lookup(&outputs, id)? else {
                return Ok(Decision::Pass);
            };
            let ok = out.field("success")?;
            if ok.is_true() && !settled(&ok, &out, steps)? {
                return Ok(Decision::Hold);
            }
            if !live {
                return Ok(Decision::Pass);
            }
            let Some(node) = nodes.get_item(id)? else {
                return Ok(Decision::Pass);
            };
            let next = node.getattr("next")?;
            if !next.is_truthy()? && !node.getattr("branches")?.is_truthy()? {
                return Ok(Decision::Pass);
            }
            let mut choice = None;
            if ok.is_true() {
                choice = workflow_branch(&node, &out)?;
                if choice.is_none() && !next.is_none() {
                    choice = Some(next.str()?.to_string())
                }
            }
            Ok(Decision::Selected(choice))
        })
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(settled, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_branch, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_release, m)?)?;
        m.add_function(wrap_pyfunction!(workflow_advance, m)?)
    }
}

#[test]
fn requires_complete_route_evidence() {
    use serde_json::json;
    assert!(halted(&&json!({"failure":{"isolated":true,"halt":true}})).unwrap());
    assert!(!halted(&&json!({"failure":{"isolated":true}})).unwrap());
    let plan = WorkflowSchedule::new(
        vec![
            ("a".into(), vec![], vec!["b".into()], false),
            ("b".into(), vec![], vec![], false),
        ],
        vec![0, 1],
    );
    let check = |d: Decision| {
        plan.advance(HashSet::from(["a".into()]), HashSet::new(), |_, _| {
            Ok::<_, ()>(d.clone())
        })
        .unwrap()
    };
    assert!(check(Decision::Hold).is_none());
    assert_eq!(check(Decision::Pass), Some((Some("b"), vec![], true)));
    assert_eq!(
        check(Decision::Selected(None)),
        Some((Some("__end__"), vec!["b"], false))
    );
}
