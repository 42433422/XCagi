//! A Codex ResponseItem is not evidence of a successful business run.
//! Bind historical reviews to a single original execution route, before scoring.
use crate::{
    goal_admission::{review_output, settled_review},
    outcomes::Receipt,
    plan::Record,
};

pub fn verdict<V: Receipt>(
    runtime: &V,
    job: &V,
    report: &V,
    status: &str,
    version: &V,
    requests: usize,
) -> Result<Option<bool>, V::Error> {
    if !(1..=crate::request::MODEL_CALL_LIMIT).contains(&requests)
        || runtime.marked("coordinator_active")?
        || runtime.marked("model_reconciliation_required")?
        || job.get("job_id")?.is_none()
        || job.get("input_digest")?.is_none()
    {
        return Ok(None);
    }
    let positive = match status {
        "completed" if report.field("status")?.string() == Some("verified") => true,
        "blocked" if report.field("status")?.string() == Some("needs_work") => false,
        _ => return Ok(None),
    };
    if !job.field("state")?.same(&report.field("status")?)? {
        return Ok(None);
    }
    let accepted = report.field("accepted")?;
    let valid = if positive {
        accepted.is_true()
    } else {
        accepted.is_false()
    };
    Ok((valid
        && report.field("verifier_version")?.same(version)?
        && job
            .field("report_digest")?
            .same(&report.field("report_digest")?)?)
    .then_some(positive))
}

/// Consume one authorized ledger. Only the owning host can supply the
/// original request index, canonical digest and unique response store.
pub fn audit<K, V: Record + Receipt>(
    calls: impl IntoIterator<Item = (K, V)>,
    job: &V,
    version: &V,
    original: impl Fn(&K) -> Result<bool, V::Error>,
    inventory: impl Fn() -> Result<V, V::Error>,
    digest: impl Fn(&V) -> Result<V, V::Error>,
    mut save: impl FnMut(V, V) -> Result<bool, V::Error>,
) -> Result<Option<(V, bool)>, V::Error> {
    let mut route: Option<V> = None;
    let mut inventory_seen = false;
    for (key, call) in calls {
        if !call.dictionary()? {
            return Ok(None);
        }
        let purpose = call.field("purpose")?;
        let state = call.field("state")?;
        let (execution, completed) = match (purpose.string(), state.string()) {
            (Some(p @ ("execution" | "verification")), Some(s @ ("completed" | "failed"))) => {
                (p == "execution", s == "completed")
            }
            _ => return Ok(None),
        };
        let frozen = call.get("inventory_job_id")?;
        if (execution || frozen.is_some()) && !original(&key)? {
            return Ok(None);
        }
        if let Some(id) = frozen {
            if !id.same(&inventory()?)? {
                return Ok(None);
            }
            inventory_seen = true;
        } else if execution {
            let qualified = match call.field("gateway_kind")?.string() {
                Some("responses") => true,
                Some("market" | "litellm") => call.yes("gateway_attempts_verified")?,
                _ => false,
            };
            let id = call.field("route_identity")?;
            if !completed
                || !qualified
                || !call.yes("model_identity_verified")?
                || !id.is_string()
                || !id.truthy()?
                || !route.get_or_insert_with(|| id.clone()).same(&id)?
            {
                return Ok(None);
            }
        }
        if !execution && completed && settled_review(job, &call, version)? {
            let Some(raw) = review_output(&call, &digest)? else {
                return Ok(None);
            };
            let id = raw.field("id")?;
            if !id.is_string() || !id.truthy()? || !save(id, raw)? {
                return Ok(None);
            }
        }
    }
    Ok(route.map(|value| (value, inventory_seen)))
}

/// Missing authorization history falls back only to the original primary.
pub fn authorized<V: Receipt>(config: &V, route: &V) -> Result<bool, V::Error> {
    let Some(routes) = config.get("authorized_model_routes")? else {
        return config.field("route_identity")?.same(route);
    };
    let mut found = false;
    let valid = routes.is_list()
        && routes.every(|v| {
            found |= v.same(route)?;
            Ok(v.is_string())
        })?;
    Ok(found && valid)
}

