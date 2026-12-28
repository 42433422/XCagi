//! Codex core/src/session/model_catalog_settings.rs takes the first matching
//! entry in the current catalog. XCAGI receives only host-qualified candidates.
use crate::cost::Units;

pub fn fits<U: Units>(budget: &U, quote: &U) -> Result<bool, U::Error> {
    // Preserve exact ledger units and reserve one independent review.
    Ok(!budget.below(&quote.plus(quote)?)?)
}

/// Ordered candidates supply (matches configured name, context tokens, output tokens).
/// Read account outcomes only for an exact capacity tie.
pub fn select<E>(
    tier: &str,
    routes: impl Iterator<Item = Result<(bool, i64, i64), E>>,
    score: impl Fn(usize) -> Result<Option<f64>, E>,
) -> Result<Option<(usize, String)>, E> {
    let mut peers = Vec::new();
    let mut best = None;
    for (index, route) in routes.enumerate() {
        if tier.is_empty() {
            return Ok(Some((0, "explicitly_disabled".into())));
        }
        let (named, context, output) = route?;
        if named {
            return Ok(Some((index, "configured_qualified_model".into())));
        }
        let key = (i128::from(context) - i128::from(output), output);
        if let Some(previous) = best {
            if key != previous {
                if (key > previous) != (tier == "large") {
                    continue;
                }
                peers.clear();
            }
        }
        best = Some(key);
        peers.push(index);
    }
    let Some(&first) = peers.first() else {
        return Ok(None);
    };
    let reason = format!("qualified_{tier}_capacity");
    if peers.len() == 1 {
        return Ok(Some((first, reason)));
    }
    let (mut selected, mut highest) = (first, -1.0);
    for index in peers {
        let Some(value) = score(index)?.filter(|v| (0.0..=1.0).contains(v)) else {
            return Ok(Some((first, reason)));
        };
        if value > highest {
            (selected, highest) = (index, value);
        }
    }
    Ok(Some((selected, format!("{reason}_observed_task_outcomes"))))
}

/// Lazy evidence keeps a forced profile independent of lower-priority checks.
pub fn tier<E>(
    disabled_default: Option<String>,
    profile: Option<&str>,
    assessment: impl FnOnce() -> Result<Option<Option<usize>>, E>,
    keyword: impl FnOnce() -> Result<Option<String>, E>,
    measure: impl Fn(&str, &str) -> Result<Option<String>, E>,
) -> Result<(String, String), E> {
    if let Some(default) = disabled_default {
        return Ok((default, "routing disabled, fallback to default tier".into()));
    }
    match profile {
        Some("reasoning") => return Ok(("large".into(), "profile=reasoning forces large".into())),
        Some("fast") => return Ok(("small".into(), "profile=fast forces small".into())),
        _ => {}
    }
    if let Some(level) = assessment()? {
        return Ok(match level {
            Some(n) => (
                (if n <= 1 { "small" } else { "large" }).into(),
                format!("host task complexity C{n}"),
            ),
            None => ("large".into(), "task complexity unknown".into()),
        });
    }
    if let Some(word) = keyword()? {
        return Ok((
            "large".into(),
            format!("intent/message matches large keyword {word}"),
        ));
    }
    for (label, field, limit) in [
        ("message length", "message", "large_message_length"),
        ("tool_count", "tool_count", "large_tool_count"),
        (
            "history_len",
            "conversation_history_len",
            "large_history_turns",
        ),
    ] {
        if let Some(detail) = measure(field, limit)? {
            return Ok(("large".into(), format!("{label} {detail}")));
        }
    }
    Ok((
        "small".into(),
        "default to small: no large-tier rule matched".into(),
    ))
}

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn router_is_cjk(ch: char) -> bool {
    matches!(ch as u32, 0x4e00..=0x9fff | 0x3400..=0x4dbf | 0xf900..=0xfaff | 0x20000..=0x2a6df)
}

// Historical router units differ from the attention window's word count.
#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn router_tokens(text: &str) -> usize {
    let (mut han, mut other) = (0_u64, 0_u64);
    for ch in text.chars() {
        if router_is_cjk(ch) {
            han += 1;
        } else {
            other += 1;
        }
    }
    (han as f64 / 1.5 + other as f64 / 4.0).round_ties_even() as usize
}

