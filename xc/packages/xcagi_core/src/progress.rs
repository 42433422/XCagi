//! SQL checkpoints own the counters. A repair description never grants a
//! tool permission and a reworded business claim never replaces a receipt.
#[cfg(feature = "python")]
mod host;
#[cfg(feature = "python")]
mod snapshot;
#[cfg(feature = "python")]
pub(crate) use host::register;

pub fn admit(used: usize, allowed: usize, repairing: bool) -> Result<usize, &'static str> {
    if used < allowed {
        Ok(used + 1)
    } else if repairing {
        Err("react_repair_budget_exhausted")
    } else {
        Err("react_execution_budget_exhausted")
    }
}

pub fn stall(
    prior: usize,
    limit: usize,
    switches: usize,
    max_switches: usize,
) -> (usize, &'static str) {
    let next = prior.saturating_add(1);
    (
        next,
        if next >= limit || switches >= max_switches {
            "blocked"
        } else {
            "switch"
        },
    )
}

pub fn repair_task(
    business: bool,
    completed: bool,
    conflict: bool,
    missing: bool,
) -> (&'static str, &'static str) {
    let evidence = if business { "host_receipt" } else { "reply" };
    let failure = match () {
        _ if completed => "none",
        _ if conflict => "source_conflict",
        _ if business && missing => "evidence_missing",
        _ => "business_requirement",
    };
    (evidence, failure)
}

pub fn needs_action(evidence: &str, completed: bool) -> bool {
    evidence == "host_receipt" && !completed
}

pub fn recovery(channel: &str, duplicate: bool, unchanged_business: bool) -> Option<&str> {
    (channel != "reply" || duplicate || unchanged_business).then_some(channel)
}

#[test]
fn repairs_require_new_evidence_and_cannot_refresh_allowances() {
    assert_eq!(admit(0, 1, false), Ok(1));
    assert_eq!(admit(1, 1, true), Err("react_repair_budget_exhausted"));
    assert_eq!(stall(1, 2, 0, 3), (2, "blocked"));
    assert_eq!(stall(0, 4, 2, 2), (1, "blocked"));
    assert_eq!(
        repair_task(true, false, true, true),
        ("host_receipt", "source_conflict")
    );
    assert_eq!(recovery("reply", false, true), Some("reply"));
    assert_eq!(recovery("reply", false, false), None);
}