/// A validated incomplete judgment is a negative sample. Missing provenance
/// remains unobserved, even on a blocked execution.
pub fn outcome<V: Receipt>(
    positive: bool,
    coverage: &V,
    review: &V,
    valid: impl FnOnce() -> Result<bool, V::Error>,
) -> Result<Option<bool>, V::Error> {
    if positive {
        return Ok(coverage.marked("completed")?.then_some(true));
    }
    let failed = review.is_object()
        && valid()?
        && (review
            .field("goals")?
            .any(|g| g.field("status")?.equals("unmet"))?
            || review.marked("violations")?
            || review.marked("uncovered_sources")?);
    Ok(failed.then_some(false))
}

/// A failed final attempt cannot inherit an earlier review.
pub fn reviewed_response<V: Receipt>(last: &V) -> Result<Option<V>, V::Error> {
    if last.field("state")?.string() == Some("reviewed")
        && last.field("response_status")?.string() == Some("completed")
    {
        last.field("response_id").map(Some)
    } else {
        Ok(None)
    }
}

pub fn pass_rate(samples: impl ExactSizeIterator<Item = bool>) -> Option<f64> {
    let count = samples.len();
    (count > 0).then(|| samples.filter(|v| *v).count() as f64 / count as f64)
}

#[test]
fn mixed_routes_and_unobserved_histories_are_not_feedback() {
    use serde_json::json;
    let call = |id| json!({"purpose":"execution","state":"completed","model_identity_verified":true,"route_identity":id,"gateway_kind":"responses"});
    let (a, b) = (call("route-a"), call("route-b"));
    let check = |second| {
        audit(
            [(0, &a), (1, second)],
            &&a,
            &&a,
            |_| Ok(true),
            || unreachable!(),
            |_| unreachable!(),
            |_, _| unreachable!(),
        )
        .unwrap()
    };
    assert!(check(&a).is_some());
    assert!(check(&b).is_none());
    let route = &a["route_identity"];
    assert!(authorized(&&a, &route).unwrap());
    assert!(!authorized(&&json!({"authorized_model_routes":[route,null]}), &route).unwrap());
    let gap = &json!({"goals":[{"status":"unmet"}]});
    assert_eq!(outcome(false, &gap, &gap, || Ok(false)).unwrap(), None);
    assert_eq!(
        outcome(false, &gap, &gap, || Ok(true)).unwrap(),
        Some(false)
    );
    assert_eq!(pass_rate([].into_iter()), None);
    assert_eq!(pass_rate([false].into_iter()), Some(0.0));
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use crate::verification::{child, Row};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyDict, PyList, PySet, PyString},
    };

    type Value<'py> = Bound<'py, PyAny>;
    type Evidence<'py> = (Value<'py>, bool, bool, Row<'py>);

    /// One bounded pass over the SQL model ledger. Keep original response objects
    /// and use the host digest, including its exact JSON number representation.
    #[pyfunction]
    fn feedback_evidence<'py>(
        runtime: &Row<'py>,
        job: &Row<'py>,
        report: &Row<'py>,
        status: &str,
        inventory: &Value<'py>,
        version: &Value<'py>,
        digest: &Value<'py>,
    ) -> PyResult<Option<Evidence<'py>>> {
        if let Some(calls) = runtime.get_item(intern!(runtime.py(), "calls"))? {
            let Ok(calls) = calls.cast::<PyDict>() else {
                return Ok(None);
            };
            if calls.len() > 1024 || !calls.iter().all(|(_, c)| c.is_instance_of::<PyDict>()) {
                return Ok(None);
            }
        }
        let Some(requests) = child(runtime, "model_requests")? else {
            return Ok(None);
        };
        let Some(positive) = super::verdict(
            runtime.as_any(),
            job.as_any(),
            report.as_any(),
            status,
            version,
            requests.len(),
        )?
        else {
            return Ok(None);
        };
        let before = dict_field!(job, "model_requests_before");
        let before = before.cast::<PyList>()?;
        if !before.iter().all(|v| v.is_instance_of::<PyString>()) {
            return Ok(None);
        }
        let original = PySet::new(runtime.py(), before.iter())?;
        let responses = PyDict::new(runtime.py());
        let Some((route, inventory_seen)) = super::audit(
            requests.iter(),
            job.as_any(),
            version,
            |key| original.contains(key),
            || inventory.get_item("job_id"),
            |raw| digest.call1((raw,)),
            |id, raw| {
                if responses.contains(&id)? {
                    return Ok(false);
                }
                responses.set_item(id, raw)?;
                Ok(true)
            },
        )?
        else {
            return Ok(None);
        };
        if !super::authorized(&dict_field!(runtime, "runtime_config"), &route)? {
            return Ok(None);
        }
        let attempts = dict_field!(report, "attempts");
        let attempts = attempts.cast::<PyList>()?;
        if attempts.is_empty() || !attempts.iter().all(|a| a.is_instance_of::<PyDict>()) {
            return Ok(None);
        }
        let last = attempts.get_item(attempts.len() - 1)?;
        let Some(id) = super::reviewed_response(&last)? else {
            return Ok(None);
        };
        let raw = responses.get_item(id)?;
        let Some(raw) = raw else { return Ok(None) };
        Ok(Some((route, positive, inventory_seen, raw.cast_into()?)))
    }

    #[pyfunction]
    fn feedback_identity(job: &Row<'_>, report: &Row<'_>, identity: &Row<'_>) -> PyResult<bool> {
        if !crate::permission::execution_scope_matches(job, identity)? {
            return Ok(false);
        }
        for key in ["goal_digest", "evidence_digest", "response_digest"] {
            if report
                .call_method1("get", (key,))?
                .ne(identity.as_any().get_item(key)?)?
            {
                return Ok(false);
            }
        }
        Ok(true)
    }

    #[pyfunction]
    fn feedback_outcome(
        positive: bool,
        coverage: &Row<'_>,
        review: &Value<'_>,
        valid: &Value<'_>,
    ) -> PyResult<Option<bool>> {
        super::outcome(positive, coverage.as_any(), review, || {
            valid.call0()?.is_truthy()
        })
    }

    #[pyfunction]
    fn feedback_scores<'py>(observations: &Row<'py>) -> PyResult<Row<'py>> {
        let scores = PyDict::new(observations.py());
        for (route, row) in observations {
            if row.get_item("observed")?.is_truthy()? && row.get_item("samples")?.ge(5)? {
                let rate = row.get_item("pass_rate")?;
                if !rate.is_none() {
                    scores.set_item(route, rate)?;
                }
            }
        }
        Ok(scores)
    }

    /// Only complete, authorized observations enter the denominator. An empty
    /// history must stay distinct from a model that failed every reviewed task.
    #[pyfunction]
    fn feedback_rates<'py>(samples: &Row<'py>) -> PyResult<Row<'py>> {
        let result = PyDict::new(samples.py());
        for (route, flags) in samples {
            let flags = flags.cast::<PyList>()?;
            let count = flags.len();
            let rate = super::pass_rate(
                flags
                    .iter()
                    .map(|v| v.is(pyo3::types::PyBool::new(samples.py(), true))),
            );
            let record = crate::memory_graph::object!(samples.py();
                samples: count, pass_rate: rate, observed: rate.is_some(),
            );
            result.set_item(route, record)?;
        }
        Ok(result)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(feedback_identity, m)?)?;
        m.add_function(wrap_pyfunction!(feedback_outcome, m)?)?;
        m.add_function(wrap_pyfunction!(feedback_scores, m)?)?;
        m.add_function(wrap_pyfunction!(feedback_rates, m)?)?;
        m.add_function(wrap_pyfunction!(feedback_evidence, m)?)
    }
}
