//! Port of OpenHands SDK 1.64.1 StuckDetector (MIT, see NOTICE).
//! Each ledger row pairs an action and outcome, so the 20-event window is 10 rows.
use std::collections::HashSet;

const WINDOW: usize = 10;
#[cfg(feature = "python")]
pub(crate) mod ledger;

/// Equality keys for action and outcome, response group, invalid action, error.
/// The detector does not need to copy a user's tool arguments or business data.
pub type Observation = (usize, usize, String, bool, bool);

#[cfg_attr(feature = "python", pyo3::pyfunction)]
pub fn detect_tool_loop(history: Vec<Observation>) -> Option<&'static str> {
    let rows = &history[history.len().saturating_sub(WINDOW)..];
    let repeats = |count: usize, period: usize| {
        let Some(start) = rows.len().checked_sub(count) else {
            return false;
        };
        let window = &rows[start..];
        let mut invalid = HashSet::new();
        window
            .iter()
            .all(|(_, _, group, missing, _)| !missing || invalid.insert(group))
            && window
                .iter()
                .zip(&window[period..])
                .all(|(a, b)| (a.0, a.1) == (b.0, b.1))
    };
    if repeats(4, 1) {
        return Some("repeating_action_observation");
    }
    // A batch of parallel failures in one model response counts as one attempt.
    let (latest, ..) = rows.last()?;
    let mut previous = None;
    let mut attempts = 0;
    for (action, _, group, _, failed) in rows.iter().rev() {
        if action != latest || !failed {
            break;
        }
        if previous != Some(group) {
            attempts += 1;
            previous = Some(group);
        }
        if attempts > 3 {
            return Some("repeating_action_error");
        }
    }
    repeats(6, 2).then_some("alternating_action_observation")
}

#[test]
fn parallel_invalid_calls_do_not_exhaust_the_retry_budget() {
    let mut rows = vec![(1, 0, "a".to_owned(), true, true); 6];
    assert_eq!(detect_tool_loop(rows.clone()), None);
    for i in 1..=3 {
        rows.push((1, i, i.to_string(), true, true));
    }
    assert_eq!(detect_tool_loop(rows), Some("repeating_action_error"));
}
