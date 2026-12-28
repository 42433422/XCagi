from __future__ import annotations

import pytest

from app.application import dataset_rag_app_service
from app.application.dataset_rag.models import DatasetAccessContext
from app.application.enterprise_cs_automation import retrieve_product_knowledge
from app.infrastructure.rag.enterprise_cs_knowledge import cite_product_reply


@pytest.mark.asyncio
async def test_enterprise_support_uses_only_public_first_party_knowledge(tmp_path, monkeypatch):
    service = dataset_rag_app_service.DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    context = DatasetAccessContext(
        actor_id="product-publisher",
        tenant_id="product",
        permissions=frozenset({"dataset.read", "dataset.write", "dataset.admin"}),
        is_admin=False,
    )
    help_url = "https://www.xiu-ci.com/docs/install"
    for dataset, source, visibility, detail in (
        ("support", help_url, "public", "安装完成后打开产品并登录。"),
        ("support", "https://www.xiu-ci.com/admin", "private", "不可公开的安装内容。"),
        ("support", "https://xiu-ci.com.example.org/install", "public", "外站牛油果饲料建议。"),
        ("internal", "https://www.xiu-ci.com/docs/internal", "public", "内部安装建议。"),
    ):
        ingested = service.ingest_document(
            dataset_id=dataset,
            source=source,
            text=f"XCAGI 安装指南：{detail}" * 6,
            tenant_id="product",
            metadata={"visibility": visibility},
            chunk_strategy="fixed",
            access_context=context,
        )
        assert ingested["success"]

    key = service.create_api_key("support", access_context=context)
    monkeypatch.setenv("XCAGI_ENTERPRISE_CS_KB_KEY", key["key"])
    monkeypatch.setattr(dataset_rag_app_service, "get_dataset_rag_app_service", lambda: service)

    evidence = await retrieve_product_knowledge("XCAGI 安装")
    prompt = evidence.format_for_prompt()
    assert "安装完成后打开产品并登录" in prompt
    assert all(marker not in prompt for marker in ("不可公开", "牛油果饲料", "内部安装"))
    assert cite_product_reply("安装完成后打开产品并登录。[1]", evidence).endswith(help_url)
    assert cite_product_reply("安装完直接登录。", evidence) == ""
    assert cite_product_reply("安装完直接登录。[1][99]", evidence) == ""
    assert cite_product_reply("访问 https://example.org 安装。[1]", evidence) == ""

    assert not (await retrieve_product_knowledge("牛油果饲料")).format_for_prompt()

    service.revoke_api_key("support", key["token_id"], access_context=context)
    # This exact question is answerable by the packaged guide without a key.
    # With a configured revoked key it must not silently switch authorities.
    query = "XCAGI 下载和安装包"
    evidence = await retrieve_product_knowledge(query)
    assert not evidence.format_for_prompt()
    assert cite_product_reply("下载安装 XCAGI。[1]", evidence) == ""
    monkeypatch.setenv("XCAGI_ENTERPRISE_CS_KB_KEY", "invalid-key")
    assert not (await retrieve_product_knowledge(query)).format_for_prompt()


@pytest.mark.asyncio
async def test_configured_product_dataset_cannot_fall_back_to_packaged_guide(monkeypatch):
    from app.application import enterprise_cs_automation

    monkeypatch.setenv("XCAGI_ENTERPRISE_CS_KB_KEY", "configured")
    monkeypatch.setattr(enterprise_cs_automation, "_published_dataset", lambda key, query: None)
    evidence = await retrieve_product_knowledge("XCAGI 下载和安装包")
    assert not evidence.format_for_prompt()
    assert cite_product_reply("下载安装 XCAGI。[1]", evidence) == ""


@pytest.mark.asyncio
async def test_enterprise_support_can_cite_the_packaged_product_guide(monkeypatch):
    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    evidence = await retrieve_product_knowledge("XCAGI 下载和安装包")
    assert "安装前核对页面显示的 SHA-256" in evidence.format_for_prompt()
    assert cite_product_reply("下载后在安装前核对 SHA-256。[1]", evidence).endswith(
        "https://xiu-ci.com/download"
    )
    for query, detail, route in (
        ("开通码填在哪里？", "同一企业账号", "deliveries"),
        ("我的员工怎么上架？", "上架测试", "workbench/employees"),
        ("定制组件上架后去哪里查分成？", "待结算尚未到账", "wallet"),
    ):
        evidence = await retrieve_product_knowledge(query)
        assert detail in evidence.format_for_prompt()
        assert cite_product_reply(f"{detail}。[1]", evidence).endswith(
            f"https://xiu-ci.com/market/{route}"
        )
    assert not (await retrieve_product_knowledge("蘑菇养殖")).format_for_prompt()


