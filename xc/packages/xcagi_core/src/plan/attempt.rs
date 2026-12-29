//! Like Codex ResponsesStreamRetryState and rollout_budget, never replenish a
//! consumed allowance when the next proposal arrives. XCAGI additionally ties
//! a reservation to durable, independently verified progress on the same run.
use crate::context::Meter;

pub const ATTEMPTS: usize = 4;
pub const UNCHANGED: usize = 2;
type Denial = (&'static str, &'static str);
type Decision<T> = Result<T, Denial>;

pub fn version<V: Meter>(state: &V) -> Result<Option<V::Count>, V::Error> {
    if !state.is_object() && state.truthy()? {
        return Ok(None);
    }
    count_or_zero(state, "version")
}
fn count_or_zero<V: Meter>(state: &V, key: &'static str) -> Result<Option<V::Count>, V::Error> {
    match state.get(key)? {
        Some(n) => n.count(0),
        None => Ok(Some(state.constant(0))),
    }
}
fn ceiling<V: Meter>(
    limits: &V,
    key: &'static str,
    maximum: usize,
) -> Result<Option<usize>, V::Error> {
    Ok(match limits.get(key)? {
        None => Some(maximum),
        Some(n) => n.bounded(maximum),
    })
}
pub struct Ledger<V: Meter> {
    current: V::Count,
    rows: Vec<V>,
    pub maximum: usize,
    pub unchanged: usize,
}
const INVALID: &str = "revision_state_invalid";
impl<V: Meter> Ledger<V> {
    pub fn read(state: &V) -> Result<Decision<Self>, V::Error> {
        if !state.is_object() {
            return Ok(Err((INVALID, "计划修订账本无效，保留原任务")));
        }
        let attempts = state.get("attempts")?;
        let limits = state.get("limits")?;
        let bad = (INVALID, "计划修订计数或上限无效");
        let Some(current) = version(state)? else {
            return Ok(Err(bad));
        };
        if attempts.as_ref().is_some_and(|a| !a.is_list())
            || limits.as_ref().is_some_and(|l| !l.is_object())
        {
            return Ok(Err(bad));
        }
        let limits = limits.unwrap_or_else(|| state.null());
        let (Some(maximum), Some(unchanged)) = (
            ceiling(&limits, "max_attempts", ATTEMPTS)?,
            ceiling(&limits, "max_without_progress", UNCHANGED)?,
        ) else {
            return Ok(Err((INVALID, "原任务重拆上限无效")));
        };
        let mut rows = Vec::<V>::new();
        if let Some(entries) = attempts.as_ref().and_then(|a| a.list()) {
            if entries.len() > ATTEMPTS {
                return Ok(Err((INVALID, "原任务重拆历史超过宿主上限")));
            }
            let malformed = (INVALID, "原任务重拆历史身份无效");
            for row in entries {
                let id = row.field("attempt_id")?;
                let Some(base) = row.field("base_version")?.count(0)? else {
                    return Ok(Err(malformed));
                };
                if !id.is_string() || !id.truthy()? || V::compare(&base, &current)?.is_gt() {
                    return Ok(Err(malformed));
                }
                for prev in &rows {
                    if id.same(&prev.field("attempt_id")?)? {
                        return Ok(Err(malformed));
                    }
                }
                for key in ["proposal_digest", "progress_digest"] {
                    if row
                        .field(key)?
                        .string()
                        .is_none_or(|s| s.chars().count() != 64)
                    {
                        return Ok(Err(malformed));
                    }
                }
                rows.push(row);
            }
        }
        Ok(Ok(Self {
            current,
            rows,
            maximum,
            unchanged,
        }))
    }

