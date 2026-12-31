"""Public company FAQ via the ordinary employee reply entry, no external send."""
import asyncio
import importlib.util
import json
from pathlib import Path


def test_company_identity_preserves_existing_reply_boundary(tmp_path):
    path = (
        Path(__file__).resolve().parents[2]
        / "mods/_employees/user-customer-service-officer/backend/vendor/customer_service_im/core.py"
    )
    spec = importlib.util.spec_from_file_location("company_identity_cs", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    async def exercise():
        calls = []

        async def llm(system, user):
            calls.append(system)
            return json.dumps(
                {"reply": "请说明问题", "should_reply": True, "intent": "support", "handoff": True},
                ensure_ascii=False,
            )

        kw = dict(
            user_id=1,
            channel="wechat",
            scene="private",
            contact="synthetic",
            history=[],
            llm=llm,
            base_dir=tmp_path,
        )
        result = await module.handle_im_turn(message="你们是什么公司？", **kw)
        assert result["action"] == "reply" and result["intent"] == "consult"
        assert not result["handoff"] and not calls
        assert "XCAGI" in result["reply"] and "负责人审批" in result["reply"]
        repeat = await module.handle_im_turn(message="你们是什么公司？", **kw)
        assert repeat["action"] == "skip" and not calls
        fault = await module.handle_im_turn(
            message="你们是什么公司？我的软件报错，请开工单", **kw
        )
        assert fault["handoff"] and calls
        assert "XCAGI" in calls[-1] and "XCMAX" not in calls[-1]
        await module.handle_im_turn(
            message="你们是什么公司？", **{**kw, "scene": "group"}
        )
        assert len(calls) == 2
        short = await module.handle_im_turn(
            message="贵公司的产品叫什么", **{**kw, "contact": "other", "max_chars": 35}
        )
        assert "关键事项由负责人审批" in short["reply"]
        assert len(short["reply"]) <= 35
        tiny = await module.handle_im_turn(
            message="请介绍一下修茈科技", **{**kw, "contact": "tiny", "max_chars": 15}
        )
        assert "无人" not in tiny.get("reply", "") and len(tiny.get("reply", "")) <= 15

    asyncio.run(exercise())
