//! Codex rollout_budget.rs posts consumed usage before enforcing the remaining
//! allowance. XCAGI receipts use exact integer units, including values beyond
//! machine widths. Keep arithmetic on the original integer protocol throughout.
use std::collections::BTreeSet;

pub const LIMITS: [&str; 4] = [
    "ai_cost_budget_units",
    "cost_budget_units",
    "max_ai_cost_units",
    "budget_units",
];
pub const INVALID: &str = "ai_cost_budget_invalid_fields";
pub const USED: &str = "ai_cost_units_total";

/// Only validated integer amounts enter these operations. A failed operation
/// must stop admission, never saturate the projected cost or narrow a receipt.
pub trait Units: Clone {
    type Error;
    fn zero(&self) -> Self;
    fn below(&self, rhs: &Self) -> Result<bool, Self::Error>;
    fn plus(&self, rhs: &Self) -> Result<Self, Self::Error>;
    fn minus(&self, rhs: &Self) -> Result<Self, Self::Error>;
    fn product(&self, rhs: &Self) -> Result<Self, Self::Error>;
    fn per_call(&self, scale: u32) -> Result<Self, Self::Error>;
}

impl Units for u128 {
    type Error = &'static str;
    fn zero(&self) -> Self {
        0
    }
    fn below(&self, rhs: &Self) -> Result<bool, Self::Error> {
        Ok(self < rhs)
    }
    fn plus(&self, rhs: &Self) -> Result<Self, Self::Error> {
        self.checked_add(*rhs).ok_or("cost overflow")
    }
    fn minus(&self, rhs: &Self) -> Result<Self, Self::Error> {
        self.checked_sub(*rhs).ok_or("cost underflow")
    }
    fn product(&self, rhs: &Self) -> Result<Self, Self::Error> {
        self.checked_mul(*rhs).ok_or("cost overflow")
    }
    fn per_call(&self, scale: u32) -> Result<Self, Self::Error> {
        self.checked_div(scale.into()).ok_or("zero cost multiplier")
    }
}

pub fn remaining<U: Units>(limit: &U, amount: &U) -> Result<U, U::Error> {
    if amount.below(limit)? {
        limit.minus(amount)
    } else {
        Ok(limit.zero())
    }
}

#[derive(Default)]
pub struct Cap<U> {
    pub limit: Option<U>,
    invalid: BTreeSet<String>,
}
impl<U: Units> Cap<U> {
    /// Missing fields are not constraints. A present, invalid amount blocks
    /// admission even if a later source offers a larger valid limit.
    pub fn constrain(
        &mut self,
        field: &str,
        amount: Option<U>,
        zero: impl FnOnce() -> U,
    ) -> Result<(), U::Error> {
        let value = amount.unwrap_or_else(|| {
            self.invalid.insert(field.into());
            zero()
        });
        if match &self.limit {
            Some(limit) => value.below(limit)?,
            None => true,
        } {
            self.limit = Some(value);
        }
        Ok(())
    }
    pub fn budget(
        self,
        current: impl FnOnce() -> Result<Option<U>, U::Error>,
        retain: impl FnOnce(&mut BTreeSet<String>) -> Result<(), U::Error>,
    ) -> Result<Option<Budget<U>>, U::Error> {
        let Some(limit) = self.limit else {
            return Ok(None);
        };
        let current = current()?;
        let left = match &current {
            Some(value) => remaining(&limit, value)?,
            None => limit.zero(),
        };
        let mut invalid = self.invalid;
        retain(&mut invalid)?;
        Ok(Some(Budget {
            limit,
            current,
            left,
            invalid: invalid.into_iter().collect(),
        }))
    }
}

pub struct Budget<U> {
    pub limit: U,
    pub current: Option<U>,
    pub left: U,
    pub invalid: Vec<String>,
}
pub struct Refusal<U> {
    pub code: &'static str,
    pub message: &'static str,
    pub projected: Option<U>,
    pub invalid: Vec<String>,
}

impl<U: Units> Budget<U> {
    pub fn commit(&self) -> Result<(U, bool), U::Error> {
        let exceeded = match &self.current {
            Some(n) => self.limit.below(n)?,
            None => true,
        };
        Ok(if self.invalid.is_empty() {
            (self.left.clone(), exceeded)
        } else {
            (self.limit.zero(), true)
        })
    }

