"""Synthetic offline probes. No live model, tenant, task or socket."""

from types import SimpleNamespace

import pytest

from app.application.agent_runtime import conversation_attachments as history
from app.application.agent_runtime import goal_verifier as gv
from app.domain.task_lifecycle.goal_review_models import GoalAssessment, read_citation_issue
from app.infrastructure.xiaox.binding import XiaoxBinding
from tests.fixtures.xiaox_goal_review import goal, response, review
from tests.fixtures.xiaox_goal_review import verifier as verifier
from tests.test_application.test_xiaox_chat_entry import _public_observation


def observations(monkeypatch, sections):
    sources = [
        {"title": name, "url": f"https://dock.example.invalid/r{index}"}
        for index, (name, _) in enumerate(sections)
    ]
    query = "cargo ceiling"
    text = "\n".join(name + "\n" + body for name, body in sections)
    data = {"query": query, "content": text, "arguments": {"query": query}, "sources": sources}
    call = _public_observation("read", data, params={"query": query})
    task = SimpleNamespace(run_id="dock-a", status="completed", metadata={"xiaox_runtime": {}})
    monkeypatch.setattr(history, "_previous_task", lambda _: (task, [call]))
    [row] = history.previous_task_input({})["previous_task"]["verified_steps"]
    assert row["child_run_id"] == "read" and len(row["content"]) <= 2200
    return row


@pytest.mark.parametrize("date", ["2026-10-02", "2026-04-22", ""])
def test_table_does_not_erase_equal_or_fresher_prose(monkeypatch, date):
    old = "## 2026-04-22\n| cargo ceiling | crates |\n|---|---|\n| east | 87 |\n" + "filler\n" * 340
    new = f"## {date}\nThe east cargo ceiling is now 23 crates."
    row = observations(monkeypatch, [("Matrix", old), ("Dispatch", new)])
    assert "23 crates" in row["content"]
    if date != "2026-10-02":
        assert row["source_ambiguous"] and "87" in row["content"]
    else:
        assert row["sources"][0]["title"] == "Dispatch" and "87" not in row["content"]


def test_noise_and_missing_date(monkeypatch):
    row = observations(
        monkeypatch,
        [("Forecast", "## 2026-11-11\nSky.\n" * 220), ("Berth", "cargo ceiling: 62 crates")],
    )
    assert "62 crates" in row["content"] and row["sources"][0]["title"] == "Berth"


@pytest.mark.parametrize(
    "source,answer",
    [
        ("214 crates", "214 crates。详情"),
        ("214\ncrates", "214 crates。\n\n详情"),
    ],
)
def test_quote_whitespace(source, answer):
    assert not check(source, answer)


def check(source, answer, *, output=None):
    step = {
        "tool_id": "external_mcp",
        "action": "read",
        "child_run_id": "s",
        "observed_at": "2026-10-01T01:21:00Z",
        "content": "Cargo bulletin\nEast warehouse: 214 crates.\nhttps://dock.example.invalid/a1",
        "sources": [{"title": "Cargo bulletin", "url": "https://dock.example.invalid/a1"}],
    }
    item = goal("回顾东库上限", kind="reply", evidence_ids=["response"])
    item["read_citations"] = [
        {"evidence_id": "s", "source_excerpt": source, "response_excerpt": answer}
    ]
    request = {
        "input_data": {"previous_task": {"source_run_id": "dock-a", "verified_steps": [step]}}
    }
    return read_citation_issue(
        GoalAssessment.model_validate(item),
        {"response"},
        {},
        set(),
        output or "东库 214 crates。\n\n详情 https://dock.example.invalid/a1",
        request,
    )


@pytest.mark.parametrize(
    "source,answer",
    [
        ("14 crates", "214 crates"),
        ("214 crates", "14 crates"),
        ("Cargo bulletin", "214 crates"),
        ("214 crates", "详情 https://dock.example.invalid/a"),
        ("214 crates", "214 crates。详情 https://dock.example.invalid/b"),
        ("214 crates", "21 4 crates"),
    ],
)
def test_no_partial_values_or_metadata(source, answer):
    assert check(source, answer)


