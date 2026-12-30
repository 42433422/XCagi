//! A frozen slot and a fresh admission are separate checks. A receipt for
//! an already admitted slot survives the end of the registration window.
#[cfg(feature = "python")]
use pyo3::{
    prelude::*,
    types::{PyDict, PyInt, PyList, PyString},
};

#[cfg_attr(feature = "python", pyfunction)]
pub fn employee_registration_window(
    start: Option<i64>,
    end: Option<i64>,
    slot: Option<i64>,
    now: Option<i64>,
) -> &'static str {
    if start.zip(end).is_some_and(|(a, b)| a >= b) {
        return "invalid";
    }
    for time in slot.into_iter().chain(now) {
        if start.is_some_and(|lo| time < lo) {
            return "upcoming";
        }
        if end.is_some_and(|hi| time >= hi) {
            return "expired";
        }
    }
    "active"
}

// Codex resume checks the persisted parent and path before restoring a
// worker. Here the complete calendar identifies the original scheduled job.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_calendar_matches(
    record: &Bound<'_, PyDict>,
    calendar: &Bound<'_, PyDict>,
    prefix: &str,
) -> PyResult<bool> {
    let monthly = calendar.contains("monthdays")?;
    for (field, expected) in calendar.iter() {
        let name = field.extract::<&str>()?;
        let value = record.get_item(format!("{prefix}{name}"))?;
        let Some(saved) = value else {
            // Older monthly enrollments have only monthly_rule. Historical
            // daily records can omit weekdays, but never their schedule hash.
            if (monthly && name == "schedule_rule")
                || (name == "weekdays" && expected.eq(vec![1, 2, 3, 4, 5, 6, 7])?)
            {
                continue;
            }
            return Ok(false);
        };
        if expected.is_instance_of::<PyList>() {
            let Ok(days) = saved.cast::<PyList>() else {
                return Ok(false);
            };
            if days.iter().any(|d| !d.is_exact_instance_of::<PyInt>()) {
                return Ok(false);
            }
        }
        if saved.ne(expected)? {
            return Ok(false);
        }
    }
    Ok(monthly
        || !(record.contains(format!("{prefix}monthdays"))?
            || record.contains(format!("{prefix}monthly_rule"))?))
}

// A changed scope, calendar or window starts a new generation. Never carry
// a notice grant across generations, even if its channel was enabled before.
#[cfg(feature = "python")]
#[pyfunction]
fn employee_cron_renewal<'p>(
    old: &Bound<'p, PyDict>,
    calendar: &Bound<'p, PyDict>,
    bounds: &Bound<'p, PyDict>,
    scope: &str,
    enabled: bool,
    notices: (Option<bool>, Option<bool>),
    issue: &Bound<'p, PyAny>,
) -> PyResult<(bool, Bound<'p, PyDict>)> {
    use crate::context::View;
    let renew = enabled
        && dict_field!(old, "enabled").is_true()
        && dict_field!(old, "scope_hash").eq(scope)?
        && dict_field!(old, "effective_start").eq(dict_field!(bounds, "effective_start"))?
        && dict_field!(old, "effective_end").eq(dict_field!(bounds, "effective_end"))?
        && dict_field!(old, "registered_at").is_instance_of::<PyString>()
        && employee_calendar_matches(old, calendar, "")?;
    let grants = PyDict::new(old.py());
    grants.set_item("generation", issue.call1((renew,))?)?;
    for (key, choice) in [
        ("failure_notice_grant", notices.0),
        ("result_notice_grant", notices.1),
    ] {
        if !enabled || choice == Some(false) {
            continue;
        }
        match old.get_item(key)? {
            Some(prior) if renew && prior.is_instance_of::<PyString>() && prior.is_truthy()? => {
                grants.set_item(key, prior)?;
            }
            _ if choice == Some(true) => grants.set_item(key, issue.call1((false,))?)?,
            _ => (),
        }
    }
    Ok((renew, grants))
}

#[cfg(feature = "python")]
native_functions!(pub(super) register; employee_calendar_matches, employee_registration_window, employee_cron_renewal);
#[test]
fn admitted_receipt_survives_expiry_but_new_work_does_not() {
    use employee_registration_window as check;
    let window = |slot, now| check(Some(-1), Some(1), Some(slot), now);
    assert_eq!(window(-2, None), "upcoming");
    assert_eq!(window(-1, None), "active");
    assert_eq!(window(0, Some(1)), "expired");
    assert_eq!(window(1, None), "expired");
    assert_eq!(check(Some(0), Some(0), None, None), "invalid");
}