    pub fn assess(&self, extra: Option<&U>) -> Result<Option<Refusal<U>>, U::Error> {
        let mut invalid = self.invalid.clone();
        if self.current.is_none() {
            invalid.push(USED.into());
        }
        if extra.is_none() {
            invalid.push("additional_cost_units".into());
        }
        let projected = match (&self.current, extra) {
            (Some(a), Some(b)) => Some(a.plus(b)?),
            _ => None,
        };
        if let Some(cost) = &projected {
            if invalid.is_empty() && !self.limit.below(cost)? {
                return Ok(None);
            }
        }
        let (code, message) = if invalid.is_empty() {
            ("ai_cost_budget_exceeded", "AI cost budget exceeded")
        } else {
            ("ai_cost_budget_invalid", "AI cost budget is invalid")
        };
        Ok(Some(Refusal {
            code,
            message,
            projected,
            invalid,
        }))
    }
}

pub fn child_cost_units<U: Units, I: IntoIterator<Item = Result<Option<U>, U::Error>>>(
    reported: U,
    calls: impl Fn(&'static str) -> Result<I, U::Error>,
) -> Result<Option<U>, U::Error> {
    let mut recorded = reported.zero();
    for key in ["tool_calls", "llm_calls"] {
        for amount in calls(key)? {
            let Some(n) = amount? else {
                return Ok(None);
            };
            recorded = recorded.plus(&n)?;
        }
    }
    Ok(Some(if reported.below(&recorded)? {
        recorded
    } else {
        reported
    }))
}

/// A final receipt releases the entire reservation even with no new charge.
pub fn release<'a, U: Units>(
    state: &str,
    reserve: &'a U,
    delta: &'a U,
) -> Result<(bool, &'a U), U::Error> {
    let settled = matches!(
        state,
        "completed" | "failed" | "cancelled" | "rejected" | "blocked"
    );
    Ok((
        settled,
        if settled || reserve.below(delta)? {
            reserve
        } else {
            delta
        },
    ))
}

pub fn parent_headroom<U: Units>(
    key: &str,
    multiplier: u32,
    zero: U,
    read: impl Fn(&str, &str) -> Result<Option<U>, U::Error>,
) -> Result<U, U::Error> {
    for (section, field, scale) in [
        ("verification_budget", "per_call_cost_units", 1),
        (key, "cost_units", multiplier),
    ] {
        if let Some(cost) = read(section, field)? {
            if zero.below(&cost)? {
                let unit = cost.per_call(scale)?;
                return unit.plus(&unit);
            }
        }
    }
    Ok(zero)
}

pub fn review_reserve<U: Units>(
    calls: U,
    limit: &U,
    used: &U,
    unit: &U,
) -> Result<(U, U), U::Error> {
    let available = remaining(limit, used)?;
    let count = if available.below(&calls)? {
        available
    } else {
        calls
    };
    let amount = count.product(unit)?;
    Ok((count, amount))
}

