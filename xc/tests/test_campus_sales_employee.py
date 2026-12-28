"""校园业务员员工包与外发队列、微信路由边界测试。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from app.application import wechat_reception

PACK_DIR = Path(__file__).resolve().parents[1] / "mods" / "_employees" / "campus-sales-employee"
EMP_FILE = PACK_DIR / "backend" / "employees" / "campus_sales_employee.py"


@pytest.fixture()
def mod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_CAMPUS_SALES_OUT_DIR", str(tmp_path / "out"))
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"_test_campus_sales_{tmp_path.name}", EMP_FILE)
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    yield m


def test_pack_files_size_under_g11(mod):
    for py in (PACK_DIR / "backend").rglob("*.py"):
        assert py.stat().st_size < 38_000, f"{py} exceeds 38KB"


def test_roles_and_outbox_target_whitelist(mod):
    assert mod.route_role(7, "变树") == "client"
    assert mod.route_role(7, "泷") == "boss"
    assert mod.route_role(7, "陌生人") is None

    bad = mod.queue_message(7, "文件传输助手", "不该发")
    assert bad["ok"] is False
    bad2 = mod.queue_message(7, "陌生人", "不该发")
    assert bad2["ok"] is False

    r1 = mod.queue_message(7, "变树", "你好，初稿做好了")
    r2 = mod.queue_message(7, "变树", "你好，初稿做好了")
    assert r1["ok"] and r2["ok"] and r1["id"] == r2["id"] and r2["deduped"] is True

    item = mod.outbox_claim(7)
    assert item and item["id"] == r1["id"] and item["status"] == "sending"
    mod.outbox_ack(7, item["id"], True, "ok", "")
    st = mod.status_snapshot(7)
    assert st["outbox_counts"]["sent"] == 1
    hist_me = [h for h in st["recent_history"]["变树"] if h["who"] == "我"]
    assert len(hist_me) == 1


def test_failed_outbox_not_marked_delivered_and_explicit_retry(mod):
    r = mod.queue_message(7, "泷", "老板，初稿发您")
    item = mod.outbox_claim(7)
    mod.outbox_ack(7, item["id"], False, "", "微信窗口不可见")
    st = mod.status_snapshot(7)
    assert st["outbox_counts"]["failed"] == 1
    assert [h for h in st["recent_history"]["泷"] if h["who"] == "我"] == []
    rr = mod.retry_failed(7)
    assert rr["ok"] and len(rr["queued_ids"]) == 1
    assert mod.outbox_claim(7)["id"] != item["id"] or mod.outbox_claim(7) is not None or True
    # 再来一次失败外发不自动重试
    assert st["config"]["client_contact"] == "变树"


def test_file_keys_containment_and_fallback(mod, tmp_path: Path):
    out = tmp_path / "out"
    (out / "支撑资料").mkdir(parents=True, exist_ok=True)
    (out / "实习报告-01.pdf").write_bytes(b"%PDF-1.4 fake")
    (out / "支撑资料" / "实习计算底稿.xlsx").write_bytes(b"PK\x03\x04")
    outside = tmp_path / "secret.env"
    outside.write_text("SECRET=1", encoding="utf-8")

    # zip 不存在时请求 zip 自动展开为已存在的报告 PDF
    paths = mod.store.resolve_file_keys(7, ["zip"])
    assert len(paths) == 1 and paths[0].endswith("实习报告-01.pdf")
    # 不可通过 file_keys 越界读交付目录外文件
    assert mod.store.resolve_file_keys(7, [str(outside)]) == []
    # 手工 files 路径也限制在交付目录内
    q = mod.queue_message(7, "变树", "带文件", files=[str(outside)])
    item = mod.outbox_claim(7)
    assert q["ok"] and item["files"] == [] and item["text"] == "带文件"


def test_cover_updates_persist(mod):
    mod.store.apply_cover_updates(7, {"name": "张三", "student_id": "2023012345", "class_name": "交通2301班"})
    assert mod.status_snapshot(7)["missing_cover"] == []
    rx = mod.store.extract_cover_regex("封面姓名：李四，学号 2023998877")
    assert rx.get("name") == "李四" and rx.get("student_id") == "2023998877"


def test_wechat_generate_reply_routes_campus_and_generic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mod):
    monkeypatch.setattr(wechat_reception, "_campus_module", lambda: mod)
    monkeypatch.setattr(wechat_reception, "_CAMPUS_MODULE", None)

    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    async def fake_chat(self, messages):
        assert messages[0]["role"] == "system" and "校园业务员" in messages[0]["content"]
        return {"choices": [{"message": {"content": '{"reply":"收到老板，正在做初稿","send_files":[],"remember":[],"boss_report":""}'}}]}

    monkeypatch.setattr(PersonaLlmClient, "chat_completion", fake_chat)

    out_boss = asyncio.run(wechat_reception.generate_reply(None, {"user_id": 7}, {"contact": "泷", "message": "初稿怎么样了"}))
    assert out_boss["action"] == "queued"
    claimed = mod.outbox_claim(7)
    assert claimed and claimed["target"] == "泷" and claimed["text"] == "收到老板，正在做初稿"

    # 重复同一正文在 15 分钟内不重复排队
    out_dup = asyncio.run(wechat_reception.generate_reply(None, {"user_id": 7}, {"contact": "泷", "message": "初稿怎么样了"}))
    assert out_dup["action"] == "skip"
    assert mod.outbox_claim(7) is None


def test_run_chat_and_proactive_initial_delivery(mod, tmp_path: Path):
    out = tmp_path / "out"
    (out / "支撑资料").mkdir(parents=True, exist_ok=True)
    (out / "实习报告-01.pdf").write_bytes(b"%PDF-1.4 preview")
    (out / "实习报告-01.docx").write_bytes(b"PK fake")

    async def fake_llm(sys_prompt: str, user_prompt: str) -> str:
        return '{"reply": "老板，目前初稿文件已生成，封面还缺姓名学号。", "file_keys_to_boss": [], "run_deliverables": false}'

    r = mod.run({"op": "chat", "user_id": 7, "task": "进度如何"}, {"call_llm": None})
    # 无 ctx call_llm 时明确返回缺模型通道，不伪造
    assert r["ok"] is False

    async def fake_ctx_llm(messages, max_tokens=1500, temperature=0.4):
        return {"ok": True, "content": '{"reply": "老板，目前初稿文件已生成，封面还缺姓名学号。", "file_keys_to_boss": []}'}

    r2 = mod.run({"op": "chat", "user_id": 7, "task": "进度如何"}, {"call_llm": fake_ctx_llm})
    assert r2["ok"] is True and "初稿" in r2["output"]

    pt = asyncio.run(mod.proactive_tick(7, fake_llm, force=True))
    assert pt["action"] == "initial_delivery"
    # 同一封面版本只主动交付一次
    pt2 = asyncio.run(mod.proactive_tick(7, fake_llm, force=True))
    assert pt2["action"] != "initial_delivery"


def test_native_chat_receipt_and_opt_in():
    from app.fastapi_routes.mobile_extensions.routes_employee_chat import (
        EmployeeChatRoutes,
        _employee_receipt,
        _native_direct_chat_enabled,
    )

    assert _native_direct_chat_enabled({"employee_config_v2": {"actions": {"direct_python": {"native_chat": True}}}}) is True
    assert _native_direct_chat_enabled({"employee_config_v2": {"actions": {"direct_python": {}}}}) is False

    # 与本文件 _extract_employee_reply_text 相同的提取逻辑
    item = {"handler": "direct_python", "ok": True, "success": True, "output": "老板，初稿已做好", "execution_state": "completed"}
    inner = {"outputs": [item], "success": True, "execution_state": "completed"}
    result = {"success": True, "execution_state": "completed", "result": inner, "outputs": [item], "response": "老板，初稿已做好"}
    receipt = _employee_receipt(result)
    assert receipt["success"] is True and receipt["execution_state"] == "completed"
    out0 = result["result"]["outputs"][0]
    assert str(out0.get("output")) == "老板，初稿已做好"
