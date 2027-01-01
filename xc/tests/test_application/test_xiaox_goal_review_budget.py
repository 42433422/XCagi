from types import SimpleNamespace

import pytest

from app.application.agent_runtime import goal_verifier
from tests.test_application.test_xiaox_goal_verifier import goal, response, review
from tests.test_application.test_xiaox_goal_verifier import verifier as verifier


@pytest.mark.parametrize(
    "remaining,turn_limit,elapsed,expected,accepted",
    [
        (320, 540, 99, 150, True),  # A complete streamed review can outlast the old 90s limit.
        (320, 540, 151, 150, False),
        (75, 180, 74, 75, True),
        (75, 180, 76, 75, False),
        (180, 45, 46, 45, False),
    ],
)
def test_mimo_review_wait_uses_only_the_remaining_task_and_review_budget(
    verifier, monkeypatch, remaining, turn_limit, elapsed, expected, accepted
):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(
        goal_verifier, "time", SimpleNamespace(time=lambda: 1000 + clock.now, monotonic=lambda: clock.now)
    )
    verifier.config.model = "mimo-v2.6-pro"
    verifier.config.timeout_seconds = 60
    verifier.config.turn_timeout_seconds = turn_limit
    runtime = verifier.run.metadata["xiaox_runtime"]
    runtime.update(runtime_config={"upstream_vendor": "xiaomi"}, deadline_at=1000 + remaining)
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    verifier.observe_request = lambda _: setattr(clock, "now", elapsed)

    report = verifier.verify()
    assert len(verifier.requests) == 1
    assert verifier.requests[0].extensions["timeout"]["read"] == expected
    assert report["accepted"] is accepted
    if not accepted:
        assert report["error_code"] == "goal_verification_timeout"
        assert report["attempts"][0]["state"] == "expired"
