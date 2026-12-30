//! Codex feedback/src/guardian.rs retains distinct scoped evidence. Count
//! only independent, later task families here. A score grants no authority.
use crate::context::View;
use indexmap::IndexMap;
use std::hash::Hash;

pub const ROUTING_ACTIONS: [&str; 3] = ["reflex", "subconscious", "conscious"];
pub const ROUTING_FEATURE_DIM: usize = 16;

/// A valid observation can still lack support for comparing alternative policies.
pub fn routing_propensity(action: &str, values: [f64; 3], compensated: bool) -> Option<f64> {
    let total = crate::time_budget::positive_sum(values, compensated);
    let selected = values[ROUTING_ACTIONS.iter().position(|&a| a == action)?];
    (selected > 0.
        && values.iter().all(|p| (0.0..=1.).contains(p))
        && (total - 1.).abs() <= 1e-9 * total.max(1.))
    .then_some(selected)
}

/// Like Codex stage-1 admission, resolve the live source allowlist before use.
/// XCAGI keeps even trusted evidence pending until separately authorized.
pub struct SourceReview {
    pub policy: &'static str,
    pub trust: &'static str,
    pub evidence_required: bool,
    pub flags: Vec<&'static str>,
    pub confidence: f64,
}

pub fn review_source<E>(
    contains: impl Fn(&'static str) -> Result<bool, E>,
    has_evidence: bool,
    confidence: Option<f64>,
) -> Result<SourceReview, E> {
    let mut flags = Vec::new();
    let mut confidence = match confidence {
        // Preserve max(0, min(1, n)) for NaN and signed zero.
        Some(n) if n.is_nan() => 1.,
        Some(n) if n > 0. => n.min(1.),
        Some(_) => 0.,
        None => {
            flags.push("invalid_confidence_defaulted");
            0.5
        }
    };
    let (policy, trust, evidence_required) = if contains("blocked_sources")? {
        flags.push("blocked_source");
        confidence = 0.;
        ("blocked", "blocked", false)
    } else if contains("trusted_sources")? {
        ("trusted_pending", "trusted_user", false)
    } else if contains("observed_sources")? {
        ("observed_pending", "observed", true)
    } else {
        flags.push("unknown_source");
        ("needs_evidence", "unverified", true)
    };
    if evidence_required && !has_evidence {
        flags.push("missing_evidence");
        confidence = confidence.min(0.35);
    }
    Ok(SourceReview {
        policy,
        trust,
        evidence_required,
        flags,
        confidence,
    })
}

pub struct Family<R> {
    pub failed: bool,
    pending: bool,
    pub confirmed: Vec<R>,
}

pub struct Score<K, R> {
    pub qualified: bool,
    pub rate: f64,
    pub families: IndexMap<K, Family<R>>,
}

/// Consume one authorized holdout window. A failed sibling settles the
/// family, while a win needs all siblings. Preserve the original evidence.
pub fn recovery_score<K: Eq + Hash, R, E>(
    rows: impl IntoIterator<Item = Result<R, E>>,
    mut family: impl FnMut(&R) -> Result<Option<K>, E>,
    success: impl Fn(&R) -> Result<Option<bool>, E>,
) -> Result<Score<K, R>, E> {
    let rows = rows.into_iter();
    let mut families = IndexMap::with_capacity(rows.size_hint().0.min(512));
    for row in rows {
        let row = row?;
        let Some(key) = family(&row)? else {
            continue;
        };
        let group = families.entry(key).or_insert_with(|| Family {
            failed: false,
            pending: false,
            confirmed: vec![],
        });
        if let Some(won) = success(&row)? {
            group.failed |= !won;
            group.confirmed.push(row);
        } else {
            group.pending = true;
        }
    }
    let mut wins = 0usize;
    families.retain(|_, f| {
        wins += usize::from(!f.failed && !f.pending);
        f.failed || !f.pending
    });
    let count = families.len();
    let rate = wins as f64 / count.max(1) as f64;
    Ok(Score {
        qualified: count >= 2 && rate >= 0.8,
        rate,
        families,
    })
}

// Wilson lower confidence bound. Called only for qualified, nonempty samples.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn recovery_rank(count: f64, rate: f64) -> f64 {
    let z = 1.96;
    let correction = z * z / count;
    let margin = z * ((rate * (1. - rate) + correction / 4.) / count).sqrt();
    (rate + correction / 2. - margin) / (1. + correction)
}

