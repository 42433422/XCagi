"""Original multi-deliverable intent stays separate from ordinary file help."""
from types import SimpleNamespace

import pytest

from app.application.agent_runtime import task_complexity as tc
from app.domain.conversation.services import chat_tool_intent as intent

EXAM = (
    "课堂合成复考：两项互不依赖，需要同时开始处理，分别交付两份可打开附件。"
    "北组 A=0、B=7，制作 North_L4_1218.xlsx（原始明细及合计）；"
    "南组 C=11、D=13，制作 South_L4_1218.docx 简洁核对报告（原始明细及合计）。"
    "保留0值，在本轮工作区交回两份可下载的实际文件及各组合计。"
    "不读取其他文件或真实企业数据，不修改任何业务记录，不对外发送。"
)


@pytest.mark.parametrize(("text", "expected"), [
    (EXAM, ("North_L4_1218.xlsx", "South_L4_1218.docx")),
    ("生成结果一.csv；创建说明二.md。不修改数据库。", ("结果一.csv", "说明二.md")),
    ("读取 source.csv，生成 result.csv；制作 notes.md。", ("result.csv", "notes.md")),
    ("读取 source.csv；不要制作 reject.md；制作 result.csv。", ("result.csv",)),
    ("生成 old.csv；不要生成 old.csv；创建 current.md。", ("current.md",)),
    ("例如制作 sample.csv；比如生成 example.md。", ()),
    ("怎么制作 sample.csv？如何生成 example.md？", ()),
    ("生成 ./input.csv；创建 /tmp/output.md。", ()),
    ("生成 source.csv 的摘要；读取 notes.md。", ()),
    ("创建 a.md；创建 a.md。", ("a.md",)),
    ("生成 Excel 和 Word，分别交付两份。", ()),
])
def test_explicit_creation_file_names_not_inputs_or_negative(text, expected):
    assert intent.explicit_named_deliverables(text) == expected


def test_actual_exam_uses_existing_planning_path_not_single_file_shortcut(monkeypatch):
    monkeypatch.setattr(tc, "recognition_active", lambda run: True)
    monkeypatch.setattr(tc, "complexity_view", lambda run: {"status": "unknown"})
    run = SimpleNamespace(
        run_id="synthetic-parent", message=EXAM,
        metadata={"task_complexity": {"status": "unknown", "strategy": "plan_graph"},
                  "runtime_goal_contract": {"request": {"text": EXAM}}},
    )
    binding = SimpleNamespace(run=run, context={}, metadata={})
    spec = SimpleNamespace(
        tool_id="generate_office_document", action="execute",
        is_read_only_call=lambda params: False,
    )
    advice = tc.execution_advice(binding, spec, {"output_name": "North_L4_1218.xlsx"})
    assert advice is None
    assert tc._requires_explicit_named_plan(binding)
    assert run.metadata["runtime_goal_contract"]["request"]["text"] == EXAM
    run.message = "制作 only.xlsx"
    run.metadata["runtime_goal_contract"]["request"]["text"] = run.message
    assert tc.execution_advice(binding, spec, {"output_name": "only.xlsx"}) is None


def test_assessment_advertises_same_single_goal_fast_path_as_execution():
    from app.domain.task_lifecycle.execution_mode import CONTEXT_KEY, METADATA_KEY

    run = SimpleNamespace(message=EXAM, metadata={
        METADATA_KEY: "execute",
        "runtime_goal_contract": {"request": {"text": EXAM}},
    })
    binding = SimpleNamespace(run=run, context={CONTEXT_KEY: "execute"})
    facts = {
        "can_delegate": True, "available_tools": ["employee.execute"],
        "tool_risks": {"employee.execute": "low"},
        "remaining_active_seconds": 10, "remaining_cost_units": 1,
    }
    assert tc._available_direct_actions(binding, facts) == []
    run.metadata["runtime_goal_contract"]["request"]["text"] = "制作 only.xlsx"
    assert tc._available_direct_actions(binding, facts) == [{
        "tool_id": "employee", "action": "execute",
        "requires_published_contract": True, "authorization_unchanged": True,
    }]
    facts["can_delegate"] = False
    assert tc._available_direct_actions(binding, facts) == []