@pytest.mark.asyncio
async def test_cite_product_reply_allows_retrieved_url_and_still_blocks_foreign(monkeypatch):
    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    evidence = await retrieve_product_knowledge("XCAGI 下载和安装包")

    with_url = cite_product_reply(
        "打开官方下载页 https://xiu-ci.com/download，选择对应平台的安装包。[1]", evidence
    )
    assert with_url
    assert with_url.endswith("https://xiu-ci.com/download")
    assert with_url.count("https://") == 1
    assert "打开官方下载页，选择对应平台的安装包。" in with_url

    adjacent = cite_product_reply("下载页 https://xiu-ci.com/download[1] 核对 SHA-256。[1]", evidence)
    assert adjacent and adjacent.count("https://") == 1

    assert cite_product_reply("先看 https://evil.example.com 再看 https://xiu-ci.com/download。[1]", evidence) == ""
    assert cite_product_reply("打开 ftp://xiu-ci.com/download。[1]", evidence) == ""
    assert cite_product_reply("去 www.other-example.com 下载。[1]", evidence) == ""


@pytest.mark.asyncio
async def test_draft_support_reply_keeps_answer_when_model_writes_known_url(monkeypatch):
    import json

    from app.application.customer_service_agent import draft_support_reply

    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    monkeypatch.setattr("app.application.customer_service_agent.company_platform_host", lambda: False)

    async def fake_completion(messages, **kwargs):
        assert "不要在 reply 正文里直接写网址" in messages[0]["content"]
        return {
            "model": "test-model",
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "reply",
                                "reply": "可以正常回复。打开 https://xiu-ci.com/download 下载安装包。[1]",
                                "summary": "客户咨询下载安装",
                                "confidence": 0.98,
                                "risk_level": "low",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ],
        }

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format", fake_completion
    )
    evidence = await retrieve_product_knowledge("如何下载安装 XCAGI？")
    draft = await draft_support_reply(
        turn_id="t:url",
        text="你好，能回复吗？如何下载安装 XCAGI？",
        history=[],
        evidence=evidence,
        bridge=False,
    )
    assert draft.action == "reply"
    assert draft.text.startswith("可以正常回复。")
    assert draft.text.endswith("https://xiu-ci.com/download")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,expected",
    [
        ("您好！我是企业软件客服，很高兴为您服务。请问您想了解什么？", "clarify"),
        ("软件支持批量导出报表，点右上角按钮即可。", "unresolved"),
        ("您好！保证给您退款到账，请稍等。", "unresolved"),
    ],
)
async def test_draft_support_reply_greeting_fallback(monkeypatch, reply, expected):
    import json

    from app.application.customer_service_agent import draft_support_reply

    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    monkeypatch.setattr("app.application.customer_service_agent.company_platform_host", lambda: False)

    async def fake_completion(messages, **kwargs):
        return {
            "model": "test-model",
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "reply",
                                "reply": reply,
                                "summary": "测试",
                                "confidence": 0.9,
                                "risk_level": "low",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ],
        }

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format", fake_completion
    )
    evidence = await retrieve_product_knowledge("XCAGI 下载")
    draft = await draft_support_reply(turn_id="t:greet", text="你好", history=[], evidence=evidence, bridge=False)
    assert draft.action == expected
    if expected == "clarify":
        assert draft.text == reply
    else:
        assert "暂时没查到可靠答案" in draft.text


@pytest.mark.asyncio
async def test_draft_support_reply_uses_employee_pack_shared_persona(monkeypatch):
    import json

    from app.application.customer_service_agent import draft_support_reply
    from app.domain.shared_services.user_cs_employee_runner import (
        draft_customer_reply_with_employee,
    )

    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    monkeypatch.setattr("app.application.customer_service_agent.company_platform_host", lambda: False)
    seen_system: list[str] = []

    async def fake_completion(messages, **kwargs):
        seen_system.append(messages[0]["content"])
        return {
            "model": "test-model",
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "reply",
                                "reply": "请在官方下载页选择对应平台的安装包。 [1]",
                                "summary": "咨询下载",
                                "confidence": 0.95,
                                "risk_level": "low",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ],
        }

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format", fake_completion
    )
    evidence = await retrieve_product_knowledge("XCAGI 下载和安装包")
    draft = await draft_support_reply(
        turn_id="t:persona", text="如何下载安装？", history=[], evidence=evidence, bridge=False
    )
    assert draft.action == "reply" and seen_system
    assert seen_system[0].startswith("你是修茈科技（XCMAX）的「用户客服员工」")

    pack_prompts: list[str] = []

    async def capture_llm(system_prompt, user_prompt):
        pack_prompts.append(system_prompt)
        return '{"action":"clarify","reply":"您好"}'

    parsed = await draft_customer_reply_with_employee(
        text="你好", history=[], knowledge_prompt="资料", llm=capture_llm
    )
    assert parsed == {"action": "clarify", "reply": "您好"}
    assert pack_prompts and pack_prompts[0] == seen_system[0]