#[cfg(feature = "python")]
pub(super) mod python {
    use super::{router_is_cjk, router_tokens};
    use pyo3::{
        intern,
        prelude::*,
        types::{PyFloat, PyInt},
    };
    type Obj<'py> = Bound<'py, PyAny>;

    #[pyfunction]
    fn model_budget_fits<'py>(budget: &Obj<'py>, quote: &Obj<'py>) -> PyResult<bool> {
        Ok(!budget.is_none() && super::fits(budget, quote)?)
    }

    #[pyfunction]
    fn qualified_model<'py>(
        routes: Vec<Obj<'py>>,
        name: &str,
        tier: &str,
        scores: &Obj<'py>,
    ) -> PyResult<(usize, String)> {
        let py = scores.py();
        let rows = routes.iter().map(|route| -> PyResult<_> {
            let model = route.getattr(intern!(py, "model"))?;
            let named = model.eq(name)?
                || route.getattr(intern!(py, "response_model"))?.eq(name)?
                || model.eq(format!(
                    "{}/{name}",
                    route.getattr(intern!(py, "provider_id"))?
                ))?;
            Ok((
                named,
                route.getattr(intern!(py, "context_window"))?.extract()?,
                route.getattr(intern!(py, "max_output_tokens"))?.extract()?,
            ))
        });
        super::select(tier, rows, |i| {
            if !scores.is_truthy()? {
                return Ok(None);
            }
            let id = routes[i].getattr(intern!(py, "identity"))?;
            let score = scores.call_method1(intern!(py, "get"), (id,))?;
            (score.is_exact_instance_of::<PyInt>() || score.is_exact_instance_of::<PyFloat>())
                .then(|| score.extract())
                .transpose()
        })?
        .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("Empty model catalog"))
    }

    #[pyfunction]
    fn model_tier<'py>(
        request: &Obj<'py>,
        config: &Obj<'py>,
        enabled: bool,
        validate: &Obj<'py>,
        keyword: &Obj<'py>,
    ) -> PyResult<(String, String)> {
        let py = request.py();
        super::tier(
            (!enabled)
                .then(|| config.getattr("default_tier")?.extract())
                .transpose()?,
            request.getattr(intern!(py, "profile"))?.extract()?,
            || {
                let value = request.getattr(intern!(py, "task_complexity"))?;
                (!value.is_none())
                    .then(|| validate.call1((value,))?.extract())
                    .transpose()
            },
            || {
                let word = keyword.call1((
                    request.getattr(intern!(py, "intent"))?,
                    request.getattr(intern!(py, "message"))?,
                ))?;
                (!word.is_none())
                    .then(|| word.repr()?.extract())
                    .transpose()
            },
            |field, key| {
                let mut count = request.getattr(field)?;
                if field == "message" {
                    count = count.len()?.into_pyobject(py)?.into_any();
                }
                let limit = config.getattr(key)?;
                Ok(count.gt(&limit)?.then(|| format!("{count} > {limit}")))
            },
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(router_tokens, m)?)?;
        m.add_function(wrap_pyfunction!(router_is_cjk, m)?)?;
        m.add_function(wrap_pyfunction!(model_budget_fits, m)?)?;
        m.add_function(wrap_pyfunction!(model_tier, m)?)?;
        m.add_function(wrap_pyfunction!(qualified_model, m)?)
    }
}

#[test]
fn input_then_output_with_stable_peers() {
    let rows = [
        (false, 11, 2),
        (false, 12, 3),
        (false, 11, 1),
        (false, 11, 2),
    ];
    let choose = |tier, score| {
        select(tier, rows.into_iter().map(Ok::<_, ()>), |i| {
            Ok(if i == 3 { score } else { Some(0.0) })
        })
        .unwrap()
        .unwrap()
        .0
    };
    assert_eq!(choose("small", None), 0);
    assert_eq!(choose("small", Some(1.0)), 3);
    assert_eq!(choose("large", None), 2);
    assert_eq!(fits(&10_u128, &5), Ok(true));
    assert_eq!(fits(&9_u128, &5), Ok(false));
}