    pub fn reserve(
        &self,
        expected: &V,
        id: &V,
        proposal: &V,
        digest: impl FnOnce() -> Result<V, V::Error>,
        budget: impl FnOnce() -> Result<(), V::Error>,
        progress: impl FnOnce() -> Result<V, V::Error>,
    ) -> Result<Decision<Reservation<V>>, V::Error> {
        let conflict = ("revision_conflict", "原计划已变化，请重新读取任务证据");
        let Some(n) = expected.clone().count(0)? else {
            return Ok(Err(conflict));
        };
        if !V::compare(&n, &self.current)?.is_eq() {
            return Ok(Err(conflict));
        }
        if id
            .string()
            .is_none_or(|s| s.is_empty() || s.chars().take(161).count() > 160)
        {
            return Ok(Err(("revision_attempt_invalid", "计划修订尝试身份无效")));
        }
        if !proposal.is_object() {
            return Ok(Err((
                "revision_proposal_invalid",
                "替代计划必须是结构化对象",
            )));
        }
        let hash = digest()?;
        for row in &self.rows {
            if row.field("attempt_id")?.same(id)? {
                if !row.field("base_version")?.same(expected)?
                    || !row.field("proposal_digest")?.same(&hash)?
                {
                    return Ok(Err((
                        "revision_attempt_conflict",
                        "同一尝试不能更换替代计划",
                    )));
                }
                return Ok(Ok(Reservation::Replay(row.clone())));
            }
        }
        budget()?;
        if self.rows.len() >= self.maximum {
            return Ok(Err((
                "revision_attempts_exhausted",
                "原任务累计重拆次数已达上限",
            )));
        }
        let progress = progress()?;
        if !progress_available(self.rows.iter().cloned(), &progress, self.unchanged)? {
            return Ok(Err((
                "revision_no_progress",
                "没有新增已核验成果，停止重复重拆",
            )));
        }
        Ok(Ok(Reservation::New(hash, progress)))
    }
}

pub enum Reservation<V> {
    Replay(V),
    New(V, V),
}

fn progress_available<V: Meter>(
    rows: impl Iterator<Item = V>,
    progress: &V,
    max: usize,
) -> Result<bool, V::Error> {
    let mut count = 0;
    for row in rows {
        count += usize::from(row.field("progress_digest")?.same(progress)?);
    }
    Ok(count < max)
}

pub fn candidate<V: Meter>(
    state: &V,
    fingerprint: &V,
    current: impl FnOnce() -> Result<V, V::Error>,
) -> Result<Decision<()>, V::Error> {
    let mut seen = false;
    if let Some(history) = state.get("history")? {
        let invalid = (INVALID, "原计划历史无效");
        let Some(rows) = history.list() else {
            return Ok(Err(invalid));
        };
        for row in rows {
            if !row.is_object() {
                return Ok(Err(invalid));
            }
            for key in ["fingerprint", "base_fingerprint"] {
                let value = row.field(key)?;
                seen |= value.is_string() && value.same(fingerprint)?;
            }
        }
    }
    if current()?.same(fingerprint)? || seen {
        return Ok(Err((
            "revision_duplicate_plan",
            "替代计划与已尝试计划等价，必须改变实际执行方法",
        )));
    }
    Ok(Ok(()))
}

pub fn search_width(
    failed: usize,
    nodes: usize,
    attempts: usize,
    money: usize,
    remaining: usize,
    rounds: usize,
) -> usize {
    if rounds == 0 {
        return 0;
    }
    8.min(2 + failed.min(6) + (nodes / 4).min(3))
        .min(attempts.saturating_mul(2))
        .min(money)
        .min(remaining)
}

/// Only settled batches may supply a parent. Never refine a sibling from
/// this batch, even when it was already visited earlier in declaration order.
pub fn child_depth(
    known: &std::collections::HashMap<String, usize>,
    id: &str,
    parent: &str,
    version_matches: bool,
    limit: usize,
) -> Decision<usize> {
    if known.contains_key(id) {
        return Err(("strategy_candidate_reused", "候选身份不能跨批次重复使用"));
    }
    if !version_matches {
        return Err(("strategy_context_stale", "候选不属于当前计划版本"));
    }
    let depth = if parent.is_empty() {
        0
    } else {
        known
            .get(parent)
            .ok_or(("strategy_parent_invalid", "候选只能细化已有已评估分支"))?
            .saturating_add(1)
    };
    if depth > limit {
        return Err(("strategy_depth_exhausted", "候选递归细化超过原任务深度上限"));
    }
    Ok(depth)
}

