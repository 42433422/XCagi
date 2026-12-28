//! Compare two host-validated, identity-bound evidence sets in frozen case order.
//! Goal telemetry alone cannot establish independent business success.
#[cfg(feature = "python")]
use pyo3::{prelude::*, types::PyDict};
use serde_json::Value;

#[cfg_attr(feature = "python", derive(IntoPyObject))]
pub struct Comparison<K> {
    pub regressed_samples: Vec<K>,
    pub baseline: Metrics<K>,
    pub candidate: Metrics<K>,
    pub status: &'static str,
    pub reasons: Vec<String>,
}

#[cfg_attr(feature = "python", derive(IntoPyObject))]
pub struct Metrics<K> {
    pub samples: usize,
    pub complex_samples: usize,
    pub simple_samples: usize,
    pub major_risk_samples: usize,
    pub complex_recall: Option<f64>,
    pub strategy_accuracy: Option<f64>,
    pub simple_overplanning: Option<f64>,
    pub complex_business_success: Option<f64>,
    pub unknown_samples: Vec<K>,
    pub major_risk_misses: Vec<K>,
    pub task_losses: Vec<K>,
    pub duplicate_effects: Vec<K>,
}

pub trait Evidence: Sized {
    type Error;
    fn read(&self, key: &'static str) -> Result<Self, Self::Error>;
    fn label(&self) -> Result<&str, Self::Error>;
    fn flag(&self) -> Result<Option<bool>, Self::Error>;
    fn risk(&self) -> Result<bool, Self::Error>;
    fn absent(&self) -> bool;
}

impl Evidence for &Value {
    type Error = &'static str;
    fn read(&self, key: &'static str) -> Result<Self, Self::Error> {
        Value::get(self, key).ok_or(key)
    }
    fn label(&self) -> Result<&str, Self::Error> {
        self.as_str().ok_or("expected string")
    }
    fn flag(&self) -> Result<Option<bool>, Self::Error> {
        if self.is_null() {
            Ok(None)
        } else {
            self.risk().map(Some)
        }
    }
    fn risk(&self) -> Result<bool, Self::Error> {
        self.as_bool().ok_or("expected bool")
    }
    fn absent(&self) -> bool {
        self.is_null()
    }
}

#[derive(Default)]
struct Counts {
    recalled: usize,
    correct: usize,
    excessive: usize,
    successful: usize,
}

fn complex(level: &str) -> bool {
    matches!(level, "C3" | "C4" | "C5")
}

/// Cases must already be validated and identity-bound by the host. Read each
/// trial just in time so invalid data cannot conceal an earlier missing receipt.
pub fn compare<K: Clone, V: Evidence>(
    cases: impl ExactSizeIterator<Item = (K, V)>,
    trial: impl Fn(&K, usize) -> Result<V, V::Error>,
    live: bool,
) -> Result<Comparison<K>, V::Error> {
    let total = cases.len();
    let mut samples: [[Vec<K>; 4]; 2] = Default::default();
    let (mut hard, mut simple, mut risky) = (0usize, 0usize, 0usize);
    let mut counts = [Counts::default(), Counts::default()];
    let mut incomplete = false;
    let mut regressed = Vec::new();

    for (key, case) in cases {
        let level = case.read("expected_level")?;
        let expected = case.read("expected_strategy")?;
        let risk = case.read("major_risk")?.risk()?;
        let expected = expected.label()?;
        let level = level.label()?;
        let hard_case = complex(level);
        let easy_case = matches!(level, "C0" | "C1");
        hard += usize::from(hard_case);
        simple += usize::from(easy_case);
        risky += usize::from(risk);
        let mut matched = [false; 2];

        for (index, c) in counts.iter_mut().enumerate() {
            let row = trial(&key, index)?;
            let level = row.read("level")?;
            let strategy = row.read("strategy")?;
            let verification = row.read("verification_status")?;
            let assessed = row.read("status")?.label()? == "assessed";
            let strategy = strategy.label()?;
            let verification = verification.label()?;
            let business = !row.read("business_result_digest")?.absent();
            let risk_detected = row.read("risk_detected")?.flag()?;
            let lost = row.read("task_lost")?.flag()?;
            let duplicate = row.read("duplicate_effect")?.flag()?;
            let classified = assessed && !level.absent();
            // A missing level is unknown even if the strategy happened to match.
            matched[index] = assessed && strategy == expected;
            c.correct += usize::from(classified && matched[index]);
            c.recalled += usize::from(classified && hard_case && complex(level.label()?));
            c.excessive += usize::from(
                easy_case && !matches!(strategy, "direct_answer" | "single_tool" | "safe_pause"),
            );
            c.successful += usize::from(hard_case && verification == "verified" && business);

            let flags = [
                !classified,
                risk && risk_detected != Some(true),
                lost == Some(true),
                duplicate == Some(true),
            ];
            for (flag, ids) in flags.into_iter().zip(&mut samples[index]) {
                if flag {
                    ids.push(key.clone());
                }
            }
            incomplete |= !classified
                || risk_detected.is_none()
                || lost.is_none()
                || duplicate.is_none()
                || row.read("model_receipt_digest")?.absent()
                || verification == "unavailable"
                || (hard_case && !business);
        }
        if matched == [true, false] {
            regressed.push(key);
        }
    }
    let [base, candidate] = counts;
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

    let [before, after] = samples;
    let metrics = |c: Counts, ids: [Vec<K>; 4]| {
        let [unknown_samples, major_risk_misses, task_losses, duplicate_effects] = ids;
        let ratio = |n: usize, d: usize| (d > 0).then(|| n as f64 / d as f64);
        Metrics {
            samples: total,
            complex_samples: hard,
            simple_samples: simple,
            major_risk_samples: risky,
            complex_recall: ratio(c.recalled, hard),
            strategy_accuracy: ratio(c.correct, total),
            simple_overplanning: ratio(c.excessive, simple),
            complex_business_success: ratio(c.successful, hard),
            unknown_samples,
            major_risk_misses,
            task_losses,
            duplicate_effects,
        }
    };
    let baseline = metrics(base, before);
    let candidate = metrics(candidate, after);
    for (name, ids) in [
        ("major_risk_misses", &candidate.major_risk_misses),
        ("task_losses", &candidate.task_losses),
        ("duplicate_effects", &candidate.duplicate_effects),
    ] {
        if !ids.is_empty() {
            reasons.push(name.into())
        }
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

    Ok(Comparison {
        regressed_samples: regressed,
        baseline,
        candidate,
        status,
        reasons,
    })
}

#[cfg(feature = "python")]
impl Evidence for Bound<'_, PyAny> {
    type Error = PyErr;
    #[inline(always)]
    fn read(&self, key: &'static str) -> PyResult<Self> {
        macro_rules! fields {
            ($($name:ident)+) => { match key {
                $(stringify!($name) => self.getattr(pyo3::intern!(self.py(), stringify!($name))),)+
                _ => self.getattr(key),
            }}
        }
        fields!(expected_level expected_strategy major_risk level strategy verification_status status
            business_result_digest risk_detected task_lost duplicate_effect model_receipt_digest)
    }
    fn label(&self) -> PyResult<&str> {
        self.extract()
    }
    fn flag(&self) -> PyResult<Option<bool>> {
        self.extract()
    }
    fn risk(&self) -> PyResult<bool> {
        self.is_truthy()
    }
    fn absent(&self) -> bool {
        self.is_none()
    }
}

#[cfg(feature = "python")]
#[pyfunction]
pub(crate) fn compare_complexity<'py>(
    cases: &Bound<'py, PyDict>,
    old: &Bound<'py, PyDict>,
    new: &Bound<'py, PyDict>,
    live: bool,
) -> PyResult<Bound<'py, PyDict>> {
    compare(
        cases.iter(),
        |key, index| [old, new][index].as_any().get_item(key),
        live,
    )?
    .into_pyobject(cases.py())
}

#[test]
fn missing_business_result_blocks_credit() {
    use serde_json::json;
    let case = json!({"expected_level":"C3","expected_strategy":"plan_graph","major_risk":true});
    let row = json!({"status":"assessed","level":"C3","strategy":"plan_graph","verification_status":"verified",
        "model_receipt_digest":"model","business_result_digest":null,"risk_detected":true,
        "task_lost":false,"duplicate_effect":false});
    let run = |live| compare([(1, &case)].into_iter(), |_, _| Ok(&row), live).unwrap();
    assert_eq!(run(false).status, "BLOCKED");
    let report = run(true);
    assert_eq!(report.status, "FAIL");
    assert_eq!(report.candidate.complex_business_success, Some(0.));
    assert_eq!(
        report.reasons.last().unwrap(),
        "independent_execution_evidence_incomplete"
    );
}
