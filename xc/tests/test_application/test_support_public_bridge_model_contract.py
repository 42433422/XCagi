from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

CORE = (
    Path(__file__).resolve().parents[2]
    / "mods/_employees/user-customer-service-officer/backend/vendor/customer_service_im/core.py"
)


def _run_bridge_with_model_text(monkeypatch, tmp_path, raw_text, help_state="guide_verified"):
    import asyncio

    from app.application import support_employee_origin as origin_module
    from app.application import support_runtime_help as help_module
    from app.application import user_cs_im_bridge as bridge

    spec = importlib.util.spec_from_file_location("cs_core_model_text", CORE)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "_cs_module", lambda: core)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *a, **k: True)
    admission = origin_module.OriginAdmission("admitted", "origin-unit", "corr-unit")
    monkeypatch.setattr(origin_module, "admit_support_employee_origin", lambda *a, **k: admission)
    monkeypatch.setattr(origin_module, "bind_current_support_query", lambda admission, *a: admission)
    monkeypatch.setattr(origin_module, "settle_support_employee_origin", lambda *a: None)
    seen = {}

    async def llm(system, prompt):
        seen["prompt"] = prompt
        return raw_text

    async def help_stub(context, **kwargs):
        seen["help_kwargs"] = kwargs
        return {
            "state": help_state,
            "receipt": {
                "data": {
                    "sources": [{"text": "官方安装说明。", "source_url": "https://xiu-ci.com/download"}],
                    "public_release": {"status": "verified_public_download_manifest", "version": "1.0.0"},
                }
            },
        }

    monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda request: llm)
    monkeypatch.setattr(help_module, "request_public_support_help", help_stub)
    result = asyncio.run(
        bridge.reply_wechat(
            None,
            {"user_id": 181},
            contact="模型输出回归客户",
            message="Windows 主程序怎么下载？",
            history=[],
            is_group=False,
            received_event="25794a4b-86d6-4707-9f1c-d47592d69e22",
        )
    )
    return result, seen


def test_model_prose_wrapped_json_still_requests_public_help(monkeypatch, tmp_path):
    decision = (
        '{"reply": "我来帮你查官方安装包", "should_reply": true, "intent": "support", '
        '"summary": "下载咨询", "handoff": true, "reply_mode": "needs_help", '
        '"need": "public_guide", "public_topic": "download", "known_system": "windows_x64"}'
    )
    raw = "Public guide needed for download/install question. Let me reason first.\n" + decision
    result, seen = _run_bridge_with_model_text(monkeypatch, tmp_path, raw)
    assert result["action"] == "reply", result
    assert result["support_help_state"] == "guide_verified"
    assert seen["help_kwargs"]["message"] == "Windows电脑如何下载XCAGI主程序"
    assert "reply_mode" in seen["prompt"]
    from app.application.user_cs_im_bridge import _parse_employee_decision

    assert _parse_employee_decision("</think>\n" + decision)["reply_mode"] == "needs_help"


def test_model_omits_reply_mode_with_explicit_public_need_and_user_schema_note(monkeypatch, tmp_path):
    raw = json.dumps(
        {
            "reply": "请问系统？",
            "should_reply": True,
            "intent": "consult",
            "handoff": True,
            "need": "public_guide",
            "public_topic": "download",
            "known_system": "windows_x64",
        }
    )
    result, seen = _run_bridge_with_model_text(monkeypatch, tmp_path, raw)
    assert result["action"] == "reply", result
    assert result["support_help_state"] == "guide_verified"
    assert seen["help_kwargs"]["message"] == "Windows电脑如何下载XCAGI主程序"
    assert "reply_mode" in seen["prompt"] and "public_topic" in seen["prompt"]


def test_tool_call_markup_with_embedded_json_never_triggers_help(monkeypatch, tmp_path):
    raw = '<tool_call>{"reply_mode": "public_guide", "need": "public_guide", "should_reply": true}</tool_call>'
    result, seen = _run_bridge_with_model_text(monkeypatch, tmp_path, raw)
    assert result["action"] == "skip"
    assert "help_kwargs" not in seen


def test_public_help_uses_reply_completion_mode_matching_verifier(monkeypatch):
    """公开指引核验报告 mode=reply；completion_mode=business 会被 goal_report_coverage 拒绝。"""
    import asyncio

    from app.application import capability_catalog, support_employee_origin
    from app.application import support_runtime_help as help_module
    from app.application.agent_runtime import gateway
    from app.application.employee_runtime import reviewed_public_guide as reviewed

    captured = {}

    async def fake_runtime(*args, **kwargs):
        captured.update(kwargs)
        return {"ok": False, "run_id": "p-test"}

    monkeypatch.setattr(reviewed, "resolve_current_origin_reviewed_guide", lambda *a, **k: None)
    monkeypatch.setattr(
        capability_catalog,
        "authorized_tool_specs",
        lambda ctx: {("support_public", "guide"): SimpleNamespace(read_only=True, idempotent=True, risk="low")},
    )
    monkeypatch.setattr(
        support_employee_origin,
        "read_current_support_origin",
        lambda ctx, *, origin_run_id, correlation_id, query: {
            "admitted": True,
            "state": "running",
            "recipient_employee_id": "user-customer-service-officer",
            "owner": "1",
            "tenant": "10",
            "origin_run_id": origin_run_id,
            "correlation_id": correlation_id,
        },
    )
    monkeypatch.setattr(gateway, "run_runtime_task_async", fake_runtime)
    ctx = {"user_id": 1, "tenant_id": 10, "_local_admin_request": True, "_actor_authorization": {"owner": "1"}}
    event = "25794a4b-86d6-4707-9f1c-d47592d69e22"
    corr = help_module._canonical({"source": "wechat_public_support", "owner": "1", "tenant": "10", "event": event})
    out = asyncio.run(
        help_module.request_public_support_help(
            ctx,
            received_event=event,
            message="Windows电脑如何下载XCAGI主程序",
            intent="support",
            handoff=True,
            origin_run_id="origin-1",
            origin_correlation_id=corr,
        )
    )
    assert out["state"] == "pending" and captured["completion_mode"] == "reply"