pub fn recovery_lineage<V: View>(
    state: &V,
    promotion: &V,
    candidate: &V,
    strategy: &V,
    basis: impl FnOnce() -> Result<V, V::Error>,
) -> Result<bool, V::Error> {
    Ok(state.field("candidate_id")?.same(candidate)?
        && state
            .field("policy_version")?
            .same(&promotion.field("policy_version")?)?
        && state.field("strategy_digest")?.same(strategy)?
        && promotion.field("strategy_digest")?.same(strategy)?
        && promotion.field("basis_digest")?.same(&basis()?)?)
}

#[derive(Debug, PartialEq)]
pub enum Advice {
    Withdraw(&'static str),
    Shadow,
    Promote,
    Retain,
}

/// Never query adoption history after identity changes. A score only
/// qualifies advisory evidence; it cannot issue a tool call.
pub fn recovery_decision<E>(
    source: bool,
    published: bool,
    qualified: bool,
    missing: bool,
    lineage: impl FnOnce() -> Result<bool, E>,
    adverse: impl FnOnce() -> Result<bool, E>,
    active: impl FnOnce() -> Result<bool, E>,
) -> Result<Advice, E> {
    use Advice::*;
    Ok(if !source {
        Withdraw("source_evidence_invalid")
    } else if published && !lineage()? {
        Withdraw("source_lineage_changed")
    } else if published && adverse()? {
        Withdraw("adopted_outcome_unverified")
    } else if published && !qualified {
        Withdraw("holdout_evidence_no_longer_qualifies")
    } else if published && missing {
        Withdraw("source_qualification_missing")
    } else if published && active()? {
        Retain
    } else if qualified {
        Promote
    } else {
        Shadow
    })
}

#[test]
fn pending_siblings_and_changed_lineage_do_not_qualify() {
    let rows = [
        ("A", Some(true)),
        ("A", None),
        ("B", Some(true)),
        ("C", Some(false)),
        ("C", None),
    ];
    let score = recovery_score(rows.map(Ok::<_, ()>), |r| Ok(Some(r.0)), |r| Ok(r.1)).unwrap();
    assert_eq!((score.qualified, score.rate), (false, 0.5));
    assert!(!score.families.contains_key("A"));
    let never = || -> Result<bool, ()> { unreachable!() };
    let changed = recovery_decision(true, true, true, false, || Ok(false), never, never);
    assert_eq!(changed, Ok(Advice::Withdraw("source_lineage_changed")));
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::{recovery_rank, Advice, ROUTING_ACTIONS, ROUTING_FEATURE_DIM};
    use crate::context::View;
    use crate::memory_graph::object;
    use pyo3::types::{PyBool, PyDict, PyList, PySet, PyString};
    use pyo3::{intern, prelude::*};
    type Value<'py> = Bound<'py, PyAny>;
    type Dict<'py> = Bound<'py, PyDict>;

    // A learned reflex choice cannot fabricate a reflex hit. Shadow
    // decisions never reach this selector, so the host records the real path.
    #[pyfunction]
    fn intent_processor(hit: &Value<'_>, requested: Option<&str>) -> PyResult<&'static str> {
        let [reflex, background, conscious] = ROUTING_ACTIONS;
        Ok(match requested {
            Some("subconscious") => background,
            Some("conscious") => conscious,
            _ if !hit.getattr("triggered")?.is_truthy()? => conscious,
            Some("reflex") => reflex,
            _ if hit.getattr("confidence")?.ge(0.8)? => reflex,
            _ => conscious,
        })
    }

    // Compare before conversion. A Python integer can exceed f32::MAX by just one.
    fn bounded(value: &Value<'_>, low: f64, high: f64) -> PyResult<bool> {
        Ok(value.numeric_scalar()
            && !value.is_instance_of::<PyBool>()
            && value.ge(low)?
            && value.le(high)?)
    }

    #[pyfunction]
    fn valid_features(value: &Value<'_>) -> PyResult<bool> {
        let max = f64::from(f32::MAX);
        Ok(value
            .list()
            .is_some_and(|items| items.len() == ROUTING_FEATURE_DIM)
            && value.every(|item| bounded(&item, -max, max))?)
    }

    #[pyfunction]
    fn valid_learning_reward(reward: &Value<'_>, success: bool) -> PyResult<bool> {
        bounded(reward, 0., if success { 1. } else { 0. })
    }

    fn distribution(row: &Dict<'_>) -> PyResult<Option<([f64; 3], f64)>> {
        let raw = dict_field!(row, "extra").field("behavior_probabilities")?;
        let Some(items) = raw.list() else {
            return Ok(None);
        };
        if items.len() != ROUTING_ACTIONS.len() {
            return Ok(None);
        }
        let mut values = [0.; ROUTING_ACTIONS.len()];
        for (slot, item) in values.iter_mut().zip(items) {
            if !item.numeric_scalar() || item.is_instance_of::<PyBool>() {
                return Ok(None);
            }
            let Ok(p) = item.extract::<f64>() else {
                return Ok(None);
            };
            *slot = p;
        }
        let action = dict_field!(row, "action");
        let compensated = row.py().version_info().minor >= 12;
        Ok(
            super::routing_propensity(action.string().unwrap_or_default(), values, compensated)
                .map(|p| (values, p)),
        )
    }

    #[pyfunction]
    fn logged_propensity(row: &Dict<'_>) -> PyResult<Option<f64>> {
        Ok(distribution(row)?.map(|(_, selected)| selected))
    }

    #[pyfunction]
    fn supported_propensities(row: &Dict<'_>) -> PyResult<Option<Vec<f64>>> {
        Ok(distribution(row)?
            .and_then(|(values, _)| values.iter().all(|&p| p >= 0.05).then(|| values.to_vec())))
    }

    #[pyfunction]
    fn memory_source_review<'p>(
        ports: &Value<'p>,
        source: &Value<'p>,
        evidence: &Bound<'p, PyList>,
        confidence: Option<f64>,
    ) -> PyResult<Dict<'p>> {
        let review = super::review_source(
            |group| ports.getattr(group)?.call0()?.contains(source),
            !evidence.is_empty(),
            confidence,
        )?;
        Ok(object!(ports.py();
            source:source, source_policy:review.policy, source_trust:review.trust,
            source_evidence_required:review.evidence_required, requires_user_confirmation:true,
            auto_confirm_allowed:false, eligible_for_planner:false, governance_flags:review.flags,
            confidence:review.confidence, evidence:evidence))
    }

