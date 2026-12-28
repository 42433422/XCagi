//! A Codex MCP structuredContent block may carry the entire result. Compare
//! the complete registered envelope with an independent host observation.
//! Preserve the host clock, canonical digest and ordered short-circuiting.
use crate::{outcomes::Receipt, plan::Record};
use serde_json::Value;
use std::convert::Infallible;

/// Keep Python's exact numbers, exceptions, string subclasses and hash objects.
/// Native callers can borrow JSON without crossing the interpreter boundary.
pub trait Source: Record + Receipt {
    type Time;
    type Digest;
    type Copy;
    fn required(&self, key: &'static str) -> Result<Option<Self>, Self::Error>;
    fn size(&self) -> Result<usize, Self::Error>;
    fn observed_size(&self) -> Result<usize, Self::Error> {
        self.size()
    }
    fn zero(&self) -> Result<Option<Self>, Self::Error>;
    fn index(&self, i: usize) -> Result<bool, Self::Error>;
    fn after(&self, start: &Self::Time) -> Result<bool, Self::Error>;
    fn before(&self, now: Self::Time, grace: u8) -> Result<bool, Self::Error>;
    fn matches(&self, digest: Self::Digest) -> Result<bool, Self::Error>;
    fn equal(a: &Self::Digest, b: Self::Digest) -> Result<bool, Self::Error>;
    fn untimed(&self) -> Result<Self::Copy, Self::Error>;
    fn pairs(
        &self,
        actual: &Self,
        visit: impl FnMut(usize, Self, Self) -> Result<bool, Self::Error>,
    ) -> Result<bool, Self::Error>;
}

// JSON integer timestamps must not round across either edge of the window.
fn integral(value: &Value) -> Option<i128> {
    value
        .as_i64()
        .map(i128::from)
        .or_else(|| value.as_u64().map(i128::from))
}

impl Source for &Value {
    type Time = f64;
    type Digest = String;
    type Copy = Value;
    fn required(&self, key: &'static str) -> Result<Option<Self>, Infallible> {
        Ok(Value::get(self, key))
    }
    fn size(&self) -> Result<usize, Infallible> {
        Ok(match self {
            Value::Object(o) => o.len(),
            Value::Array(a) => a.len(),
            _ => usize::MAX,
        })
    }
    fn zero(&self) -> Result<Option<Self>, Infallible> {
        Ok(Value::get(self, 0))
    }
    fn index(&self, i: usize) -> Result<bool, Infallible> {
        Ok(self.as_u64() == Some(i as u64))
    }
    fn after(&self, start: &f64) -> Result<bool, Infallible> {
        Ok(match integral(self) {
            Some(v) => !start.is_nan() && (start.ceil() as i128) <= v,
            None => self.as_f64().is_some_and(|v| *start <= v),
        })
    }
    fn before(&self, now: f64, grace: u8) -> Result<bool, Infallible> {
        Ok(match integral(self) {
            Some(v) => {
                !now.is_nan() && v <= (now.floor() as i128).saturating_add(i128::from(grace))
            }
            None => self.as_f64().is_some_and(|v| v <= now + f64::from(grace)),
        })
    }
    fn matches(&self, digest: String) -> Result<bool, Infallible> {
        Ok(self.as_str() == Some(&digest))
    }
    fn equal(a: &String, b: String) -> Result<bool, Infallible> {
        Ok(*a == b)
    }
    fn untimed(&self) -> Result<Value, Infallible> {
        let mut row = (*self).clone();
        if let Some(obj) = row.as_object_mut() {
            obj.shift_remove("observed_at");
        }
        Ok(row)
    }
    fn pairs(
        &self,
        actual: &Self,
        mut visit: impl FnMut(usize, Self, Self) -> Result<bool, Infallible>,
    ) -> Result<bool, Infallible> {
        let (Some(lhs), Some(rhs)) = (self.as_array(), actual.as_array()) else {
            return Ok(false);
        };
        for (i, (plan, record)) in lhs.iter().zip(rhs).enumerate() {
            if !visit(i, plan, record)? {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

macro_rules! required {
    ($v:expr,$k:literal) => {
        match $v.required($k)? {
            Some(v) => v,
            None => return Ok(false),
        }
    };
}

pub fn fresh<V: Source>(
    record: &V,
    frozen: &V::Time,
    clock: &impl Fn() -> Result<V::Time, V::Error>,
) -> Result<bool, V::Error> {
    let at = record.field("observed_at")?;
    Ok(at.after(frozen)? && at.before(clock()?, 5)?)
}

/// With a kind, hash the normalized expectation. Otherwise hash the assertion.
pub fn assertion<V: Source>(
    expected: &V,
    actual: &V,
    frozen: &V::Time,
    hash: &impl Fn(V, Option<V>) -> Result<V::Digest, V::Error>,
    clock: &impl Fn() -> Result<V::Time, V::Error>,
) -> Result<bool, V::Error> {
    if !actual.is_object() {
        return Ok(false);
    }
    let kind = required!(expected, "kind");
    let digest = actual.field("expected_sha256")?;
    Ok(actual.field("status")?.string() == Some("passed")
        && actual.field("kind")?.same(&kind)?
        && actual
            .field("assertion_sha256")?
            .matches(hash(expected.clone(), None)?)?
        && actual.field("observed_sha256")?.same(&digest)?
        && digest.matches(hash(expected.field("expected")?, Some(kind))?)?
        && fresh(actual, frozen, clock)?)
}

pub fn steps<V: Source>(
    contract: &V,
    receipt: &V,
    frozen: &V::Time,
    hash: &impl Fn(V, Option<V>) -> Result<V::Digest, V::Error>,
    clock: &impl Fn() -> Result<V::Time, V::Error>,
) -> Result<bool, V::Error> {
    let matches = |plan: &V, record: &V, required: bool| {
        let checks = required!(plan, "assertions");
        let results = record.field("verification")?;
        if !results.is_list()
            || (required && results.observed_size()? == 0)
            || checks.size()? != results.observed_size()?
        {
            return Ok(false);
        }
        checks.pairs(&results, |_, check, result| {
            Ok(check.dictionary()? && assertion(&check, &result, frozen, hash, clock)?)
        })
    };
    let steps = required!(contract, "steps");
    let results = receipt.field("steps")?;
    if !results.is_list()
        || !matches(contract, receipt, true)?
        || steps.size()? != results.observed_size()?
    {
        return Ok(false);
    }
    steps.pairs(&results, |i, expected, actual| {
        Ok(expected.dictionary()?
            && actual.dictionary()?
            && actual.field("index")?.index(i)?
            && actual
                .field("action")?
                .same(&required!(expected, "action"))?
            && actual.field("status")?.string() == Some("completed")
            && matches(&expected, &actual, false)?)
    })
}

pub fn attachment<V: Source>(contract: &V, receipt: &V) -> Result<bool, V::Error> {
    let downloads = receipt.field("downloads")?;
    if !downloads.is_list() {
        return Ok(false);
    }
    let files = required!(receipt, "artifacts");
    if downloads.observed_size()? != 1 || files.size()? != 1 {
        return Ok(false);
    }
    let Some(item) = downloads.first()?.filter(|i| i.is_object()) else {
        return Ok(false);
    };
    let Some(saved) = files.zero()? else {
        return Ok(false);
    };
    let metadata = required!(saved, "metadata");
    Ok(receipt
        .field("url")?
        .same(&required!(contract, "source_url"))?
        && item.field("source")?.string() == Some("direct_attachment")
        && item
            .field("artifact_id")?
            .same(&required!(saved, "artifact_id"))?
        && item.field("sha256")?.same(&required!(metadata, "sha256"))?
        && item
            .field("size_bytes")?
            .same(&required!(metadata, "size_bytes"))?)
}

pub fn screen<V: Source>(observed: &V, assertion: &V, passed: bool) -> Result<bool, V::Error> {
    let checks = observed.field("checks")?;
    if !checks.is_list()
        || checks.observed_size()? == 0
        || !(if passed {
            observed.yes("success")?
        } else {
            observed.no("success")?
        })
        || !observed
            .field("session_id")?
            .same(&required!(assertion, "session_id"))?
        || !observed.marked("request_id")?
    {
        return Ok(false);
    }
    let mut labels = [
        (
            assertion.marked("ref")? || assertion.marked("selector")?,
            "元素存在",
        ),
        (assertion.get("value")?.is_some(), "控件值"),
        (assertion.marked("text")?, "页面文本"),
        (assertion.marked("url_contains")?, "URL"),
    ]
    .into_iter()
    .filter_map(|(needed, label)| needed.then_some(label));
    let mut all = true;
    let invalid = checks.any(|check| {
        let Some(label) = labels.next() else {
            return Ok(true);
        };
        if !check.is_object() {
            return Ok(true);
        }
        let ok = check.field("ok")?;
        if !(ok.is_true() || ok.is_false()) || check.field("check")?.string() != Some(label) {
            return Ok(true);
        }
        all &= ok.is_true();
        Ok(false)
    })?;
    Ok(!invalid && labels.next().is_none() && all == passed)
}

pub type Snapshot<T> = Option<(T, Vec<&'static str>)>;

pub fn snapshot<V: Source>(
    output: &V,
    observed: &V,
    server: &str,
    frozen: &V::Time,
    clock: &impl Fn() -> Result<V::Time, V::Error>,
    hash: impl Fn(V::Copy) -> Result<V::Digest, V::Error>,
) -> Result<Snapshot<V::Digest>, V::Error> {
    for (key, value) in [
        ("tool", "browser_snapshot"),
        ("result_type", "complete"),
        ("resultType", "complete"),
    ] {
        if output.get(key)?.is_some_and(|x| x.string() != Some(value)) {
            return Ok(None);
        }
    }
    if output.field("server")?.string() != Some(server)
        || (output.get("observed_at")?.is_some() && !fresh(output, frozen, clock)?)
    {
        return Ok(None);
    }
    let mut keys = Vec::new();
    for key in [
        "content",
        "content_blocks",
        "message",
        "resultType",
        "result_type",
        "server",
        "session_id",
        "structuredContent",
        "structured_content",
        "success",
        "tool",
    ] {
        if output.get(key)?.is_some() && observed.get(key)?.is_some() {
            keys.push(key);
        }
    }
    for row in [output, observed] {
        if keys.len() + usize::from(row.get("observed_at")?.is_some()) != row.observed_size()? {
            return Ok(None);
        }
    }
    // Freeze both inputs before invoking a potentially stateful host encoder.
    let (claimed, actual) = (output.untimed()?, observed.untimed()?);
    let digest = hash(claimed)?;
    Ok(V::equal(&digest, hash(actual)?)?.then_some((digest, keys)))
}

#[cfg(feature = "python")]
pub(crate) use python::register;
#[cfg(feature = "python")]
mod python {
    use super::Source;
    use crate::verification::Row;
    use pyo3::{
        prelude::*,
        types::{PyDict, PyFloat, PyInt, PyList},
    };

    type Value<'py> = Bound<'py, PyAny>;
    impl<'py> Source for Value<'py> {
        type Time = Self;
        type Digest = Self;
        type Copy = Row<'py>;
        fn required(&self, key: &'static str) -> PyResult<Option<Self>> {
            self.get_item(key).map(Some)
        }
        fn size(&self) -> PyResult<usize> {
            self.len()
        }
        fn observed_size(&self) -> PyResult<usize> {
            if let Ok(items) = self.cast::<PyList>() {
                return Ok(items.len());
            }
            Ok(self.cast::<PyDict>()?.len())
        }
        fn zero(&self) -> PyResult<Option<Self>> {
            self.get_item(0).map(Some)
        }
        fn index(&self, i: usize) -> PyResult<bool> {
            self.eq(i)
        }
        fn after(&self, frozen: &Self) -> PyResult<bool> {
            Ok(
                (self.is_exact_instance_of::<PyInt>() || self.is_exact_instance_of::<PyFloat>())
                    && frozen.le(self)?,
            )
        }
        fn before(&self, now: Self, grace: u8) -> PyResult<bool> {
            self.le(now.add(grace)?)
        }
        fn matches(&self, digest: Self) -> PyResult<bool> {
            self.eq(digest)
        }
        fn equal(a: &Self, b: Self) -> PyResult<bool> {
            a.eq(b)
        }
        fn untimed(&self) -> PyResult<Row<'py>> {
            let row = self.cast::<PyDict>()?.copy()?;
            if row.contains("observed_at")? {
                row.del_item("observed_at")?;
            }
            Ok(row)
        }
        fn pairs(
            &self,
            actual: &Self,
            mut visit: impl FnMut(usize, Self, Self) -> PyResult<bool>,
        ) -> PyResult<bool> {
            for (i, (expected, result)) in self
                .try_iter()?
                .zip(actual.cast::<PyList>()?.iter())
                .enumerate()
            {
                if !visit(i, expected?, result)? {
                    return Ok(false);
                }
            }
            Ok(true)
        }
    }

    fn encoder<'a, 'py>(
        hash: &'a Value<'py>,
        normalize: &'a Value<'py>,
    ) -> impl Fn(Value<'py>, Option<Value<'py>>) -> PyResult<Value<'py>> + 'a {
        move |value, kind| {
            let checked = match kind {
                Some(kind) => normalize.call1((kind, value))?,
                None => value,
            };
            hash.call1((checked,))
        }
    }

    #[pyfunction]
    fn surface_fresh<'py>(
        record: &Row<'py>,
        frozen: &Value<'py>,
        clock: &Value<'py>,
    ) -> PyResult<bool> {
        super::fresh(record.as_any(), frozen, &|| clock.call0())
    }
    #[pyfunction]
    fn surface_assertion<'py>(
        expected: &Row<'py>,
        actual: &Value<'py>,
        frozen: &Value<'py>,
        hash: &Value<'py>,
        normalize: &Value<'py>,
        clock: &Value<'py>,
    ) -> PyResult<bool> {
        super::assertion(
            expected.as_any(),
            actual,
            frozen,
            &encoder(hash, normalize),
            &|| clock.call0(),
        )
    }
    #[pyfunction]
    fn surface_steps<'py>(
        contract: &Row<'py>,
        receipt: &Row<'py>,
        frozen: &Value<'py>,
        hash: &Value<'py>,
        normalize: &Value<'py>,
        clock: &Value<'py>,
    ) -> PyResult<bool> {
        super::steps(
            contract.as_any(),
            receipt.as_any(),
            frozen,
            &encoder(hash, normalize),
            &|| clock.call0(),
        )
    }
    #[pyfunction]
    fn surface_attachment<'py>(contract: &Row<'py>, receipt: &Row<'py>) -> PyResult<bool> {
        super::attachment(contract.as_any(), receipt.as_any())
    }
    #[pyfunction]
    fn screen_checks_match<'py>(
        observed: &Row<'py>,
        assertion: &Row<'py>,
        passed: bool,
    ) -> PyResult<bool> {
        super::screen(observed.as_any(), assertion.as_any(), passed)
    }
    #[pyfunction]
    fn surface_snapshot<'py>(
        output: &Row<'py>,
        observed: &Row<'py>,
        server: &str,
        frozen: &Value<'py>,
        clock: &Value<'py>,
        hash: &Value<'py>,
    ) -> PyResult<super::Snapshot<Value<'py>>> {
        super::snapshot(
            output.as_any(),
            observed.as_any(),
            server,
            frozen,
            &|| clock.call0(),
            |row| hash.call1((row,)),
        )
    }
    pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(surface_fresh, m)?)?;
        m.add_function(wrap_pyfunction!(surface_assertion, m)?)?;
        m.add_function(wrap_pyfunction!(surface_steps, m)?)?;
        m.add_function(wrap_pyfunction!(surface_attachment, m)?)?;
        m.add_function(wrap_pyfunction!(screen_checks_match, m)?)?;
        m.add_function(wrap_pyfunction!(surface_snapshot, m)?)
    }
}

#[test]
fn stale_clock_foreign_session_and_unregistered_fields_fail_closed() {
    use serde_json::json;
    assert!(!fresh(&&json!({"observed_at":9}), &10., &|| panic!()).unwrap());
    assert!(!fresh(&&json!({"observed_at":16}), &10., &|| Ok(10.)).unwrap());
    let beyond = json!({"observed_at":9_007_199_254_740_993u64});
    assert!(!fresh(&&beyond, &0., &|| Ok(9_007_199_254_740_987.)).unwrap());
    let check = json!({"checks":[{"check":"控件值","ok":true}],"request_id":"r","session_id":"s","success":true});
    assert!(screen(&&check, &&json!({"session_id":"s","value":null}), true).unwrap());
    assert!(!screen(&&check, &&json!({"session_id":"foreign","value":"x"}), true).unwrap());
    let row = json!({"server":"browser","content":"page","extra":1});
    assert!(
        snapshot(&&row, &&row, "browser", &10., &|| panic!(), |_| panic!())
            .unwrap()
            .is_none()
    );
}
