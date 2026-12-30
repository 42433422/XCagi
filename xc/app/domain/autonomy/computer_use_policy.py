"""Pure outcome rules for verified and uncertain Computer Use effects."""

from __future__ import annotations

from xcagi_core import desktop_pixel_checks
from xcagi_core import desktop_progress as desktop_progress
from xcagi_core import desktop_readback_failure as desktop_readback_failure
from xcagi_core import normalize_computer_effect as normalize_computer_effect


def navigation_assertion(steps):
    """A root URL permits proof of site navigation, never of a page action."""
    from app.domain.browser_policy import canonical_origin

    if not isinstance(steps, list) or len(steps) not in (3, 4) or not all(isinstance(s, dict) for s in steps):
        return None
    for step in [steps[0], *steps[2:-1]]:
        if step.get("action") != "press" or step.get("keys") not in (["cmd", "l"], ["command", "l"], ["⌘", "l"]):
            return None
    if steps[1].get("action") != "type" or steps[-1].get("action") != "press" or steps[-1].get("keys") not in (["enter"], ["return"]):
        return None
    try:
        origin = canonical_origin(steps[1].get("text"), configured=True)
    except ValueError:
        return None
    return {"kind": "document_origin", "expected": origin}


def visual_pixels_match(expected, observed, acceptance):
    import time

    checks = desktop_pixel_checks(expected.get("pixels"), observed.get("actual_pixels"))
    return bool(
        checks
        and type(observed.get("observed_at")) in {int, float}
        and acceptance["frozen_at"] <= observed["observed_at"] <= time.time() + 5
        and all(checks)
    )