#[test]
fn no_free_admission_on_invalid_constraints_or_overflow() {
    let mut cap = Cap::<u128>::default();
    cap.constrain(LIMITS[0], Some(u128::MAX), || 0).unwrap();
    let budget = cap
        .budget(|| Ok(Some(u128::MAX)), |_| Ok(()))
        .unwrap()
        .unwrap();
    assert!(budget.assess(Some(&0)).unwrap().is_none());
    assert!(budget.assess(Some(&1)).is_err());
    assert!(review_reserve(2, &2, &0, &u128::MAX).is_err());
    let mut cap = Cap::<u128>::default();
    cap.constrain(LIMITS[1], None, || 0).unwrap();
    cap.constrain(LIMITS[0], Some(500), || 0).unwrap();
    let budget = cap.budget(|| Ok(Some(0)), |_| Ok(())).unwrap().unwrap();
    assert_eq!(
        budget.assess(Some(&0)).unwrap().unwrap().code,
        "ai_cost_budget_invalid"
    );
    assert_eq!(budget.commit().unwrap(), (0, true));
    assert_eq!(release("completed", &30u128, &0), Ok((true, &30)));
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
#[path = "cost"]
mod python {
    use super::{remaining, Budget, Cap, Units, INVALID, LIMITS, USED};
    use crate::verification::{child, Row};
    use pyo3::{
        exceptions::{PyOverflowError, PyValueError},
        intern,
        prelude::*,
        types::{PyDict, PyFloat, PyInt, PyList, PyString, PyTuple},
    };
    type Obj<'p> = Bound<'p, PyAny>;
    impl Units for Obj<'_> {
        type Error = PyErr;
        fn zero(&self) -> Self {
            zero(self.py())
        }
        fn below(&self, rhs: &Self) -> PyResult<bool> {
            self.lt(rhs)
        }
        fn plus(&self, rhs: &Self) -> PyResult<Self> {
            self.add(rhs)
        }
        fn minus(&self, rhs: &Self) -> PyResult<Self> {
            self.sub(rhs)
        }
        fn product(&self, rhs: &Self) -> PyResult<Self> {
            self.mul(rhs)
        }
        fn per_call(&self, scale: u32) -> PyResult<Self> {
            self.floor_div(scale)
        }
    }
    fn zero(py: Python<'_>) -> Obj<'_> {
        0i32.into_pyobject(py).unwrap().into_any()
    }

    #[pyfunction]
    fn parse_cost_units<'p>(value: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
        if value.is_exact_instance_of::<PyInt>() {
            return Ok(value.ge(0)?.then(|| value.clone()));
        }
        let py = value.py();
        let float = value.is_exact_instance_of::<PyFloat>();
        if !float && !value.is_exact_instance_of::<PyString>() {
            return Ok(None);
        }
        match py.get_type::<PyInt>().call1((value,)) {
            Ok(v) => Ok((v.ge(0)? && (!float || value.eq(&v)?)).then_some(v)),
            Err(e)
                if e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyOverflowError>(py) =>
            {
                Ok(None)
            }
            Err(e) => Err(e),
        }
    }

    impl<'p> Cap<Obj<'p>> {
        fn empty() -> Self {
            Self {
                limit: None,
                invalid: Default::default(),
            }
        }
        fn tighten(&mut self, row: &Row<'p>) -> PyResult<()> {
            for key in LIMITS {
                let Some(v) = row.get_item(key)?.filter(|v| !v.is_none()) else {
                    continue;
                };
                self.constrain(key, parse_cost_units(&v)?, || zero(row.py()))?;
            }
            Ok(())
        }
        fn include(&mut self, sources: &Bound<'p, PyTuple>) -> PyResult<()> {
            for value in sources.iter() {
                if let Ok(row) = value.cast::<PyDict>() {
                    self.tighten(row)?;
                }
            }
            Ok(())
        }
    }

    #[pyfunction(signature=(*sources))]
    fn extract_ai_cost_budget_units<'p>(sources: &Bound<'p, PyTuple>) -> PyResult<Option<Obj<'p>>> {
        let mut cap = Cap::empty();
        cap.include(sources)?;
        Ok(cap.limit)
    }

    fn total<'p>(meta: &Row<'p>) -> PyResult<Option<Obj<'p>>> {
        match meta.get_item(USED)? {
            Some(v) => parse_cost_units(&v),
            None => Ok(Some(zero(meta.py()))),
        }
    }

    // Preview and commit inspect the same persisted errors and the tightest cap.
    fn budget<'p>(
        meta: &Row<'p>,
        sources: Option<&Bound<'p, PyTuple>>,
    ) -> PyResult<Option<Budget<Obj<'p>>>> {
        let mut cap = Cap::empty();
        cap.tighten(meta)?;
        if let Some(rows) = sources {
            cap.include(rows)?;
        }
        cap.budget(
            || total(meta),
            |bad| {
                if let Some(retained) = meta.get_item(INVALID)? {
                    if let Ok(items) = retained.cast::<PyList>() {
                        for item in items.iter() {
                            bad.insert(
                                item.extract::<&str>()
                                    .ok()
                                    .filter(|s| !s.is_empty())
                                    .unwrap_or(INVALID)
                                    .into(),
                            );
                        }
                    } else {
                        bad.insert(INVALID.into());
                    }
                }
                Ok(())
            },
        )
    }

    #[pyfunction]
    #[pyo3(signature=(meta,sources=None))]
    fn commit_budget<'p>(meta: &Row<'p>, sources: Option<&Bound<'p, PyTuple>>) -> PyResult<()> {
        let Some(budget) = budget(meta, sources)? else {
            return Ok(());
        };
        let (left, exceeded) = budget.commit()?;
        if !budget.invalid.is_empty() {
            meta.set_item(INVALID, budget.invalid)?;
        }
        meta.set_item(LIMITS[0], budget.limit)?;
        meta.set_item("ai_cost_budget_remaining_units", left)?;
        meta.set_item("ai_cost_budget_exceeded", exceeded)?;
        Ok(())
    }

    #[pyfunction]
    fn assess_budget<'p>(
        meta: &Row<'p>,
        additional: &Obj<'p>,
        scope: &Obj<'p>,
    ) -> PyResult<Option<Row<'p>>> {
        let Some(budget) = budget(meta, None)? else {
            return Ok(None);
        };
        let extra = parse_cost_units(additional)?;
        let Some(refusal) = budget.assess(extra.as_ref())? else {
            return Ok(None);
        };
        let py = meta.py();
        let result = PyDict::new(py);
        result.set_item("error_code", refusal.code)?;
        result.set_item("message", refusal.message)?;
        result.set_item(
            "scope",
            if scope.is_truthy()? {
                scope.str()?
            } else {
                intern!(py, "").clone()
            },
        )?;
        result.set_item("budget_units", budget.limit)?;
        result.set_item("current_units", budget.current)?;
        result.set_item("additional_cost_units", extra)?;
        result.set_item("projected_units", refusal.projected)?;
        result.set_item("remaining_units", budget.left)?;
        if !refusal.invalid.is_empty() {
            result.set_item("invalid_fields", refusal.invalid)?;
        }
        Ok(Some(result))
    }

    #[pyfunction]
    fn child_cost_units<'p>(child: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
        let py = child.py();
        let Some(reported) = total(child.getattr(intern!(py, "metadata"))?.cast()?)? else {
            return Ok(None);
        };
        super::child_cost_units(reported, |key| {
            Ok(child
                .getattr(key)?
                .try_iter()?
                .map(|call| parse_cost_units(&call?.getattr(intern!(py, "cost_units"))?)))
        })
    }

    fn integer<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
        if value.is_exact_instance_of::<PyInt>() {
            Ok(value.clone())
        } else if value.is_truthy()? {
            value.py().get_type::<PyInt>().call1((value,))
        } else {
            Ok(zero(value.py()))
        }
    }

    fn posted<'p>(row: &Row<'p>, name: &str) -> PyResult<Obj<'p>> {
        match row.get_item(name)? {
            Some(v) => integer(&v),
            None => Ok(zero(row.py())),
        }
    }

    mod observations;
    mod tool_usage;
    use observations::*;

    #[pyfunction]
    fn refresh_ai_cost(meta: &Row<'_>) -> PyResult<()> {
        meta.set_item(
            USED,
            posted(meta, "cost_units_total")?.add(posted(meta, "llm_cost_units_total")?)?,
        )
    }

    #[pyfunction]
    fn refresh_llm_totals(run: &Obj<'_>) -> PyResult<()> {
        let py = run.py();
        let meta = run
            .getattr(intern!(py, "metadata"))?
            .cast_into::<PyDict>()?;
        let calls = run.getattr(intern!(py, "llm_calls"))?;
        let fields = [
            (intern!(py, "prompt_tokens"), "llm_prompt_tokens_total"),
            (
                intern!(py, "completion_tokens"),
                "llm_completion_tokens_total",
            ),
            (intern!(py, "total_tokens"), "llm_token_total"),
            (intern!(py, "cost_units"), "llm_cost_units_total"),
        ];
        let mut sums = fields.map(|_| zero(py));
        let mut entries = 0usize;
        let mut charge = zero(py);
        meta.set_item("llm_call_count", calls.len()?)?;
        for call in calls.try_iter()? {
            let call = call?;
            for ((key, _), sum) in fields.iter().zip(&mut sums) {
                *sum = sum.add(integer(&call.getattr(*key)?)?)?;
            }
            if let Some(receipt) = recorded_llm_usage(&call)? {
                entries += 1;
                charge = charge.add(integer(
                    &receipt
                        .get_item("cost_units")?
                        .unwrap_or(call.getattr(intern!(py, "cost_units"))?),
                )?)?;
            }
        }
        for ((_, name), sum) in fields.iter().zip(sums) {
            meta.set_item(name, sum)?;
        }
        refresh_ai_cost(&meta)?;
        if calls.is_truthy()? {
            let last = calls.get_item(-1)?;
            let provider = last.getattr("provider")?;
            meta.set_item(
                "llm_provider",
                if provider.is_truthy()? {
                    provider
                } else {
                    last.getattr("provider_id")?
                },
            )?;
            meta.set_item("llm_model", last.getattr("model")?)?;
        }
        if entries > 0
            || meta.contains("model_usage_entry_count")?
            || meta.contains("model_usage_cost_units_total")?
        {
            meta.set_item("model_usage_entry_count", entries)?;
            meta.set_item("model_usage_cost_units_total", charge)?;
        }
        Ok(())
    }

    /// Charge each original child only for the increase since its previous read.
    /// A final receipt releases the entire reservation even if the charge is zero.
    #[pyfunction]
    fn settle_child_cost<'p>(meta: &Row<'p>, call: &Row<'p>, receipt: &Row<'p>) -> PyResult<bool> {
        let amount = receipt.get_item(USED)?.unwrap_or_else(|| zero(meta.py()));
        if !amount.is_exact_instance_of::<PyInt>() || amount.lt(0)? {
            return Ok(false);
        }
        let accounted = posted(call, "accounted_cost_units")?;
        let delta = remaining(&amount, &accounted)?;
        let reserve = posted(call, "reservation_units")?;
        let state = dict_field!(call, "state");
        let (settled, release) =
            super::release(state.extract().unwrap_or_default(), &reserve, &delta)?;
        if settled {
            call.set_item("reservation_state", "settled")?;
        }
        call.set_item("reservation_units", reserve.sub(release)?)?;
        call.set_item("accounted_cost_units", accounted.add(&delta)?)?;
        meta.set_item(
            "reserved_cost_units",
            remaining(&posted(meta, "reserved_cost_units")?, release)?,
        )?;
        meta.set_item(USED, posted(meta, USED)?.add(delta)?)?;
        commit_budget(meta, None)?;
        Ok(true)
    }

    #[pyfunction]
    fn parent_headroom<'p>(meta: &Row<'p>, key: &str, multiplier: u32) -> PyResult<Obj<'p>> {
        super::parent_headroom(key, multiplier, zero(meta.py()), |section, field| {
            if let Some(row) = child(meta, section)? {
                if let Some(value) = row.get_item(field)? {
                    return parse_cost_units(&value);
                }
            }
            Ok(None)
        })
    }

    #[pyfunction]
    fn review_reserve<'p>(
        meta: &Row<'p>,
        budget: &Row<'p>,
    ) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
        let Some(calls) = parse_cost_units(&dict_field!(budget, "model_calls"))? else {
            return Ok(None);
        };
        let Some(limit) = parse_cost_units(
            &budget
                .get_item("max_model_calls")?
                .unwrap_or_else(|| calls.clone()),
        )?
        else {
            return Ok(None);
        };
        let Some(unit) = parse_cost_units(&dict_field!(budget, "per_call_cost_units"))? else {
            return Ok(None);
        };
        let requests = dict_field!(meta, "model_requests");
        let mut used = 0usize;
        if requests.is_truthy()? {
            for row in requests.call_method0("values")?.try_iter()? {
                let r = row?;
                let purpose = if let Ok(data) = r.cast::<PyDict>() {
                    dict_field!(data, "purpose")
                } else {
                    r.call_method1("get", ("purpose",))?
                };
                used += usize::from(purpose.eq(intern!(meta.py(), "verification"))?);
            }
        }
        super::review_reserve(
            calls,
            &limit,
            &used.into_pyobject(meta.py())?.into_any(),
            &unit,
        )
        .map(Some)
    }

    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        tool_usage::register(m)?;
        m.add("AI_COST_BUDGET_KEYS", PyTuple::new(m.py(), LIMITS)?)?;
        m.add_function(wrap_pyfunction!(parse_cost_units, m)?)?;
        m.add_function(wrap_pyfunction!(extract_ai_cost_budget_units, m)?)?;
        m.add_function(wrap_pyfunction!(assess_budget, m)?)?;
        m.add_function(wrap_pyfunction!(commit_budget, m)?)?;
        m.add_function(wrap_pyfunction!(child_cost_units, m)?)?;
        m.add_function(wrap_pyfunction!(refresh_ai_cost, m)?)?;
        m.add_function(wrap_pyfunction!(refresh_llm_totals, m)?)?;
        m.add_function(wrap_pyfunction!(merge_llm_call, m)?)?;
        m.add_function(wrap_pyfunction!(preserve_llm_receipts, m)?)?;
        m.add_function(wrap_pyfunction!(recorded_llm_usage, m)?)?;
        m.add_function(wrap_pyfunction!(settle_child_cost, m)?)?;
        m.add_function(wrap_pyfunction!(parent_headroom, m)?)?;
        m.add_function(wrap_pyfunction!(review_reserve, m)?)
    }
}
