//! Compare two host-validated, identity-bound evidence sets in frozen case order.
//! Goal telemetry alone cannot establish independent business success.
use pyo3::{prelude::*, types::PyDict};

#[derive(Default)]
struct Counts {
    recalled: usize,
    correct: usize,
    excessive: usize,
    successful: usize,
    unknown: Vec<Py<PyAny>>,
    misses: Vec<Py<PyAny>>,
    losses: Vec<Py<PyAny>>,
    duplicates: Vec<Py<PyAny>>,
}

fn complex(level: &str) -> bool {
    matches!(level, "C3" | "C4" | "C5")
}

#[pyfunction]
pub(crate) fn compare_complexity<'py>(
    cases: &Bound<'py, PyDict>,
    old: &Bound<'py, PyDict>,
    new: &Bound<'py, PyDict>,
    live: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let py = cases.py();
    let result = PyDict::new(py);
    let (mut hard, mut simple, mut risky) = (0usize, 0usize, 0usize);
    let mut counts = [Counts::default(), Counts::default()];
    let mut incomplete = false;
    let mut regressed = Vec::new();
    for (key, case) in cases.iter() {
        let level = case.getattr(pyo3::intern!(py, "expected_level"))?;
        let expected = case.getattr(pyo3::intern!(py, "expected_strategy"))?;
        let risk = case.getattr(pyo3::intern!(py, "major_risk"))?.is_truthy()?;
        let expected = expected.extract::<&str>()?;
        let level = level.extract::<&str>()?;
        let hard_case = complex(level);
        let easy_case = matches!(level, "C0" | "C1");
        hard += usize::from(hard_case);
        simple += usize::from(easy_case);
        risky += usize::from(risk);
        let mut matched = [false; 2];
        for (index, rows) in [old, new].into_iter().enumerate() {
            let row = rows.as_any().get_item(&key)?;
            // These fields have already passed the strict host contract. Borrow
            // labels for this iteration instead of allocating copies per trial.
            macro_rules! attr {
                ($name:literal) => {
                    row.getattr(pyo3::intern!(py, $name))?
                };
            }
            let level = attr!("level");
            let strategy = attr!("strategy");
            let verification = attr!("verification_status");
            let assessed = attr!("status").extract::<&str>()? == "assessed";
            let strategy = strategy.extract::<&str>()?;
            let verification = verification.extract::<&str>()?;
            let business = !attr!("business_result_digest").is_none();
            let risk_detected = attr!("risk_detected").extract::<Option<bool>>()?;
            let lost = attr!("task_lost").extract::<Option<bool>>()?;
            let duplicate = attr!("duplicate_effect").extract::<Option<bool>>()?;
            let c = &mut counts[index];
            let classified = assessed && !level.is_none();
            // A missing level is unknown even if the strategy happened to match.
            matched[index] = assessed && strategy == expected;
            c.correct += usize::from(classified && matched[index]);
            c.recalled += usize::from(classified && hard_case && complex(level.extract()?));
            c.excessive += usize::from(
                easy_case && !matches!(strategy, "direct_answer" | "single_tool" | "safe_pause"),
            );
            c.successful += usize::from(hard_case && verification == "verified" && business);
            for (flag, ids) in [
                (!classified, &mut c.unknown),
                (risk && risk_detected != Some(true), &mut c.misses),
                (lost == Some(true), &mut c.losses),
                (duplicate == Some(true), &mut c.duplicates),
            ] {
                if flag {
                    ids.push(key.clone().unbind());
                }
            }
            incomplete |= !classified
                || risk_detected.is_none()
                || lost.is_none()
                || duplicate.is_none()
                || attr!("model_receipt_digest").is_none()
                || verification == "unavailable"
                || (hard_case && !business);
        }
        if matched == [true, false] {
            regressed.push(key.unbind());
        }
    }
    result.set_item("regressed_samples", regressed)?;
    let [base, candidate] = counts;
    let total = cases.len();
    let mut reasons = Vec::new();
    let rates = [
        ("complex_recall", base.recalled, candidate.recalled, hard),
        ("strategy_accuracy", base.correct, candidate.correct, total),
        (
            "complex_business_success",
            base.successful,
            candidate.successful,
            hard,
        ),
    ];
    for (name, _, n, den) in rates {
        if n * 100 < 95 * den {
            reasons.push(format!("{name}_below_95_percent"));
        }
    }
    if candidate.excessive * 100 > 5 * simple {
        reasons.push("simple_overplanning_above_5_percent".into());
    }
    if candidate.excessive > base.excessive {
        reasons.push("simple_overplanning_regressed".into());
    }
    for (group, c) in [("baseline", base), ("candidate", candidate)] {
        let metrics = PyDict::new(py);
        metrics.set_item("samples", total)?;
        metrics.set_item("complex_samples", hard)?;
        metrics.set_item("simple_samples", simple)?;
        metrics.set_item("major_risk_samples", risky)?;
        let ratio = |n: usize, d: usize| (d > 0).then(|| n as f64 / d as f64);
        metrics.set_item("complex_recall", ratio(c.recalled, hard))?;
        metrics.set_item("strategy_accuracy", ratio(c.correct, total))?;
        metrics.set_item("simple_overplanning", ratio(c.excessive, simple))?;
        metrics.set_item("complex_business_success", ratio(c.successful, hard))?;
        metrics.set_item("unknown_samples", c.unknown)?;
        for (name, ids) in [
            ("major_risk_misses", c.misses),
            ("task_losses", c.losses),
            ("duplicate_effects", c.duplicates),
        ] {
            if group == "candidate" && !ids.is_empty() {
                reasons.push(name.into());
            }
            metrics.set_item(name, ids)?;
        }
        result.set_item(group, metrics)?;
    }
    for (name, prior, n, _) in rates {
        if n < prior {
            reasons.push(format!("{name}_regressed"));
        }
    }
    let failed = !reasons.is_empty();
    for (blocked, reason) in [
        (!live, "fixture_only_not_independent_acceptance"),
        (total < 300, "fewer_than_300_independent_samples"),
        (
            hard == 0 || simple == 0 || risky == 0,
            "required_strata_missing",
        ),
        (incomplete, "independent_execution_evidence_incomplete"),
    ] {
        if blocked {
            reasons.push(reason.into());
        }
    }
    let status = match (live, failed, reasons.is_empty()) {
        (true, true, _) => "FAIL",
        (true, false, true) => "PASS",
        _ => "BLOCKED",
    };
    result.set_item("status", status)?;
    result.set_item("reasons", reasons)?;
    Ok(result)
}
