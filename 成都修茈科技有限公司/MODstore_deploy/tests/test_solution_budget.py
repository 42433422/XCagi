"""Exercise the public solution handler with synthetic turns and a signed fixture catalog."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modstore_server import agent_butler_api as facade
from modstore_server.models import AiModelPrice
from modstore_server.solution_advisor_catalog import build_solution_manifest
from modstore_server.solution_manifest import parse_semantic_plan
from tests.fixtures.solution_catalog import _semantic_fixture
from tests.fixtures.solution_catalog import catalogue as catalogue


@pytest.fixture
def rate(catalogue):
    row = AiModelPrice(
        provider="demo",
        model="test",
        enabled=True,
        official_input_price_per_1k=0.01,
        official_output_price_per_1k=0.02,
    )
    catalogue.add(row)
    catalogue.flush()
    return row


@pytest.fixture
def advisor(catalogue, monkeypatch, rate):
    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(facade, "_resolve_corp_credentials", lambda *_: ("demo", "test", "", None))

    async def ask(history):
        request = facade.CorpChatDTO(page_id="solutions", messages=history)
        return await facade.butler_corp_chat(
            SimpleNamespace(), request, db=catalogue, authorization=None
        )

    def script(responses):
        dispatch = AsyncMock(
            side_effect=[
                {"ok": True, "finish_reason": "stop", "content": json.dumps(data)}
                for data in responses
            ]
        )
        monkeypatch.setattr(facade, "chat_dispatch", dispatch)
        return ask, dispatch

    return script


@pytest.mark.asyncio
async def test_wholesale_advisor_estimates_without_budget_and_keeps_costs_private(
    advisor, catalogue
):
    question = (
        "我是饮料批发商，门店用微信改数量，仓库还按旧单发货。保留Excel，帮我设计一套企业解决方案。"
    )
    plan = _semantic_fixture([question])
    plan["steps"] = [
        dict(
            plan["steps"][0],
            action="跟单员核对门店改单并更新出库清单",
            search_terms=["对账专员"],
        )
    ]
    plan["delivery"] = dict(scope="light", days=[3, 7], input_k=[1000, 2000], output_k=[500, 1000])
    missing = {key: value for key, value in plan.items() if key != "delivery"}
    ask, dispatch = advisor([missing, plan])
    result = await ask([dict(role="user", content=question)])
    assert dispatch.await_count == 2
    assert "软件与交付预估小计（新购）约 7,530 元–13,560 元" in result["content"]
    assert "项目预估总价" not in result["content"]
    assert "扣除软件费后约 4,530 元–10,560 元" in result["content"]
    assert "input_k" not in str(result) and "output_k" not in str(result)
    assert (
        build_solution_manifest(catalogue, result["manifest_requirements"])
        == result["manifest_draft"]
    )


def test_delivery_cost_bounds_and_markup(catalogue, rate):
    from decimal import Decimal

    from modstore_server.solution_budget import delivery_estimate

    def estimate(**updates):
        effort = dict(scope="complex", days=[7, 30], input_k=[100, 200], output_k=[50, 100])
        return delivery_estimate(catalogue, "demo", "test", effort | updates)

    assert estimate() == (Decimal("10503.00"), Decimal("45006.00"))
    assert estimate(scope="standard", days=[0, 0], input_k=[0, 0], output_k=[0, 0]) == (
        0,
        0,
    )
    for invalid in [
        dict(scope="light"),
        dict(days=[30, 7]),
        dict(days=[7, 7]),
        dict(days=[7, 31]),
        dict(input_k=[True, 2]),
        dict(output_k=[-1, 2]),
        dict(price=99),
        dict(scope=[]),
    ]:
        assert estimate(**invalid) is None


@pytest.mark.asyncio
async def test_only_missing_facts_then_price_from_current_sources(advisor, rate):
    history = []
    questions = [
        "虚构甲厂要核对出库单，请给项目初步报价。预算8000元。",
        "纸笔。",
        "每天二十张。预算改为5000元。",
    ]
    prompts = ["您目前用什么系统管理出库单？", "每天要核对多少张？"]
    plan = _semantic_fixture(questions)
    plan["steps"] = [
        dict(plan["steps"][0], action="将纸质出库单录入仓库台账并核对", sources=[1, 3, 4])
    ]
    plan["delivery"] = dict(scope="light", days=[3, 7], input_k=[1000, 2000], output_k=[500, 1000])
    rate.enabled = False
    responses = [{"clarifying_question": q} for q in (prompts[0], *prompts)]
    ask, dispatch = advisor([*responses, plan, plan])
    for answer, prompt in zip(questions, prompts):
        history.append(dict(role="user", content=answer))
        result = await ask(history)
        assert result["content"] == prompt and "manifest_draft" not in result
        history.append(dict(role="assistant", content=result["content"]))
    history.append(dict(role="user", content=questions[-1]))
    pending = await ask(history)
    assert "暂不估算项目总价" in pending["content"] and "定制交付预估" not in pending["content"]
    assert not any(q in pending["manifest_requirements"] for q in prompts)
    records = json.loads(dispatch.await_args.kwargs["messages"][1]["content"])["requirements"]
    assert [r.get("in_reply_to") for r in records] == [None, None, *prompts, None]
    assert [r["text"] for r in records][2:4] == ["纸笔。", "每天二十张。"]
    rate.enabled = True
    priced = (await ask(history))["content"]
    assert "您的预算是 5,000 元" in priced and "8,000 元" not in priced
    assert "4,530 元–10,560 元" in priced and "估算依据" in priced and "待您确认" in priced
    assert dispatch.await_count == 5


@pytest.mark.parametrize(
    "text", ["客户已确认该方案，继续吗？", "请支付定金吗？", "总价500元可以吗？"]
)
def test_no_commercial_commitment_in_clarification(text):
    with pytest.raises(ValueError):
        parse_semantic_plan(["请给项目初步报价"], json.dumps({"clarifying_question": text}))
