"""Offline customer-service handoff content; no channel send or granted principal."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

import app.application.user_cs_im_bridge as bridge

CORE = Path(__file__).resolve().parents[2] / (
    "mods/_employees/user-customer-service-officer/backend/vendor/customer_service_im/core.py"
)


@pytest.mark.parametrize(
    "need,kind,topic,expected",
    [
        ("business", "requirements", "general", "需求"),
        ("business", "product", "general", "产品能力"),
        ("public_guide", "price", "download", "报价"),
        ("price", "product", "general", "报价"),
        ("purchase", "", "download", "购买"),
        ("cooperation", "", "general", "合作"),
        ("business", "timeline", "general", "工期"),
        ("account", "", "account_login", "账号"),
        ("delivery", "", "installation_error", "交付"),
        ("technical", "", "general", "故障"),
        ("business", "虚构客户原句", "general", "业务"),
        ("public_guide", "", "employee_visibility", "员工目录"),
    ],
)
def test_handoff_keeps_only_host_topic(tmp_path, monkeypatch, need, kind, topic, expected):
    spec = importlib.util.spec_from_file_location("offline_cs", CORE)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "_cs_module", lambda: core)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *args: True)

    async def classify(*args):
        return json.dumps(
            dict(
                intent="support",
                should_reply=True,
                handoff=True,
                reply_mode="needs_help",
                need=need,
                business_question=kind,
                public_topic=topic,
                summary="虚构模型备忘",
                reply="未核实的答复",
            )
        )

    monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda _: classify)
    result = asyncio.run(
        bridge.reply_wechat(
            None,
            {"user_id": 7},
            contact="合成对象",
            message="虚构客户原句，内部参考样本甲。",
            history=["虚构历史"],
            is_group=False,
        )
    )
    assert result["action"] == "reply"
    saved = core._load_state(7, tmp_path)
    assert len(saved["handoffs"]) == 1
    summary = saved["handoffs"][0]["summary"]
    assert expected in summary and "待核" in summary
    if not kind and need in ("account", "delivery", "technical"):
        assert result["support_help_reason"] == need
        assert result["support_help_state"] == "customer_scope_required"
    if need == "public_guide" and not kind:
        assert result["support_help_state"] == "pending"
    if kind == "price":
        assert result["support_help_state"] == "business_scope_required"
    assert not any(x in json.dumps(saved, ensure_ascii=False) for x in ("虚构", "未核实的答复"))


@pytest.mark.parametrize(
    "key",
    ["_credential_authorization", "active_mod_id", "employee_id", "_mod_authorization", "mod_id"],
)
def test_public_help_rejects_foreign_scope_before_lookup(key, monkeypatch):
    from app.application import support_runtime_help as help_module
    from app.application.employee_runtime import reviewed_public_guide as reviewed
    from app.application.support_employee_origin import PUBLIC_SUPPORT_QUERIES

    def forbidden(*args, **kwargs):
        pytest.fail("delegated context reached role lookup")

    monkeypatch.setattr(reviewed, "resolve_current_origin_reviewed_guide", forbidden)
    event = "00000000-0000-4000-8000-000000000008"
    corr = help_module._canonical(
        dict(source="wechat_public_support", owner="7", tenant="8", event=event)
    )
    # Untrusted dictionary with no signed actor or real credentials.
    ctx = {
        "user_id": 7,
        "tenant_id": 8,
        "_actor_authorization": {"invalid": True},
        "_local_admin_request": True,
        key: "synthetic",
    }
    query = PUBLIC_SUPPORT_QUERIES["first_use"]
    result = asyncio.run(
        help_module.request_public_support_help(
            ctx,
            received_event=event,
            message=query,
            intent="support",
            handoff=True,
            origin_run_id="offline",
            origin_correlation_id=corr,
        )
    )
    assert result == {"state": "pending", "reason": "unsupported_host_scope"}
    with pytest.raises(ValueError, match="范围"):
        help_module.restore_public_support_gate(
            dict(ctx, turn_id=f"wechat-support-{corr}"),
            {
                "support_gate_protocol": "host.wechat-public-support.v1",
                "origin_run_id": "offline",
                "correlation_id": corr,
                "公开问题": query,
            },
        )


def test_recovery_never_looks_up_an_unprojected_question(monkeypatch):
    from app.application import capability_catalog, support_runtime_help

    def forbidden(*args, **kwargs):
        pytest.fail("customer text reached capability lookup")

    monkeypatch.setattr(capability_catalog, "authorized_tool_specs", forbidden)
    with pytest.raises(ValueError, match="范围"):
        support_runtime_help.restore_public_support_gate(
            {"turn_id": "wechat-support-offline"},
            {
                "support_gate_protocol": "host.wechat-public-support.v1",
                "origin_run_id": "offline",
                "correlation_id": "offline",
                "公开问题": "虚构客户原句",
            },
        )


def test_missing_identity_keeps_public_help_pending():
    from app.application.support_runtime_help import request_public_support_help

    result = asyncio.run(
        request_public_support_help(
            {},
            received_event="00000000-0000-4000-8000-000000000008",
            message="虚构客户原句",
            intent="support",
            handoff=True,
        )
    )
    assert result == {"state": "pending", "reason": "host_identity_required"}
