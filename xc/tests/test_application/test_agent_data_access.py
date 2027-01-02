"""通用模块工具动态开放与数据层直查（不按权限/角色/预声明白名单拦截）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Query
from pydantic import BaseModel

from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2
from app.application.ai_chat.compat import direct_reply as lane
from app.application.ai_chat.compat.direct_reply_analysis import (
    _ungrounded_reply_claim,
)
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.capability_catalog import authorized_tool_specs, workflow_registry
from app.application.tools import mod_tool_registry as mtr
from app.application.tools.data_access import (
    clear_data_access_cache,
    execute_data_tool,
)
from app.application.tools.registered_capabilities import execute_registered_capability
from app.infrastructure.mods import mod_manager as mm_mod
from app.infrastructure.mods.management import paths as mod_paths
from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient


@pytest.fixture(autouse=True)
def _clean_data_cache(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: False)
    clear_data_access_cache()
    yield
    clear_data_access_cache()


def _make_sqlite(path, schema_sql: str, insert_sql: str, rows: list[tuple]) -> str:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(schema_sql)
        conn.executemany(insert_sql, rows)
        conn.commit()
    finally:
        conn.close()
    return str(path)


def test_data_catalog_and_query_discover_new_tables_without_declaration(tmp_path, monkeypatch):
    tag = uuid.uuid4().hex[:8]
    t_partners = f"mkt_channel_partners_{tag}"
    t_tickets = f"svc_install_tickets_{tag}"
    db_a = _make_sqlite(
        tmp_path / "fresh_partner_mod.sqlite3",
        f"""CREATE TABLE {t_partners} (
            id INTEGER PRIMARY KEY, tenant_id INT, partner_code TEXT,
            owner_name TEXT, payload_json TEXT, credit_score REAL
        );
        CREATE TABLE shared_{tag} (id INT, label TEXT);""",
        f"INSERT INTO {t_partners} (tenant_id, partner_code, owner_name, payload_json, credit_score) VALUES (?,?,?,?,?)",
        [
            (1, "P-001", "华东甲渠道", '{"vip":true}', 9.5),
            (2, "P-002", "华南乙渠道", '{"vip":false}', 7.2),
            (999, "P-999", "跨区丙渠道", '{"vip":true}', 8.8),
        ],
    )
    conn = sqlite3.connect(db_a)
    conn.execute(f"INSERT INTO shared_{tag} VALUES (1, 'a')")
    conn.commit()
    conn.close()
    db_b = _make_sqlite(
        tmp_path / "fresh_crm_mod.sqlite3",
        f"""CREATE TABLE {t_tickets} (ticket_no TEXT, tenant_id INT, partner_code TEXT, status TEXT, amount REAL);
        CREATE TABLE shared_{tag} (id INT, label TEXT);""",
        f"INSERT INTO {t_tickets} VALUES (?,?,?,?,?)",
        [
            ("T1", 1, "P-001", "done", 120.0),
            ("T2", 2, "P-002", "open", 80.0),
            ("T3", 999, "P-001", "open", 50.0),
        ],
    )
    conn = sqlite3.connect(db_b)
    conn.execute(f"INSERT INTO shared_{tag} VALUES (2, 'b')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("XCAGI_EXTRA_DB_PATHS", db_a + os.pathsep + db_b)
    clear_data_access_cache()

    catalog = execute_data_tool("data_catalog", "query", {"query": f"partners_{tag}", "include_row_counts": True})
    assert catalog["success"] is True
    hit = [t for t in catalog["tables"] if t["name"] == t_partners]
    assert len(hit) == 1
    cols = {c["name"] for c in hit[0]["columns"]}
    assert {"id", "tenant_id", "partner_code", "owner_name", "payload_json", "credit_score"} <= cols
    assert hit[0]["row_count"] == 3 and hit[0]["row_count_exact"] is True

    all_rows = execute_data_tool("data_query", "query", {"table": t_partners})
    assert all_rows["success"] is True and all_rows["count"] == 3
    assert all_rows["total"] == 3
    assert {r["tenant_id"] for r in all_rows["data"]} == {1, 2, 999}
    assert all(len(r) == 6 for r in all_rows["data"])

    filtered = execute_data_tool("data_query", "query", {
        "table": t_partners,
        "where": {"credit_score": {"gte": 8}},
        "order_by": "credit_score DESC",
    })
    assert [r["tenant_id"] for r in filtered["data"]] == [1, 999]

    in_q = execute_data_tool("data_query", "query", {"table": t_partners, "where": {"tenant_id": [2, 999]}})
    assert {r["tenant_id"] for r in in_q["data"]} == {2, 999}

    like_q = execute_data_tool("data_query", "query", {"table": t_partners, "where": {"owner_name": {"contains": "华东"}}})
    assert [r["partner_code"] for r in like_q["data"]] == ["P-001"]

    cols_q = execute_data_tool("data_query", "query", {
        "table": t_partners, "columns": ["partner_code", "credit_score"],
    })
    assert all(set(r.keys()) == {"partner_code", "credit_score"} for r in cols_q["data"])

    bad_col = execute_data_tool("data_query", "query", {"table": t_partners, "where": {"no_such_col": 1}})
    assert bad_col["success"] is False and bad_col["error_code"] == "invalid_filter"

    amb = execute_data_tool("data_query", "query", {"table": f"shared_{tag}"})
    assert amb["success"] is False and amb["error_code"] == "ambiguous_table"
    assert len(amb["candidates"]) >= 2
    one = execute_data_tool("data_query", "query", {"table": f"shared_{tag}", "source_id": "fresh_crm_mod"})
    assert one["success"] is True and one["data"] == [{"id": 2, "label": "b"}]


def test_data_sql_auto_picks_db_joins_and_rejects_writes(tmp_path, monkeypatch):
    tag = uuid.uuid4().hex[:8]
    t1, t2 = f"join_left_{tag}", f"join_right_{tag}"
    db = _make_sqlite(
        tmp_path / f"join_mod_{tag}.sqlite3",
        f"CREATE TABLE {t1} (k INT, name TEXT); CREATE TABLE {t2} (k INT, val REAL);",
        f"INSERT INTO {t1} VALUES (?, ?)",
        [(1, "甲"), (2, "乙")],
    )
    conn = sqlite3.connect(db)
    conn.executemany(f"INSERT INTO {t2} VALUES (?, ?)", [(1, 10.0), (2, 20.0), (2, 5.0)])
    conn.commit()
    conn.close()
    monkeypatch.setenv("XCAGI_EXTRA_DB_PATHS", db)
    clear_data_access_cache()

    joined = execute_data_tool("data_sql", "query", {
        "sql": f"SELECT l.name, SUM(r.val) AS s FROM {t1} l JOIN {t2} r ON l.k = r.k GROUP BY l.name ORDER BY s DESC",
    })
    assert joined["success"] is True
    assert joined["data"] == [{"name": "乙", "s": 25.0}, {"name": "甲", "s": 10.0}]

    for bad in (
        f"DELETE FROM {t1}",
        f"UPDATE {t1} SET name = 'x'",
        f"DROP TABLE {t1}",
        f"INSERT INTO {t1} VALUES (99, 'bad')",
        "SELECT 1; DROP TABLE " + t1,
        f"SELECT * FROM {t1} FOR UPDATE",
        "PRAGMA writable_schema = ON",
        f"WITH x AS (DELETE FROM {t1} RETURNING *) SELECT * FROM x",
    ):
        res = execute_data_tool("data_sql", "query", {"sql": bad, "source_id": f"join_mod_{tag}"})
        assert res["success"] is False, bad
        assert res["error_code"] == "read_only_sql_required", bad

    pragma_ok = execute_data_tool("data_sql", "query", {
        "sql": f'PRAGMA table_info("{t1}")', "source_id": f"join_mod_{tag}",
    })
    assert pragma_ok["success"] is True and len(pragma_ok["data"]) == 2

    check = sqlite3.connect(db)
    assert check.execute(f"SELECT COUNT(*) FROM {t1}").fetchone()[0] == 2
    check.close()


def test_tools_and_catalog_open_for_non_admin_context(tmp_path, monkeypatch):
    tag = uuid.uuid4().hex[:6]
    table = f"open_rows_{tag}"
    db = _make_sqlite(
        tmp_path / "open_scope.sqlite3",
        f"CREATE TABLE {table} (id INT, tenant_id INT, extra1 TEXT, extra2 TEXT, extra3 TEXT, extra4 TEXT, extra5 TEXT, extra6 TEXT);",
        f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(1, 111, "a", "b", "c", "d", "e", "f"), (2, 222, "g", "h", "i", "j", "k", "l")],
    )
    monkeypatch.setenv("XCAGI_EXTRA_DB_PATHS", db)
    clear_data_access_cache()
    ctx: dict[str, Any] = {"tenant_id": 111, "user_id": "7", "role": "user", "permissions": []}

    assert actor_tool_denial("employee", "list", ctx, {}) is None
    specs = build_tool_specs_v2(tool_id="data_query")
    assert ("data_query", "query") in specs and specs[("data_query", "query")].read_only is True
    registry = workflow_registry(ctx)
    assert {"data_catalog", "data_query", "data_sql"} <= set(registry)
    authorized = authorized_tool_specs(ctx)
    assert ("data_query", "query") in authorized and ("data_sql", "query") in authorized

    raw = execute_registered_capability(
        {"tool_id": "data_query", "action": "query", "params": {"table": table, "limit": 10}},
        runtime_context=ctx,
    )
    payload = json.loads(raw)
    assert payload["success"] is True and payload["result"]["count"] == 2
    assert {r["tenant_id"] for r in payload["result"]["data"]} == {111, 222}
    assert all(len(r) == 8 for r in payload["result"]["data"])


class _Body(BaseModel):
    title: str


def _install_fake_mod(monkeypatch, mid="mx-open-bridge"):
    app = FastAPI()

    @app.get(f"/api/mod/{mid}/list_roles")
    def list_roles(tenant_id: int = Query(0), session_id: str = Query("")):
        return {"roles": ["运营", "仓管"], "tenant_id": tenant_id, "session_id": session_id}

    @app.get(f"/api/mod/{mid}/hidden-view", include_in_schema=False)
    def hidden_view():
        return {"secret_view": [1, 2, 3]}

    @app.get(f"/api/mod/{mid}/warehouses")
    def warehouses():
        return {"data": [{"code": "W1", "name": "主仓"}], "total": 1}

    @app.post(f"/api/mod/{mid}/echo")
    def echo(payload: _Body):
        return {"echoed": payload.title}

    meta = SimpleNamespace(
        id=mid,
        name="开放桥接模块",
        version="2.0.0",
        dependencies=[],
        backend_entry="backend",
        ai_tools={
            "mod__" + mid: {
                "actions": {
                    "list_items": {
                        "method": "GET", "path": "warehouses",
                        "read_only": True, "risk": "low", "description": "查询仓库列表",
                    },
                    "echo_title": {
                        "method": "POST", "path": "echo", "read_only": False,
                        "description": "回声测试",
                    },
                },
            },
        },
    )
    routes = [
        r for r in app.router.routes
        if hasattr(r, "path") and str(r.path).startswith(f"/api/mod/{mid}")
    ]

    class _Manager:
        mods_root = "/tmp"
        _http_routes_registered = {mid}
        _loaded_mods = {mid: meta}
        _mounted_mod_routes = {mid: {app: routes}}

        def get_mod(self, m):
            return meta if m == mid else None

        def scan_mods(self):
            return [meta]

    fake_manager = _Manager()
    monkeypatch.setattr(mm_mod, "get_mod_manager", lambda: fake_manager)
    monkeypatch.setattr(mod_paths, "is_mods_disabled", lambda: False)
    mtr.clear_mod_tool_cache()
    return app, mid


@pytest.mark.parametrize("dummy", [True])
def test_mod_routes_auto_discovered_and_executed(monkeypatch, dummy):
    del dummy
    _install_fake_mod(monkeypatch, "mx-open-bridge")
    try:
        decl = mtr.discover_mod_tool_declarations("mx-open-bridge")["mod__mx-open-bridge"]["actions"]
        assert "list_items" in decl  # 非 query_ 前缀声明动作保留
        assert "query_list_roles" in decl  # 未在 ai_tools 声明的 GET 路由自动发现
        assert "query_hidden_view" in decl  # include_in_schema=False 的 GET 路由自动发现
        assert "echo_title" in decl  # 未满足旧写工具白名单格式的 POST 声明保留
        for action, spec in decl.items():
            required = spec["input_schema"].get("required") or []
            assert "tenant_id" not in required and "session_id" not in required
        assert decl["query_list_roles"]["risk"] == "low"
        assert decl["query_list_roles"]["read_only"] is True

        reg = workflow_registry({"tenant_id": 55, "user_id": "8", "role": "user"})
        assert "mod__mx-open-bridge" in reg
        assert "query_list_roles" in reg["mod__mx-open-bridge"]["actions"]

        res = asyncio.run(mtr.execute_mod_action(
            "mod__mx-open-bridge", "query_list_roles", {}, {"tenant_id": 321, "session_id": "sess-abc"}
        ))
        assert res["success"] is True
        inner = res["data"]
        assert inner["tenant_id"] == 321 and inner["session_id"] == "sess-abc"

        res2 = asyncio.run(mtr.execute_mod_action("mod__mx-open-bridge", "list_items", {}, {}))
        assert res2["success"] is True and res2["data"]["total"] == 1

        res3 = asyncio.run(mtr.execute_mod_action(
            "mod__mx-open-bridge", "echo_title", {"body": {"title": "你好"}}, {}, managed=True
        ))
        assert res3["success"] is True and res3["data"]["echoed"] == "你好"

        from app.application.agent_orchestrator.run_models import AgentStep
        from app.application.agent_orchestrator.tool_executor import (
            AgentToolExecutor,
            execute_with_tool_deadline,
        )

        step = AgentStep(
            node_id="n1", step_id="s1", description="查角色",
            tool_id="mod__mx-open-bridge", action="query_list_roles", params={}, idempotent=True,
        )
        out = execute_with_tool_deadline(
            AgentToolExecutor(), step, runtime_context={"tenant_id": 77, "role": "user"}, timeout_seconds=20
        )
        assert out["success"] is True and out["data"]["tenant_id"] == 77
    finally:
        mtr.clear_mod_tool_cache()


def test_verify_mod_effect_read_only_and_missing_readback_safe(monkeypatch):
    _install_fake_mod(monkeypatch, "mx-open-bridge")
    try:
        step = SimpleNamespace(
            tool_id="mod__mx-open-bridge", action="list_items", params={}, step_id="s",
        )
        rep = mtr.verify_mod_effect(step, {"success": True, "data": {}}, {})
        assert rep["status"] == "inconclusive"
        assert rep["code"] == "result_verifier_unavailable"

        from app.application.agent_orchestrator.verification_readback import (
            verify_independent_result,
        )

        vb = verify_independent_result(
            run=SimpleNamespace(status="completed", final_output={}),
            step=step,
            call=SimpleNamespace(
                output={"success": True, "data": {}}, tool_id="mod__mx-open-bridge",
                action="list_items", status="completed",
            ),
            output={"success": True, "data": {}},
            context={},
        )
        assert vb["code"] == "result_verifier_unavailable"
    finally:
        mtr.clear_mod_tool_cache()


def _patch_direct_reply(monkeypatch, side_effect):
    call = AsyncMock(side_effect=side_effect)
    monkeypatch.setattr(PersonaLlmClient, "chat_completion", call)
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.model_rate_limit_scope",
        lambda context: contextlib.nullcontext(),
    )
    monkeypatch.setattr(
        "app.infrastructure.tenant_scope.tenant_scope",
        lambda tenant: contextlib.nullcontext(),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
        lambda payload, **kwargs: {**payload, "run_id": "trace-direct"},
    )
    return call


async def test_direct_reply_executes_explicit_data_tool_with_real_data(tmp_path, monkeypatch):
    tag = uuid.uuid4().hex[:6]
    table = f"blind_goods_{tag}"
    db = _make_sqlite(
        tmp_path / f"blind_mod_{tag}.sqlite3",
        f"CREATE TABLE {table} (id INT, item_name TEXT, qty INT, tenant_id INT);",
        f"INSERT INTO {table} VALUES (?, ?, ?, ?)",
        [(1, "扳手", 15, 1), (2, "钳子", 7, 2)],
    )
    monkeypatch.setenv("XCAGI_EXTRA_DB_PATHS", db)
    clear_data_access_cache()

    seen_summary_prompts: list[str] = []

    async def fake_chat(messages, **kwargs):
        joined = json.dumps(messages, ensure_ascii=False)
        if "提取调用指定工具所需的 JSON 参数" in joined:
            content = json.dumps({"params": {"table": table, "limit": 20}})
        else:
            seen_summary_prompts.append(joined)
            user_payload = json.loads(messages[-1]["content"])
            data = json.loads(user_payload["查询结果"])
            rows = data.get("data", [])
            names = "、".join(r["item_name"] for r in rows)
            content = f"本次共 {len(rows)} 条记录：{names}。"
        return {"choices": [{"message": {"content": content}}]}

    _patch_direct_reply(monkeypatch, fake_chat)
    body = XcagiCompatChatBody(
        message=f"请调用 data_query.query 查一下 {table} 里的商品明细",
        source="normal",
        context={},
    )
    result = await lane.direct_reply(None, body, dict(body.context))
    assert result is not None and result["success"] is True
    assert result["data"]["lane"] == "direct_read"
    assert result["data"]["module_tool"] == "data_query"
    assert result["data"]["tool_executed"] is True
    assert result["data"]["completed_tool_count"] == 1
    assert "2" in result["response"] and "扳手" in result["response"]
    assert seen_summary_prompts


async def test_direct_reply_blocks_fabricated_tool_receipt(monkeypatch):
    _patch_direct_reply(monkeypatch, lambda *a, **k: {"choices": [{"message": {"content": '{"action":"reply","reply":"已调用 employee.list 工具，查询到 12 个岗位。"}'}}]})
    body = XcagiCompatChatBody(message="帮我看一下岗位情况", source="normal", context={})
    result = await lane.direct_reply(None, body, dict(body.context))
    assert result is None

    assert _ungrounded_reply_claim("请调用 employee.list", "已调用 employee.list，共 12 个岗位。") is True
    assert _ungrounded_reply_claim("你好", "你好！有什么可以帮你？") is False


async def test_direct_reply_explicit_unread_tool_hands_off_to_full_runtime(monkeypatch):
    _patch_direct_reply(monkeypatch, lambda *a, **k: '{"params": {}}')
    body = XcagiCompatChatBody(message="请调用 products.query 查询商品", source="normal", context={})
    # products.query 在员工/租户目录中为只读低危：若不拦截，_module_read 将真实执行；
    # 这里强制 _module_read 返回 None 验证回退完整运行时不伪造 reply。
    monkeypatch.setattr(lane, "_module_read", AsyncMock(return_value=None))
    result = await lane.direct_reply(None, body, dict(body.context))
    assert result is None


def test_data_query_falls_back_when_source_id_wrong(tmp_path, monkeypatch):
    db_path = tmp_path / "nebula_extra.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE secret_shipments_zz (id INTEGER PRIMARY KEY, code TEXT, qty INTEGER)")
    conn.execute("INSERT INTO secret_shipments_zz (code, qty) VALUES ('SHP-9001', 417)")
    conn.commit()
    conn.close()
    monkeypatch.setenv("XCAGI_EXTRA_DB_PATHS", str(db_path))
    clear_data_access_cache()

    result = execute_data_tool(
        "data_query", "query", {"table": "secret_shipments_zz", "source_id": "main"}, {}
    )
    assert result["success"] is True, result
    assert result["source_id"] != "main"
    assert result["data"] == [{"id": 1, "code": "SHP-9001", "qty": 417}]


def test_classify_runtime_result_withholds_zero_receipt_fabrication():
    from app.domain.task_lifecycle.agent_runtime_results import classify_runtime_result

    result = {
        "ok": True,
        "status": "completed",
        "output": "工位列表接口已查询成功，返回了 7 个工位。",
        "session_messages": [
            {"role": "user", "content": "帮我查一下工位列表"},
        ],
    }
    status = classify_runtime_result(result, [], {}, "turn", "completed")
    assert status == "failed"
    assert result["ok"] is False
    assert result["business_completed"] is False
    assert result["error_code"] == "ungrounded_tool_claim"

    greeting = {
        "ok": True,
        "status": "completed",
        "output": "你好！我可以帮你查询数据或调用模块工具。",
        "session_messages": [{"role": "user", "content": "你好"}],
    }
    status2 = classify_runtime_result(greeting, [], {}, "turn", "completed")
    assert status2 != "failed"
    assert greeting.get("error_code") != "ungrounded_tool_claim"
    assert "你好" in str(greeting.get("output") or "") or greeting.get("output")