@pytest.mark.parametrize(
    "delay,remaining,ok", [(123, 310, True), (155, 310, False), (32, 25, False)]
)
def test_settled_review_replay_and_fence(verifier, monkeypatch, delay, remaining, ok):
    clock = SimpleNamespace(t=0.0)
    monkeypatch.setattr(
        gv, "time", SimpleNamespace(time=lambda: 4000 + clock.t, monotonic=lambda: clock.t)
    )
    verifier.config.turn_timeout_seconds = 295
    rt = verifier.run.metadata["xiaox_runtime"]
    rt.update(deadline_at=4000 + remaining)
    verifier.replies = [response(review(goal(), goal("再查询second", goal_id="second")))]
    verifier.observe_request = lambda _: setattr(clock, "t", delay)
    events = []

    def run(output, **kw):
        return gv.verify_runtime_goal(
            XiaoxBinding(verifier.run),
            verifier.config,
            rows=verifier.rows,
            output=output,
            on_progress=events.append,
            **kw,
        )

    report = run(verifier.output)
    assert report["accepted"] is ok
    assert len(verifier.requests) == 1
    if ok:
        return
    assert report["error_code"] == "goal_verification_timeout"
    receipt = next(p for p in events if p["state"] == "response_received")
    replay = run(verifier.output, replay_response=receipt)
    assert replay["accepted"] is (delay < remaining), replay.get("error_code")
    assert not run(verifier.output + "改变", replay_response=receipt)["accepted"]
    assert len(verifier.requests) == 1


@pytest.mark.parametrize(
    "source,shown,accepted",
    [
        ("14 crates", "14 crates", False),
        ("214 crates", "14 crates", False),
        ("214 crates", "214.0 crates", True),
        ("Cargo bulletin", "14 crates", False),
        ("214 crates", "214 crates", True),
    ],
)
def test_verifier_on_previous_response(verifier, source, shown, accepted):
    from tests.test_application.test_xiaox_goal_verifier import _freeze_goals, _verify_goals

    verifier.run.message = "东库上限是多少，复述刚才的结果。"
    verifier.output = f"东库为 {shown}。"
    step = {
        "tool_id": "external_mcp",
        "action": "read",
        "child_run_id": "s",
        "observed_at": "2026-10-01T01:21:00Z",
        "content": "Cargo bulletin\nEast warehouse: 214 crates.",
        "sources": [{"title": "Cargo bulletin", "url": "https://dock.example.invalid/a1"}],
    }
    verifier.run.metadata.update(
        runtime_completion_basis="receipts",
        runtime_completion_mode="auto",
        _xiaox_input_data={"previous_task": {"source_run_id": "dock-a", "verified_steps": [step]}},
    )
    _freeze_goals(verifier, "reply")
    item = goal(verifier.run.message, kind="reply", evidence_ids=["response"])
    item["read_citations"] = [
        {"evidence_id": "s", "source_excerpt": source, "response_excerpt": shown}
    ]
    report = _verify_goals(verifier, item)
    assert report["accepted"] is accepted, report["error_code"]


def test_citation_layout_boundaries():
    def contained(text, quote):
        return not check("214 crates", quote, output=text)

    url = "https://dock.example.invalid/route/7"
    assert contained(f"[{url}]({url})", url)
    assert not contained(f"[{url}]({url})", url[:-1])
    assert not contained("latency: 6.45 ms", "45 ms")
    assert not contained("latency: -45 ms", "45 ms")
    assert contained("latency: 145 ms, second test 45 ms", "45 ms")
    assert not contained("capacity: 23%", "23")


@pytest.mark.parametrize("length", [210, 360])
def test_heading_does_not_displace_the_original_result(monkeypatch, length):
    from app.infrastructure.mcp.public import _trial_evidence

    body = "Notes only.\n" * length + "Cargo ceiling: 214 crates."
    hit = {"url": "https://dock.example.invalid/r0", "title": "Cargo ceiling", "text": body}
    content, _ = _trial_evidence({"structuredContent": {"results": [hit]}}, "", "cargo ceiling")
    row = observations(monkeypatch, [(hit["title"], content.split("\n", 1)[1])])
    assert "214 crates" in row["content"]