#[cfg(feature = "python")]
pub(crate) mod python {
    use super::*;
    use crate::context::View;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyList},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    type Dict<'p> = Bound<'p, PyDict>;

    fn check<T>(result: Decision<T>, error: &Obj<'_>) -> PyResult<T> {
        match result {
            Ok(v) => Ok(v),
            Err(detail) => Err(PyErr::from_value(error.call1(detail)?)),
        }
    }

    fn limits<'p>(book: &Ledger<Obj<'p>>, py: Python<'p>) -> PyResult<Dict<'p>> {
        let limits = PyDict::new(py);
        limits.set_item("max_attempts", book.maximum)?;
        limits.set_item("max_without_progress", book.unchanged)?;
        Ok(limits)
    }

    #[pyfunction]
    fn revision_ledger<'p>(state: &Obj<'p>, error: &Obj<'p>) -> PyResult<Dict<'p>> {
        limits(&check(Ledger::read(state)?, error)?, state.py())
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    fn revision_reservation<'p>(
        run: &Obj<'p>,
        id: &Obj<'p>,
        expected: &Obj<'p>,
        proposal: &Obj<'p>,
        digest: &Obj<'p>,
        budget: &Obj<'p>,
        progress: &Obj<'p>,
        error: &Obj<'p>,
    ) -> PyResult<(Obj<'p>, Option<Dict<'p>>)> {
        if matches!(
            run.getattr("status")?.string(),
            Some("completed" | "cancelled" | "paused" | "rejected")
        ) {
            return check(
                Err(("revision_run_inactive", "原任务已结束或暂停，不允许重拆")),
                error,
            );
        }
        let py = run.py();
        let state = run
            .getattr("metadata")?
            .get("plan_revision")?
            .unwrap_or_else(|| PyDict::new(py).into_any());
        let book = check(Ledger::read(&state)?, error)?;
        let request = book.reserve(
            expected,
            id,
            proposal,
            || digest.call1((proposal,)),
            || budget.call1((run,)).map(drop),
            || progress.call1((run,))?.get_item(1),
        )?;
        match check(request, error)? {
            Reservation::Replay(row) => Ok((row, None)),
            Reservation::New(hash, observed) => {
                let record = PyDict::new(py);
                record.set_item("attempt_id", id)?;
                record.set_item("base_version", expected)?;
                record.set_item("proposal_digest", hash)?;
                record.set_item("progress_digest", observed)?;
                Ok((record.into_any(), Some(limits(&book, py)?)))
            }
        }
    }

    #[pyfunction]
    fn revision_candidate(
        state: &Obj<'_>,
        fingerprint: &Obj<'_>,
        current: &Obj<'_>,
        identify: &Obj<'_>,
        error: &Obj<'_>,
    ) -> PyResult<()> {
        check(
            candidate(state, fingerprint, || identify.call1((current,)))?,
            error,
        )
    }

    #[pyfunction]
    fn strategy_progress_available(
        rows: &Bound<'_, PyList>,
        progress: &Obj<'_>,
        maximum: usize,
    ) -> PyResult<bool> {
        progress_available(rows.iter(), progress, maximum)
    }

    #[pyfunction]
    fn strategy_capacity<'p>(
        state: &Dict<'p>,
        run: &Obj<'p>,
        budget: &Obj<'p>,
        error: &Obj<'p>,
    ) -> PyResult<Dict<'p>> {
        let metadata = run.getattr("metadata")?;
        let revision = metadata.field("plan_revision")?;
        let invalid = ("strategy_state_invalid", "原计划修订次数无效");
        // View::field treats missing keys as null. A damaged non-empty
        // container must not silently acquire a fresh search allowance.
        let limits = revision.field("limits")?;
        if (!revision.is_object() && revision.truthy()?)
            || (!limits.is_object() && limits.truthy()?)
        {
            return check(Err(invalid), error);
        }
        let Some(maximum) = ceiling(&limits, "max_attempts", ATTEMPTS)? else {
            return check(Err(invalid), error);
        };
        let used = match revision.get("attempts")? {
            None => 0,
            Some(rows) if rows.is_list() => rows.len()?,
            _ => return check(Err(invalid), error),
        };
        let plan = metadata.field("plan")?;
        if !plan.is_object() && plan.truthy()? {
            return check(Err(invalid), error);
        }
        let nodes = plan.field("nodes")?;
        let count = if nodes.truthy()? { nodes.len()? } else { 0 };
        let mut failed = 0;
        for step in run.getattr("steps")?.try_iter()? {
            failed += usize::from(step?.getattr("status")?.eq("failed")?);
        }
        let available = budget.call1((&metadata,))?;
        let Some(spent) = count_or_zero(&metadata, "ai_cost_units_total")? else {
            return check(
                Err(("strategy_budget_invalid", "原任务已用费用无效")),
                error,
            );
        };
        let money = if available.is_none() {
            8
        } else {
            let remaining = available.sub(spent)?;
            if remaining.ge(8)? {
                8
            } else if remaining.le(0)? {
                0
            } else {
                remaining.extract()?
            }
        };
        let batches = state.as_any().get_item("batches")?;
        let rounds = batches.len()?;
        let mut total = 0;
        for batch in batches.try_iter()? {
            total += batch?.get_item("candidates")?.len()?;
        }
        let bounds = state
            .as_any()
            .get_item("limits")?
            .cast_into::<PyDict>()?
            .copy()?;
        let left = |key: &str, n| -> PyResult<usize> {
            Ok(bounds
                .as_any()
                .get_item(key)?
                .extract::<usize>()?
                .saturating_sub(n))
        };
        let remaining = left("max_candidates", total)?;
        let turns = left("max_rounds", rounds)?;
        bounds.set_item("candidates_used", total)?;
        bounds.set_item("rounds_used", rounds)?;
        bounds.set_item("remaining_candidates", remaining)?;
        bounds.set_item("remaining_rounds", turns)?;
        bounds.set_item(
            "max_candidates_per_batch",
            search_width(
                failed,
                count,
                maximum.saturating_sub(used),
                money,
                remaining,
                turns,
            ),
        )?;
        Ok(bounds)
    }

    #[pyfunction]
    fn strategy_depths<'p>(
        candidates: &Bound<'p, PyList>,
        known: std::collections::HashMap<String, usize>,
        base: &Obj<'p>,
        maximum: usize,
        error: &Obj<'p>,
    ) -> PyResult<Dict<'p>> {
        let depths = PyDict::new(base.py());
        for item in candidates.iter() {
            let id = item.getattr("candidate_id")?;
            let parent = item.getattr("parent_candidate_id")?;
            let matches = item
                .getattr("revision")?
                .getattr("base_version")?
                .eq(base)?;
            let depth = check(
                child_depth(&known, id.extract()?, parent.extract()?, matches, maximum),
                error,
            )?;
            depths.set_item(id, depth)?;
        }
        Ok(depths)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(strategy_depths, m)?)?;
        m.add("STRATEGY_UNCHANGED_LIMIT", UNCHANGED)?;
        m.add_function(wrap_pyfunction!(revision_ledger, m)?)?;
        m.add_function(wrap_pyfunction!(revision_reservation, m)?)?;
        m.add_function(wrap_pyfunction!(revision_candidate, m)?)?;
        m.add_function(wrap_pyfunction!(strategy_capacity, m)?)?;
        m.add_function(wrap_pyfunction!(strategy_progress_available, m)?)
    }
}

