"""非 direct_python（agent 型）已安装员工包必须出现在已授权员工发现结果中的回归测试。"""

from __future__ import annotations

import copy
import json

import pytest

from app.application import capability_catalog
from app.domain.shared_services.tools_workflow_workspace import _registered_router_employee
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

PERMS = ["employee.list", "employee.execute"]


@pytest.fixture
def agent_and_direct_packs(tmp_path, monkeypatch):
    from app.application.employee_runtime import loader

    root = tmp_path / "mods" / "_employees"
    rows = [
        {"pack_id": "xc-smart-accountant", "label": "XC智能会计", "description": "会计凭证与税务问答员工", "runtime_ok": True, "handlers": ["agent"]},
        {"pack_id": "csv-full-read-employee", "label": "CSV 全量读取员", "description": "CSV 读取", "runtime_ok": True, "handlers": ["direct_python"]},
        {"pack_id": "untrusted-direct", "label": "不可信直跑", "description": "未过直跑信任校验", "runtime_ok": True, "handlers": ["direct_python"]},
        {"pack_id": "denied-by-tenant", "label": "未授权会计", "description": "租户授权外员工", "runtime_ok": True, "handlers": ["agent"]},
        {"pack_id": "disabled-pack", "label": "停用员工", "description": "已停用", "runtime_ok": True, "enabled": False, "handlers": ["agent"]},
    ]
    paths = {}
    for row in rows:
        pdir = root / row["pack_id"]
        pdir.mkdir(parents=True)
        (pdir / "manifest.json").write_text(
            json.dumps({"id": row["pack_id"], "name": row["label"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        paths[row["pack_id"]] = pdir

    monkeypatch.setattr(loader, "resolve_pack_dir", lambda pid: paths.get(pid))
    monkeypatch.setattr(
        loader, "pack_has_direct_python_runtime", lambda path: path.name != "xc-smart-accountant" and path.name != "denied-by-tenant"
    )
    monkeypatch.setattr(
        loader,
        "verify_direct_python_pack_trust",
        lambda path, *, context: (context is None and path.name != "untrusted-direct", "fixture"),
    )
    monkeypatch.setattr(
        "app.mod_sdk.employee_directory.build_employee_directory",
        lambda **kwargs: copy.deepcopy(rows),
    )
    monkeypatch.setattr(
        "app.application.employee_runtime.tool_scope.host_employee_denial",
        lambda ids, _payload, _ctx: {"error_code": "forbidden"} if "denied-by-tenant" in ids else None,
    )
    monkeypatch.setattr(
        capability_catalog, "_employee_execution_facts",
        lambda _ctx, ids: {i: {"capacity": {"status": "unknown"}} for i in ids},
    )
    return paths


def test_agent_handler_employee_appears_in_catalog_and_list(agent_and_direct_packs, trusted_actor):
    actor = trusted_actor(permissions=list(PERMS))
    rows = capability_catalog.available_employees(actor.context)
    ids = [r["employee_id"] for r in rows]
    assert "xc-smart-accountant" in ids, ids
    assert "csv-full-read-employee" in ids, ids
    assert "untrusted-direct" not in ids, "direct_python 包仍须通过直跑信任校验"
    assert "denied-by-tenant" not in ids, "租户/宿主授权拒绝的员工仍须隐藏"
    assert "disabled-pack" not in ids

    listed = _registered_router_employee("list", {}, actor.context, "standard", "")
    assert listed["success"] is True
    assert "xc-smart-accountant" in {r["employee_id"] for r in listed["data"]}


def test_employee_catalog_still_requires_live_permissions(agent_and_direct_packs, trusted_actor):
    actor = trusted_actor(permissions=[])
    assert capability_catalog.available_employees(actor.context) == []


def test_rank_available_employees_matches_accountant_name(agent_and_direct_packs):
    rows = [{"employee_id": "xc-smart-accountant", "label": "XC智能会计", "description": "会计与税务问答"}]
    assert capability_catalog.rank_available_employees("XC智能会计", rows)[0]["employee_id"] == "xc-smart-accountant"
    assert capability_catalog.rank_available_employees("会计", rows)[0]["employee_id"] == "xc-smart-accountant"
    rows[0]["department"] = "财务部"
    assert capability_catalog.rank_available_employees("财务部", rows) == rows


def test_model_employee_search_and_assignment_recheck_live_roster(
    agent_and_direct_packs, trusted_actor, monkeypatch, tmp_path
):
    from tests.test_application.test_xiaox_tools import _make_bridge, binding_error

    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="write", customer_names=(), extra_permissions=PERMS
    )
    call, token = setup.bridge.invoke, setup.grant.mcp_token
    query = {"employees_only": True, "limit": 1}
    first = call(token, "capability_search", query)
    assert first["capabilities"] == first["desktop_navigation"] == []
    assert first["employee_total"] == 2 and first["employee_next_offset"] == 1
    second = call(token, "capability_search", {**query, "offset": first["employee_next_offset"]})
    assert second["employee_next_offset"] is None
    reader, lead = (page["employees"][0]["employee_id"] for page in (first, second))
    assert (reader, lead) == ("csv-full-read-employee", "xc-smart-accountant")
    spec = first["employee_execution_contract"]
    assert spec["schema_digest"] == second["employee_execution_contract"]["schema_digest"]
    assert "input.assignments" in first["next_step"]
    assert "当前返回名单没有通用批次根候选" in first["next_step"]
    assert "当前返回名单中的通用批次根候选" in second["next_step"]
    assert lead in second["next_step"] and reader not in second["next_step"]
    assert "untrusted-direct" not in first["next_step"]
    assert "denied-by-tenant" not in first["next_step"]
    assert "depends_on=[]" in spec["description"]
    described = call(token, "capability_describe", {"tool_id": "employee", "action": "execute"})["capability"]
    assert spec["description"] == described["description"]
    assert spec["schema_digest"] == described["schema_digest"]
    rows = [
        {"task_id": "tax", "employee_id": lead, "objective": "查核税率"},
        {"task_id": "read", "employee_id": reader, "objective": "核对数据"},
    ]
    params = {"employee_id": lead, "task": "汇总", "input": {"assignments": rows}}
    source = agent_and_direct_packs.pop(reader)
    with binding_error("permission_denied"):
        call(token, "execute_action", {"tool_id": "employee", "action": "execute", "params": params})
    assert not setup.store.get(setup.run.run_id).metadata.get("calls")
    agent_and_direct_packs[reader] = source
    dispatched = []
    monkeypatch.setattr(setup.bridge.orchestrator, "execute_dispatched_run", dispatched.append)
    call(token, "execute_action", {"tool_id": "employee", "action": "execute", "params": params})
    (saved,) = setup.store.get(setup.run.run_id).metadata["calls"].values()
    child = setup.store.repository.get(saved["child_run_id"])
    assert child.metadata["plan"]["nodes"][0]["params"] == params
    assert child.metadata["runtime_context"]["parent_run_id"] == setup.run.run_id

@pytest.mark.parametrize("specialized", ["word-full-read-employee", "pdf-full-read-employee", "ppt-full-read-employee"])
def test_specialized_office_employee_never_batch_root(
    specialized, agent_and_direct_packs, trusted_actor, monkeypatch, tmp_path
):
    from app.infrastructure.xiaox.tools import _assignment_root_hint, _scoped_office_assignment_root
    from tests.test_application.test_xiaox_tools import _make_bridge

    assert _scoped_office_assignment_root(specialized)
    assert _scoped_office_assignment_root(specialized.replace("-", "_"))
    assert specialized not in _assignment_root_hint([{"employee_id": specialized}])
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="write", customer_names=(), extra_permissions=PERMS
    )
    capability = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_describe", {"tool_id": "employee", "action": "execute"}
    )["capability"]
    denied = setup.bridge.invoke(
        setup.grant.mcp_token, "execute_action",
        {"tool_id": "employee", "action": "execute", "schema_digest": capability["schema_digest"],
         "params": {"employee_id": specialized, "task": "synthetic",
                    "input": {"assignments": [{"task_id": "one", "employee_id": "xc-smart-accountant", "objective": "synthetic"}]}}},
    )
    assert denied["status"] == "not_started"
    assert denied["error_code"] == "employee_assignment_scope_denied"
    assert not setup.store.get(setup.run.run_id).metadata.get("calls")


def test_read_only_staff_discovery_never_dispatches_sample_export(agent_and_direct_packs, trusted_actor, monkeypatch, tmp_path):
    from tests.test_application.test_xiaox_tools import _make_bridge

    setup = _make_bridge(trusted_actor, monkeypatch, tmp_path, kind="write", customer_names=(),
                         extra_permissions=[*PERMS, "tool.excel_analysis.export"])
    parent = setup.store.repository.get(setup.run.run_id)
    parent.metadata["runtime_context"]["_runtime_execution_mode"] = "plan"
    setup.store.repository.save(parent)
    call, token = setup.bridge.invoke, setup.grant.mcp_token
    found = call(token, "capability_search", {"employees_only": True})
    assert found["employee_total"] == 2 and "employee_execution_contract" not in found
    assert "不派工" in found["next_step"]
    export = {"tool_id": "excel_analysis", "action": "export"}
    spec = call(token, "capability_describe", export)["capability"]
    denied = call(token, "execute_action", {**export, "schema_digest": spec["schema_digest"],
                  "params": {"file_path": "示例.xlsx", "rows": [{"品名": "示例", "数量": 1}]}})
    assert denied["error_code"] == "execution_mode_plan_blocked"
    assert setup.store.get(parent.run_id).metadata["calls"] == {}


@pytest.mark.parametrize("grants", [[], ["employee.list"]])
def test_unknown_staff_count_without_live_grants(trusted_actor, monkeypatch, tmp_path, grants):
    from tests.test_application.test_xiaox_tools import _make_bridge

    setup = _make_bridge(trusted_actor, monkeypatch, tmp_path, kind="read", customer_names=(), extra_permissions=grants)
    reply = setup.bridge.invoke(setup.grant.mcp_token, "capability_search", {"employees_only": True})
    assert reply["success"] is False and reply["employee_total"] is None
    assert reply["employees"] == [] and "employee_execution_contract" not in reply