    /// Reuse plan order for the frozen recipe. Like Codex agent/control/resume,
    /// reject cycles and restore ancestors before their descendants. References
    /// within one layer must not see their siblings' signatures.
    #[pyfunction]
    fn recovery_signatures<'p>(
        nodes: &Dict<'p>,
        shape: &Value<'p>,
        digest: &Value<'p>,
    ) -> PyResult<Option<(Dict<'p>, Dict<'p>)>> {
        let py = nodes.py();
        let positions = PyDict::new(py);
        let rows = nodes.iter().collect::<Vec<_>>();
        for (i, (id, _)) in rows.iter().enumerate() {
            positions.set_item(id, i)?;
        }
        let mut graph = crate::plan::PlanGraph::new(rows.len());
        let mut parents = vec![Vec::new(); rows.len()];
        for (i, (_, node)) in rows.iter().enumerate() {
            let deps = node.field("depends_on")?;
            if deps.is_truthy()? {
                for dep in deps.try_iter()? {
                    if let Some(index) = positions.get_item(dep?)? {
                        let j = index.extract()?;
                        graph.depend(i, j);
                        parents[i].push(Some(j));
                    } else {
                        parents[i].push(None);
                    }
                }
            }
        }
        let Ok(order) = graph.order() else {
            return Ok(None);
        };
        let descriptions = PyDict::new(py);
        let signatures = PyDict::new(py);
        let staged = PyDict::new(py);
        let mut depths = vec![0usize; rows.len()];
        let mut layer = 0;
        for i in order {
            let (id, node) = &rows[i];
            let prior = parents[i].iter().flatten().map(|&j| depths[j] + 1);
            depths[i] = prior.max().unwrap_or(0);
            if depths[i] > layer {
                signatures.update(staged.as_mapping())?;
                staged.clear();
                layer = depths[i];
            }
            let dependencies = PyList::empty(py);
            for parent in &parents[i] {
                match *parent {
                    Some(j) => dependencies.append(signatures.as_any().get_item(&rows[j].0)?)?,
                    None => dependencies.append(intern!(py, "external"))?,
                }
            }
            dependencies.sort()?;
            let mut params = node.field("params")?;
            if !params.is_truthy()? {
                params = PyDict::new(py).into_any();
            }
            let description = object!(py;
                node_position: i,
                tool_id: node.field("tool_id")?, action: node.field("action")?,
                params: shape.call1((params, &signatures))?,
                depends_on: dependencies,
            );
            staged.set_item(id, digest.call1((&description,))?)?;
            descriptions.set_item(id, description)?;
        }
        signatures.update(staged.as_mapping())?;
        Ok(Some((signatures, descriptions)))
    }

    // A recipe retains graph roles, not business values or generated task IDs.
    // Resolve edges only after the dependency layers have been signed.
    #[pyfunction]
    fn recovery_method<'p>(
        proposal: &Value<'p>,
        original: &Value<'p>,
        shape: &Value<'p>,
        digest: &Value<'p>,
    ) -> PyResult<Option<Dict<'p>>> {
        let py = proposal.py();
        let nodes = proposal.call_method1(intern!(py, "get"), (intern!(py, "nodes"),))?;
        let Some(items) = nodes.list() else {
            return Ok(None);
        };
        let indexed = PyDict::new(py);
        for node in items {
            let id = node.field("node_id")?;
            if !id.is_truthy()? {
                return Ok(None);
            }
            indexed.set_item(id.str()?, node)?;
        }
        if indexed.is_empty() || indexed.len() != nodes.len()? || indexed.contains("")? {
            return Ok(None);
        }
        let Some((signatures, descriptions)) = recovery_signatures(&indexed, shape, digest)? else {
            return Ok(None);
        };
        let target = |id: Value<'p>| -> PyResult<Value<'p>> {
            Ok(signatures
                .get_item(id.str()?)?
                .unwrap_or_else(|| intern!(py, "external").clone().into_any()))
        };
        let blank = PyDict::new(py).into_any();
        let fields = |row: &Value<'p>, key| -> PyResult<Value<'p>> {
            let v = field(row, key)?;
            Ok(if v.is_truthy()? { v } else { blank.clone() })
        };
        let literal = object!(py; literal: true);
        for (id, node) in indexed.iter() {
            let description = descriptions.as_any().get_item(id)?;
            let next = node.field("next")?;
            description.set_item(
                intern!(py, "next"),
                if next.is_truthy()? {
                    target(next)?
                } else {
                    intern!(py, "").clone().into_any()
                },
            )?;
            let branches = PyList::empty(py);
            let edges = node.field("branches")?;
            if edges.is_truthy()? {
                for branch in edges.try_iter()? {
                    let branch = branch?;
                    let to = branch.call_method1(intern!(py, "get"), ("target",))?;
                    let condition =
                        shape.call((fields(&branch, "condition")?, &signatures), Some(&literal))?;
                    branches.append(
                    object!(py; target:target(to)?, condition_sha256:digest.call1((condition,))?),
                )?;
                }
            }
            description.set_item(intern!(py, "branches"), branches)?;
        }
        let groups = fields(proposal, "replacements")?;
        let outputs = fields(proposal, "output_sources")?;
        let slots = PyList::empty(py);
        for node in original.try_iter()? {
            let id = node?.call_method1(intern!(py, "get"), ("node_id",))?;
            if groups.contains(&id)? {
                slots.append(if id.is_truthy()? {
                    id.str()?
                } else {
                    intern!(py, "").clone()
                })?;
            }
        }
        let set = py.get_type::<PySet>();
        let keys = set.call1((&slots,))?;
        if slots.len() != groups.len()?
            || !keys.eq(set.call1((&groups,))?)?
            || !keys.eq(set.call1((&outputs,))?)?
        {
            return Ok(None);
        }
        let replacements = PyList::empty(py);
        for (slot, id) in slots.iter().enumerate() {
            let nodes = PyList::empty(py);
            for value in groups.get_item(&id)?.try_iter()? {
                nodes.append(target(value?)?)?
            }
            nodes.sort()?;
            replacements.append(
                object!(py; slot:slot, nodes:nodes, output_source:target(outputs.get_item(id)?)?),
            )?;
        }
        let ordered = descriptions.values();
        ordered.call_method("sort", (), Some(&object!(py; key:digest)))?;
        Ok(Some(object!(py; nodes:ordered, replacements:replacements)))
    }

    // A legacy child may name itself as root. Its original parent still
    // belongs to the training family, never to an independent holdout.
    #[pyfunction]
    fn recovery_family<'p>(run: &Value<'p>) -> PyResult<Value<'p>> {
        let py = run.py();
        let meta = run.getattr(intern!(py, "metadata"))?;
        let meta = meta.cast::<PyDict>()?;
        let task = dict_field!(meta, "task_context");
        let context = dict_field!(meta, "runtime_context");
        let id = run.getattr(intern!(py, "run_id"))?;
        let root = identity(&[(&task, "root_run_id"), (&context, "root_run_id")])?;
        if root.is_truthy()? && root.ne(&id)? {
            return Ok(root);
        }
        let parent = identity(&[(&context, "parent_run_id"), (&task, "parent_run_id")])?;
        Ok(if parent.is_truthy()? {
            parent
        } else if root.is_truthy()? {
            root
        } else {
            id.str()?.into_any()
        })
    }

    // Malformed nonempty historical bindings must fail lookup instead of
    // silently degrading to an unscoped identity.
    #[inline(always)]
    fn field<'p>(row: &Value<'p>, key: &'static str) -> PyResult<Value<'p>> {
        if row.is_exact_instance_of::<PyDict>() || !row.is_truthy()? {
            row.field(key)
        } else {
            row.call_method1(intern!(row.py(), "get"), (key,))
        }
    }

    #[inline(always)]
    fn identity<'p, const N: usize>(
        fields: &[(&Value<'p>, &'static str); N],
    ) -> PyResult<Value<'p>> {
        for (row, key) in fields {
            let value = field(row, key)?;
            if value.is_truthy()? {
                return Ok(if value.is_exact_instance_of::<PyString>() {
                    value
                } else {
                    value.str()?.into_any()
                });
            }
        }
        Ok(intern!(fields[0].0.py(), "").clone().into_any())
    }

    #[pyfunction]
    fn recovery_scope<'p>(run: &Value<'p>) -> PyResult<crate::audit::Scope<Value<'p>>> {
        let py = run.py();
        let meta = run.getattr(intern!(py, "metadata"))?;
        let context = dict_field!(meta.cast::<PyDict>()?, "runtime_context");
        let binding = field(&context, "_mod_authorization")?;
        let user = run.getattr(intern!(py, "user_id"))?;
        let tenant = identity(&[(&context, "tenant_id")])?;
        let module = identity(&[
            (&binding, "mod_id"),
            (&context, "mod_id"),
            (&context, "active_mod_id"),
        ])?;
        Ok((user, tenant, module))
    }

    #[pyfunction]
    fn recovery_history<'p>(run: &Value<'p>) -> PyResult<Bound<'p, PyList>> {
        let py = run.py();
        let history = run
            .getattr(intern!(py, "metadata"))?
            .field("plan_revision")?
            .field("history")?;
        if let Ok(items) = history.cast_into::<PyList>() {
            if items.iter().all(|r| r.is_instance_of::<PyDict>()) {
                return Ok(items);
            }
        }
        Ok(PyList::empty(py))
    }

    #[pyfunction]
    fn recovery_status<'p>(run: &Value<'p>) -> PyResult<Dict<'p>> {
        let py = run.py();
        let data = run
            .getattr(intern!(py, "metadata"))?
            .field("recovery_learning")?
            .field("evaluation")?;
        Ok(data
            .cast_into::<PyDict>()
            .unwrap_or_else(|_| PyDict::new(py)))
    }

    // Codex Guardian scans newest evidence first. Keep the recorded time
    // authoritative even when the stored event payload has its own timestamp.
    #[pyfunction(signature=(run, candidate_id=None))]
    fn recovery_promotion<'p>(
        run: &Value<'p>,
        candidate_id: Option<&Value<'p>>,
    ) -> PyResult<Dict<'p>> {
        let py = run.py();
        let events = run.getattr(intern!(py, "events"))?;
        for event in events.cast::<PyList>()?.iter().rev() {
            if !event
                .getattr(intern!(py, "event_type"))?
                .eq(intern!(py, "recovery.strategy_promoted"))?
            {
                continue;
            }
            let data = event.getattr(intern!(py, "data"))?;
            if let Some(id) = candidate_id {
                if id.is_truthy()? && !data.field("candidate_id")?.eq(id)? {
                    continue;
                }
            }
            let copy = data.cast::<PyDict>()?.copy()?;
            copy.set_item(
                intern!(py, "promoted_at"),
                event.getattr(intern!(py, "created_at"))?,
            )?;
            return Ok(copy);
        }
        Ok(PyDict::new(py))
    }

    #[pyfunction]
    fn recovery_withdrawn(run: &Value<'_>, candidate_id: &Value<'_>) -> PyResult<bool> {
        let py = run.py();
        let events = run.getattr(intern!(py, "events"))?;
        for event in events.cast::<PyList>()?.iter() {
            if event
                .getattr(intern!(py, "event_type"))?
                .eq(intern!(py, "recovery.strategy_withdrawn"))?
                && event
                    .getattr(intern!(py, "data"))?
                    .field("candidate_id")?
                    .eq(candidate_id)?
            {
                return Ok(true);
            }
        }
        Ok(false)
    }

    #[pyfunction]
    fn recovery_signal(run: &Value<'_>) -> PyResult<bool> {
        let py = run.py();
        if !recovery_history(run)?.is_empty() || !recovery_status(run)?.is_empty() {
            return Ok(true);
        }
        let events = run.getattr(intern!(py, "events"))?;
        for event in events.cast::<PyList>()?.iter() {
            let kind = event.getattr(intern!(py, "event_type"))?;
            if kind.eq(intern!(py, "recovery.strategy_promoted"))?
                || kind.eq(intern!(py, "recovery.strategy_adopted"))?
            {
                return Ok(true);
            }
        }
        Ok(false)
    }

    // Like Codex Guardian feedback, retain proofs only inside the selected
    // scope. A matching method alone cannot cross tenants or failure contexts.
    #[pyfunction]
    fn recovery_evaluation<'p>(
        sample: &Dict<'p>,
        samples: &Dict<'p>,
        parse: &Value<'p>,
        digest: &Value<'p>,
    ) -> PyResult<Dict<'p>> {
        let py = sample.py();
        let rows = PyList::empty(py);
        let proofs = PyList::empty(py);
        let scope = sample.as_any().get_item(intern!(py, "scope"))?;
        let basis = sample.as_any().get_item(intern!(py, "basis_digest"))?;
        let strategy = sample.as_any().get_item(intern!(py, "strategy_digest"))?;
        for (_, row) in samples.iter() {
            if row.get_item(intern!(py, "scope"))?.eq(&scope)?
                && row.get_item(intern!(py, "basis_digest"))?.eq(&basis)?
                && row
                    .get_item(intern!(py, "strategy_digest"))?
                    .eq(&strategy)?
            {
                proofs.append((
                    row.get_item(intern!(py, "run_id"))?,
                    row.get_item(intern!(py, "proof_digest"))?,
                ))?;
                rows.append(row)?;
            }
        }
        let score = recovery_metrics(
            rows.as_any(),
            &sample.as_any().get_item(intern!(py, "root_family"))?,
            &sample.as_any().get_item(intern!(py, "finished_at"))?,
            parse,
        )?;
        proofs.sort()?;
        let proof = object!(py; candidate_id: sample.as_any().get_item(intern!(py, "candidate"))?.get_item(intern!(py, "candidate_id"))?,
            training_proof: sample.as_any().get_item(intern!(py, "proof_digest"))?, score:&score, proofs: proofs);
        score.set_item(intern!(py, "evaluation_digest"), digest.call1((proof,))?)?;
        Ok(score)
    }

    #[pyfunction]
    fn recovery_metrics<'p>(
        rows: &Value<'p>,
        training: &Value<'p>,
        finished: &Value<'p>,
        parse: &Value<'p>,
    ) -> PyResult<Dict<'p>> {
        let (qualified, rate, accepted) =
            recovery_score(rows, training, &parse.call1((finished,))?, parse)?;
        Ok(
            object!(rows.py(); qualified:qualified, independent_sample_count:accepted.len(), recovery_success_rate:rate,
            baseline_success_rate:0.0, improvement:rate, holdout_families:accepted),
        )
    }

    #[pyfunction]
    fn recovery_score<'py>(
        rows: &Value<'py>,
        training: &Value<'py>,
        cutoff: &Value<'py>,
        parse: &Value<'py>,
    ) -> PyResult<(bool, f64, Vec<Dict<'py>>)> {
        let py = rows.py();
        if cutoff.is_none() {
            return Ok((false, 0., vec![]));
        }
        let indices = PyDict::new(py);
        let score = super::recovery_score(
            rows.try_iter()?
                .map(|item| Ok(item?.cast_into::<PyDict>()?)),
            |row| {
                let key = dict_field!(row, "root_family");
                let started = parse.call1((dict_field!(row, "baseline_started_at"),))?;
                if !key.is_instance_of::<PyString>()
                    || !key.is_truthy()?
                    || key.eq(training)?
                    || started.is_none()
                    || started.le(cutoff)?
                    || !dict_field!(row, "baseline_success").is(PyBool::new(py, false))
                {
                    return Ok(None);
                }
                if let Some(i) = indices.get_item(&key)? {
                    return i.extract::<usize>().map(Some);
                }
                let index = indices.len();
                indices.set_item(key, index)?;
                Ok(Some(index))
            },
            |row| {
                let success = dict_field!(row, "success");
                Ok(success
                    .is_instance_of::<PyBool>()
                    .then(|| success.is(PyBool::new(py, true))))
            },
        )?;
        let roots = indices.keys();
        roots.sort()?;
        let mut accepted = Vec::with_capacity(score.families.len());
        for root in roots.iter() {
            let index = indices.as_any().get_item(&root)?.extract::<usize>()?;
            let Some(family) = score.families.get(&index) else {
                continue;
            };
            // Most holdouts have one parent and at most one sibling.
            // Retain Python string order and deduplicate repeated run IDs.
            let ids = PyList::empty(py);
            let seen = (family.confirmed.len() > 2)
                .then(|| PySet::empty(py))
                .transpose()?;
            for row in &family.confirmed {
                let id = row.as_any().get_item(intern!(py, "run_id"))?.str()?;
                if let Some(set) = &seen {
                    if set.contains(&id)? {
                        continue;
                    }
                    set.add(&id)?;
                } else if !ids.is_empty() && ids.get_item(0)?.eq(&id)? {
                    continue;
                }
                ids.append(id)?;
            }
            if ids.len() > 1 {
                ids.sort()?;
            }
            accepted.push(object!(py; root_family: root, success: !family.failed, run_ids: ids));
        }
        Ok((score.qualified, score.rate, accepted))
    }

    #[pyfunction]
    fn recovery_lineage(
        state: &Dict<'_>,
        promotion: &Dict<'_>,
        sample: &Dict<'_>,
    ) -> PyResult<bool> {
        let sample = sample.as_any();
        let candidate = sample.get_item("candidate")?.get_item("candidate_id")?;
        let strategy = sample.get_item("strategy_digest")?;
        super::recovery_lineage(
            state.as_any(),
            promotion.as_any(),
            &candidate,
            &strategy,
            || sample.get_item("basis_digest"),
        )
    }

    #[pyfunction]
    fn recovery_baseline<'py>(
        calls: &Bound<'py, PyList>,
    ) -> PyResult<Option<(Value<'py>, Bound<'py, PyList>)>> {
        let mut first: Option<Value<'py>> = None;
        let py = calls.py();
        let ids = PyList::empty(py);
        for call in calls.iter() {
            let started = call.getattr(intern!(py, "started_at"))?;
            if !started.is_truthy()? || !call.getattr(intern!(py, "finished_at"))?.is_truthy()? {
                return Ok(None);
            }
            if first
                .as_ref()
                .map(|before| started.lt(before))
                .transpose()?
                .unwrap_or(true)
            {
                first = Some(started);
            }
            ids.append(call.getattr(intern!(py, "call_id"))?)?;
        }
        ids.sort()?;
        Ok(first.map(|time| (time, ids)))
    }

    /// Look only in the scoped snapshot. Adoption names one original source;
    /// withdrawal invalidates the same method and basis across that snapshot.
    #[pyfunction]
    fn recovery_evidence<'p>(
        rows: &Bound<'p, PyList>,
        sample: &Dict<'p>,
        promotion: &Dict<'p>,
    ) -> PyResult<(bool, Bound<'p, PyList>)> {
        let py = rows.py();
        let adopted = PyList::empty(py);
        let mut invalid = false;
        let source = dict_field!(sample, "run_id");
        let strategy = dict_field!(sample, "strategy_digest");
        let basis = dict_field!(sample, "basis_digest");
        let finished = dict_field!(sample, "finished_at");
        let version = dict_field!(promotion, "policy_version");
        let candidate = dict_field!(sample, "candidate").get_item("candidate_id")?;
        for run in rows.iter() {
            let events = run.getattr(intern!(py, "events"))?;
            for event in events.cast::<PyList>()?.iter() {
                let kind = event.getattr(intern!(py, "event_type"))?;
                let withdrawal = !invalid && kind.eq(intern!(py, "recovery.strategy_withdrawn"))?;
                if !withdrawal
                    && (promotion.is_empty()
                        || !kind.eq(intern!(py, "recovery.strategy_adopted"))?)
                {
                    continue;
                }
                let data = event.getattr(intern!(py, "data"))?.cast_into::<PyDict>()?;
                if !dict_field!(&data, "strategy_digest").eq(&strategy)? {
                    continue;
                }
                if withdrawal {
                    invalid = dict_field!(&data, "basis_digest").eq(&basis)?
                        && event.getattr(intern!(py, "created_at"))?.ge(&finished)?;
                } else if dict_field!(&data, "source_run_id").eq(&source)?
                    && dict_field!(&data, "candidate_id").eq(&candidate)?
                    && dict_field!(&data, "policy_version").eq(&version)?
                {
                    adopted.append((&run, dict_field!(&data, "plan_version")))?;
                }
            }
        }
        Ok((invalid, adopted))
    }

    /// Re-evaluate a published recommendation from original evidence. Losing
    /// qualification withdraws it permanently; a shadow never becomes authority.
    #[pyfunction]
    fn recovery_decision<'p>(
        state: &Dict<'p>,
        promotion: &Dict<'p>,
        sample: &Dict<'p>,
        score: &Dict<'p>,
        invalid: bool,
        adverse: &Value<'p>,
        missing: bool,
    ) -> PyResult<(Dict<'p>, &'static str)> {
        let py = state.py();
        let published = !promotion.is_empty();
        let qualified = !invalid && dict_field!(score, "qualified").is_truthy()?;
        let decision = super::recovery_decision(
            !sample.is_empty(),
            published,
            qualified,
            missing,
            || recovery_lineage(state, promotion, sample),
            || Ok(!adverse.is_none() && adverse.call0()?.is_truthy()?),
            || dict_field!(state, "status").eq("active"),
        )?;
        if let Advice::Withdraw(reason) = decision {
            let result = state.copy()?;
            result.set_item("status", "withdrawn")?;
            result.set_item("withdrawn", true)?;
            result.set_item("withdrawal_reason", reason)?;
            return Ok((result, "withdraw"));
        }
        let value = |key| {
            state
                .get_item(key)
                .map(|v| v.unwrap_or_else(|| intern!(py, "").clone().into_any()))
        };
        let result = object!(py;
            protocol: "xcagi.recovery-advice.v1",
            candidate_id: dict_field!(sample, "candidate").get_item("candidate_id")?,
            source_run_id: dict_field!(sample, "run_id"),
            strategy_digest: dict_field!(sample, "strategy_digest"),
            basis_digest: dict_field!(sample, "basis_digest"),
            advisory_only: true, decision_owner: "original_native_runtime",
            status: if qualified { "active" } else { "shadow" }, withdrawn: false,
            policy_version: value("policy_version")?,
            previous_candidate_id: value("previous_candidate_id")?,
        );
        result.update(score.as_mapping())?;
        if decision == Advice::Retain {
            result.set_item("promoted_at", value("promoted_at")?)?;
        }
        let action = if decision == Advice::Promote {
            "promote"
        } else {
            ""
        };
        Ok((result, action))
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add(
            "ROUTING_ACTIONS",
            pyo3::types::PyTuple::new(m.py(), ROUTING_ACTIONS)?,
        )?;
        m.add("ROUTING_FEATURE_DIM", ROUTING_FEATURE_DIM)?;
        native_functions!(m;
            intent_processor, valid_features, valid_learning_reward, logged_propensity,
            supported_propensities, memory_source_review, recovery_evidence, recovery_decision,
            recovery_score, recovery_rank, recovery_lineage, recovery_baseline, recovery_signatures,
            recovery_method, recovery_metrics, recovery_evaluation,
            recovery_family, recovery_scope, recovery_history, recovery_status,
            recovery_promotion, recovery_withdrawn, recovery_signal,
        )
    }
}