#[test]
fn checkpoint_replay_never_charges_or_reopens_a_stale_reservation() {
    use serde_json::json;
    let digest = json!("a".repeat(64));
    let state = json!({"version":3,"limits":{"max_without_progress":1},"attempts":[{
        "attempt_id":"a","base_version":3,"proposal_digest":digest,"progress_digest":digest
    }]});
    let book = Ledger::read(&&state).unwrap().unwrap();
    let id = json!("a");
    let proposal = json!({});
    let n = json!(3);
    assert!(matches!(
        book.reserve(
            &&n,
            &&id,
            &&proposal,
            || Ok(&digest),
            || unreachable!(),
            || unreachable!()
        ),
        Ok(Ok(Reservation::Replay(_)))
    ));
    let other = json!("b");
    assert!(matches!(
        book.reserve(
            &&n,
            &&other,
            &&proposal,
            || Ok(&digest),
            || Ok(()),
            || Ok(&digest)
        ),
        Ok(Err(("revision_no_progress", _)))
    ));
    assert!(matches!(
        book.reserve(
            &&json!(false),
            &&other,
            &&proposal,
            || unreachable!(),
            || unreachable!(),
            || unreachable!()
        ),
        Ok(Err(("revision_conflict", _)))
    ));
    assert!(Ledger::read(
        &&json!({"attempts":[state["attempts"][0],state["attempts"][0]],"version":3})
    )
    .unwrap()
    .is_err());
    assert_eq!(search_width(9, 16, 1, 5, 5, 1), 2);
    assert_eq!(search_width(1, 4, 4, 3, 9, 0), 0);
}
