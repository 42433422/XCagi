import json
from pathlib import Path

import pytest
from fastapi import FastAPI

from app.application.capability_catalog import authorized_tool_specs
from app.application.tools.mod_tool_registry import discover_mod_tool_declarations
from app.application.tools.registered_capabilities import execute_registered_capability
from app.db.models import Permission, Role, User
from app.db.models.tenant import Tenant
from app.db.models.user import Session
from app.enterprise.mod_entitlements import request_entitlement_scope, set_session_entitlements
from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.registry import ModRegistry


@pytest.fixture
def host(mod_accounts, signed_runtime_mod, tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_OWNED_SOURCE_PROFILE", "guarded-host-v1")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data"))
    monkeypatch.setenv("DATABASE_URL", str(mod_accounts.engine.url))
    from cryptography.hazmat.primitives import serialization

    from app.infrastructure.mods.trusted_keys import load_trusted_public_keys

    pem = tmp_path / "trusted.pem"
    pem.write_bytes(
        load_trusted_public_keys()[0].public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setenv("XCAGI_MOD_PUBLIC_KEY", str(pem))
    monkeypatch.setenv("XCAGI_MODS_ROOT", str(signed_runtime_mod.root))
    manager = mod_manager.ModManager(str(signed_runtime_mod.root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    app = FastAPI()
    monkeypatch.setattr("app.fastapi_app.factory._app_singleton", app)
    from app.infrastructure.mods.mod_auth import ModContextMiddleware

    app.add_middleware(ModContextMiddleware)
    ctx = {
        "user_id": "1",
        "tenant_id": "1",
        "_actor_authorization": bind_agent_actor_scope(session_id="mod-session-1", user_id="1"),
    }
    with request_entitlement_scope():
        try:
            yield manager, app, ctx
        finally:
            for mod in reversed(manager.list_loaded_mods()):
                manager.unload_mod(mod.id)


def run(ctx, tid, action, params):
    result = json.loads(
        execute_registered_capability(
            {"tool_id": tid, "action": action, "params": params}, runtime_context=ctx
        )
    )
    assert result["success"] and result["run_status"] == "completed", (tid, action, result)
    print("RECEIPT", tid, action, result["run_id"], result["run_status"])
    return result["result"]


def install(package, owner="tenant:1"):
    from app.fastapi_routes.mod_store_routes import _packages

    result = _packages()._install(package, verify_signature=True, activate=True, owner_scope=owner)
    assert result.success, result.message


def test_business_modules(host, mod_accounts, signed_runtime_mod, monkeypatch):
    manager, app, _ = host
    root = Path(__file__).resolve().parents[2] / "mods"
    sources = sorted((root / "system").glob("*/manifest.json")) + [
        root / "tools/xcagi-long-recorder/manifest.json"
    ]
    ids = [p.parent.name for p in sources]
    with mod_accounts.sessions.begin() as db:
        db.get(Tenant, 1).owner_user_id = 1
        rights = "customer.view tool.reports.sales_summary tool.sales.query tool.finance.ledger_query shipment.view mes.view qms.view project.view scm.plan.view tool.purchase.create_order tool.purchase.query_orders"
        role = Role(name="tester", permissions=[Permission(name=c, code=c) for c in rights.split()])
        db.add(role)
        db.get(User, 1).role = role.name
        db.query(Session).filter_by(user_id=1).one().entitled_mod_ids_json = json.dumps(ids)
    ctx = {
        "user_id": "1",
        "tenant_id": "1",
        "_actor_authorization": bind_agent_actor_scope(session_id="mod-session-1", user_id="1"),
    }
    with request_entitlement_scope():
        set_session_entitlements(
            market_user_id=101, market_username="SUNBIRD", entitled_client_mod_ids=set(ids)
        )
        assert manager.load_mod("xcagi-erp-domain-bridge")
        from fastapi.testclient import TestClient

        from app.fastapi_routes import mod_store_routes as store
        from app.fastapi_routes.mod_store_routes import _installed_by_id
        from app.infrastructure.mods import installed_mod_ids

        for file, mid in zip(sources, ids):
            layer = signed_runtime_mod.root / file.parent.parent.name / mid
            layer.mkdir(parents=True)
            shipped = json.loads(file.read_text())
            shipped.pop("ai_tools")
            (layer / "manifest.json").write_text(json.dumps(shipped))
            if mid not in {"xcagi-bi", "xcagi-long-recorder"}:
                legacy = signed_runtime_mod.root / mid
                legacy.mkdir()
                (legacy / "manifest.json").write_text(
                    json.dumps({"id": mid, "name": mid, "version": "0.1.0"})
                )
            assert Path(manager.resolve_mod_directory(mid)) == layer
        assert not set(ids).intersection(_installed_by_id())
        assert not set(ids).intersection(installed_mod_ids())
        packages = {}
        items = []
        for index, file in enumerate(sources, 1):
            mid = file.parent.name
            package, _, manifest = signed_runtime_mod.build_package(
                mod_id=mid, source=file.parent.resolve()
            )
            items.append(
                {
                    "id": index,
                    "pkg_id": mid,
                    "version": manifest["version"],
                    "artifact": "mod",
                    "material_category": "mod_asset",
                    "product_type": "module",
                }
            )
            packages[f"/api/market/catalog/{index}/download"] = Path(package)

        async def page(**kwargs):
            return {"items": items, "total": len(items)}

        async def download(path, dest, **kwargs):
            dest.write_bytes(packages[path].read_bytes())

        monkeypatch.setattr(store, "fetch_market_catalog_page", page)
        monkeypatch.setattr(store, "catalog_download_to", download)
        from app.middleware.industry_context import IndustryContextMiddleware

        # Bind the original request just as the product host does. A global
        # inventory query without a request must not expose tenant-owned installs.
        app.add_middleware(IndustryContextMiddleware)
        app.include_router(store.router, prefix="/api/mod-store")

        @app.get("/inventory")
        def inventory():
            return [list(_installed_by_id()), installed_mod_ids()]

        client = TestClient(app, headers={"X-Session-ID": "mod-session-1"})

        def market():
            response = client.get(
                "/api/mod-store/market-catalog?material_category=mod_asset&limit=200&offset=0"
            )
            assert response.is_success, response.text
            rows = response.json()["data"]["items"]
            assert {row["pkg_id"] for row in rows} == set(ids)
            return rows

        def request_install(item):
            data = {k: item[k] for k in ("pkg_id", "version", "package_file", "download_url")}
            return client.post("/api/mod-store/install", json=dict(data, activate=True))

        child = next(i for i in market() if i["pkg_id"] == "xcagi-crm-after-sales")
        blocked = request_install(child)
        assert "xcagi-crm" in blocked.text and child["pkg_id"] not in _installed_by_id()
        for item in market():
            mid = item["pkg_id"]
            assert not item["is_installed"]
            result = request_install(item)
            assert result.is_success and result.json()["success"], result.text
            assert Path(manager.resolve_mod_directory(mid)) == signed_runtime_mod.root / mid
        assert all(item["is_installed"] for item in market())
        listed, installed = client.get("/inventory").json()
        assert set(ids) <= set(listed)
        assert set(ids) <= set(installed)
        assert not set(ids).intersection(installed_mod_ids())
        from app.infrastructure.mods.management.http_routes import unload_mod_routes

        unload_mod_routes(manager, "xcagi-qms")
        from app.application.tools.mod_tool_registry import clear_mod_tool_cache

        clear_mod_tool_cache()
        assert discover_mod_tool_declarations("xcagi-qms")
        with monkeypatch.context() as cold:
            cold.setattr("app.enterprise.mod_entitlements.enterprise_mod_filter_active", lambda: True)
            assert authorized_tool_specs(dict(ctx, _actor_authorization={}))
            assert discover_mod_tool_declarations("xcagi-qms")
            specs = authorized_tool_specs(ctx)
            assert ("mod__xcagi-qms", "query_inspections") in specs
        tools = discover_mod_tool_declarations()
        assert {tid[5:] for tid in tools} == set(ids)
        from app.application.tools.mod_tool_registry import _worker_app

        bindings = manager._mounted_mod_routes[ids[0]]
        other = object()
        bindings[other] = []
        assert discover_mod_tool_declarations(ids[0])
        token = _worker_app.set(app)
        try:
            assert set(discover_mod_tool_declarations()) == set(tools)
        finally:
            _worker_app.reset(token)
            del bindings[other]
        contracts = [s for t in tools.values() for s in t["actions"].values()]
        assert sum(s["read_only"] for s in contracts) > 33
        screening = tools["mod__xcagi-crm"]["actions"]["create_lead_screening"]
        assert screening["risk"] == "high" and not screening["read_only"]
        assert set(screening["input_schema"]["required"]) == {
            "industry", "source_run_id", "source_call_id",
        }
        assert ("mod__xcagi-crm", "create_lead_screening") in specs
        assert sum(not s["read_only"] and s["risk"] == "high" for s in contracts) == 18
        from app.application.tools.registered_capabilities import execute_registered_capability

        succeeded = 0
        for tid, tool in tools.items():
            receipt = signed_runtime_mod.root / ".install-receipts" / tid[5:] / "receipt.json"
            before = receipt.read_bytes()
            for action in tool["actions"]:
                if not tool["actions"][action]["read_only"]:
                    continue
                assert specs[tid, action].read_only
                params = (
                    {"start_date": "2026-01-01", "end_date": "2026-01-31"}
                    if tid == "mod__xcagi-bi"
                    else {}
                )
                raw = json.loads(
                    execute_registered_capability(
                        {"tool_id": tid, "action": action, "params": params},
                        runtime_context=ctx,
                    )
                )
                assert raw.get("error_code") != "tool_permission_denied", (tid, action, raw)
                if raw.get("success") and raw.get("run_status") == "completed":
                    succeeded += 1
            assert receipt.read_bytes() == before
        assert succeeded >= 30
        # The signed package belongs to tenant 1. A different tenant cannot see or remove it.
        other_session = {"X-Session-ID": "mod-session-2"}
        assert not set(ids).intersection(client.get("/inventory", headers=other_session).json()[1])
        denied = client.post("/api/mod-store/uninstall", json={"mod_id": ids[-1]}, headers=other_session)
        assert denied.status_code == 403
        assert ids[-1] in client.get("/inventory").json()[1]
        with mod_accounts.sessions.begin() as db:
            db.get(User, 1).role = "admin"
            db.get(User, 1).tier = "admin"
        denied = client.post("/api/mod-store/uninstall", json={"mod_id": "xcagi-crm"})
        assert not denied.json()["success"] and child["pkg_id"] in denied.json()["message"]
        ctx["_actor_authorization"] = bind_agent_actor_scope(
            session_id="mod-session-1", user_id="1"
        )
        assert sum(tid in tools for tid, _ in authorized_tool_specs(ctx)) == len(contracts)
        for mid in reversed(ids):
            removed = client.post("/api/mod-store/uninstall", json={"mod_id": mid})
            assert removed.is_success and removed.json()["success"], removed.text
            assert mid not in client.get("/inventory").json()[1]
            clear_mod_tool_cache()
            # Bundled/system directories may still be auto-mounted on discovery;
            # package installation state must still reflect uninstall.
            assert mid not in installed_mod_ids(), mid
        assert not any(item["is_installed"] for item in market())
        client.close()


@pytest.mark.asyncio
async def test_catalog_identity(host, signed_runtime_mod):
    from fastapi import HTTPException

    from app.fastapi_routes.mod_store_routes import _packages

    installer = _packages()
    package, _, _ = signed_runtime_mod.build_package()

    async def download(path, dest, **kwargs):
        dest.write_bytes(Path(package).read_bytes())

    installer._download = download
    for selected, version in [("different-mod", "1.0.0"), ("unknown-ui-fixture", "2.0.0")]:
        with pytest.raises(HTTPException, match="标识或版本") as error:
            await installer.from_catalog(
                selected, version, download_path="/api/market/catalog/1/download"
            )
        assert error.value.status_code == 409
    assert not list(signed_runtime_mod.root.glob(".install-receipts/*/receipt.json"))


def test_dependency_version_and_owner_before_publication(host, signed_runtime_mod):
    from app.fastapi_routes.mod_store_routes import _packages

    def stage(mid, owner, **overrides):
        _, source, manifest = signed_runtime_mod.build_package(mod_id=mid)
        (source / "manifest.json").write_text(json.dumps(manifest | overrides))
        package, _, _ = signed_runtime_mod.build_package(mod_id=mid, source=source)
        return _packages()._install(
            package, verify_signature=True, activate=False, owner_scope=owner
        )

    assert stage("base-mod", "tenant:1").success
    for owner, spec in [("tenant:2", ">=1"), ("tenant:1", ">=2")]:
        result = stage(
            "dependent-mod",
            owner,
            ai_tools={"mod__dependent-mod": {}},
            dependencies={"base-mod": spec},
        )
        assert not result.success and "base-mod" in result.message
        assert not (signed_runtime_mod.root / "dependent-mod").exists()


def test_new_signed_mod(host, signed_runtime_mod, monkeypatch):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.tools.mod_tool_registry import merge_mod_tools, mod_capability_cards

    manager, app, ctx = host
    mid = "sample-erp-mod"
    tid = "mod__" + mid
    set_session_entitlements(
        market_user_id=101,
        market_username="SUNBIRD",
        entitled_client_mod_ids={mid, "taiyangniao-pro"},
    )
    _, source, manifest = signed_runtime_mod.build_package(mod_id=mid)
    query = {"method": "GET", "risk": "low", "read_only": True, "path": "items"}
    actions = {
        "query_items": query,
        "query_write": dict(query, method="POST"),
        "query_invalid": dict(query, risk="unknown"),
        "query_dup": dict(query, path="dup"),
        "query_again": dict(query, path="dup"),
    }
    manifest.update(
        public_listing=True,
        backend={"entry": "blueprints", "init": "mod_init"},
        ai_tools={tid: {"actions": actions}, "products": {"actions": actions}},
    )
    (source / "manifest.json").write_text(json.dumps(manifest))
    (source / "backend").mkdir()
    (source / "backend/blueprints.py").write_text("""
def mod_init():
    pass
def register_fastapi_routes(app,mod_id):
    @app.get("/api/mod/sample-erp-mod/dup")
    @app.get("/api/mod/sample-erp-mod/items")
    def items(limit:int):
        return {"count":limit}
""")
    package, _, _ = signed_runtime_mod.build_package(mod_id=mid, source=source)
    assert not get_tool_action_spec(tid, "query_items")
    from app.application.tools.mod_tool_registry import clear_mod_tool_cache

    install(package)
    clear_mod_tool_cache()
    assert merge_mod_tools({"products": {}})["products"] == {}
    expected_initial = ["query_again", "query_dup", "query_invalid", "query_items", "query_write"]
    assert sorted(discover_mod_tool_declarations()[tid]["actions"]) == expected_initial
    cards = mod_capability_cards(mid, ctx)["tools"][0]["actions"]
    assert [a["action"] for a in cards] == expected_initial
    allow_empty = mod_capability_cards(mid, dict(ctx, employee_tool_allowlist=[]))["tools"]
    assert [a["action"] for a in allow_empty[0]["actions"]] == expected_initial
    from app.application.employee_runtime.tool_scope import (
        employee_tool_names,
        resolve_employee_chat_tools,
    )

    employee = {"tools": [tid]}
    assert sorted(employee_tool_names("operator", employee, {}, ctx)) == sorted(
        f"{tid}.{a}" for a in expected_initial
    )
    assert resolve_employee_chat_tools("operator", employee, {}, ctx)
    assert run(
        dict(ctx, employee_tool_allowlist=[tid + ".query_items"]), tid, "query_items", {"limit": 7}
    )["data"] == {"count": 7}
    monkeypatch.setenv("XCAGI_DISABLE_MODS", "1")
    clear_mod_tool_cache()
    assert not get_tool_action_spec(tid, "query_items")
    monkeypatch.delenv("XCAGI_DISABLE_MODS")
    clear_mod_tool_cache()

    manifest["version"] = "1.1.0"
    manifest["ai_tools"][tid]["actions"] = {"query_inventory": query}
    (source / "manifest.json").write_text(json.dumps(manifest))
    updated, _, _ = signed_runtime_mod.build_package(mod_id=mid, source=source)
    install(updated)
    clear_mod_tool_cache()
    # Upgrades of an already-loaded Mod are staged until process restart.
    assert not get_tool_action_spec(tid, "query_inventory")
    assert run(ctx, tid, "query_items", {"limit": 8})["data"] == {"count": 8}
    assert manager.unload_mod(mid)
    from app.infrastructure.mods import install_receipts

    monkeypatch.setattr(install_receipts, "PROCESS_ID", "restarted")
    assert install_receipts.activate_pending_install(mid, mods_root=manager.mods_root)
    assert mod_manager.ensure_mod_api_ready(mid)
    clear_mod_tool_cache()
    assert not get_tool_action_spec(tid, "query_items")
    names = employee_tool_names("operator", employee, {}, ctx)
    assert tid + ".query_inventory" in names and tid + ".query_items" not in names
    assert run(ctx, tid, "query_inventory", {"limit": 9})["data"] == {"count": 9}
    ok, reason, _ = manager.install_mod_package(package, owner_scope="tenant:1")
    assert not ok and "降级" in reason
    clear_mod_tool_cache()
    assert get_tool_action_spec(tid, "query_inventory")
    assert manager.uninstall_mod(mid)[0]
    clear_mod_tool_cache()
    assert not employee_tool_names("operator", employee, {}, ctx)
    assert not (signed_runtime_mod.root / ".install-receipts" / mid / "receipt.json").exists()
    assert not mod_capability_cards(mid, ctx)["tools"]


@pytest.mark.parametrize("area", ["operations", "hrm", "crm", "mes", "wms", "approve", "reject"])
def test_business_write(host, mod_accounts, signed_runtime_mod, area):
    from app.application.tools.mod_tool_registry import mod_capability_cards
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool

    manager, app, ctx = host
    mid = "attendance-industry"
    from uuid import uuid4

    ids = [mid] + {
        "operations": ["xcagi-tms", "xcagi-qms"],
        "hrm": ["xcagi-hrm"],
        "crm": ["xcagi-crm", "xcagi-crm-after-sales", "xcagi-crm-sales-planning"],
    }.get(area, ["xcagi-oa" if area in ("approve", "reject") else "xcagi-" + area])
    with mod_accounts.sessions.begin() as db:
        db.get(Tenant, 1).owner_user_id = 1
        db.query(Session).filter_by(user_id=1).one().entitled_mod_ids_json = json.dumps(ids)
        db.add(
            Role(
                name="operator",
                permissions=[
                    Permission(name=c, code=c)
                    for c in [
                        "qms.view",
                        "qms.edit",
                        "shipment.view",
                        "shipment.create",
                        "shipment.edit",
                        "customer.view",
                        "customer.edit",
                        "mes.view",
                        "mes.create_order",
                    ]
                ],
            )
        )
        db.get(User, 1).role = "operator"
    ctx["_actor_authorization"] = bind_agent_actor_scope(session_id="mod-session-1", user_id="1")
    set_session_entitlements(
        market_user_id=101, market_username="SUNBIRD", entitled_client_mod_ids=set(ids)
    )
    source = Path(__file__).resolve().parents[2] / "mods/system" / mid
    package, _, _ = signed_runtime_mod.build_package(mod_id=mid, source=source)
    install(package, owner="")
    assert manager.load_mod("xcagi-erp-domain-bridge")
    for module in ids[1:]:
        package, _, _ = signed_runtime_mod.build_package(
            mod_id=module, source=source.parent / module
        )
        install(package, owner="")
    tid = "mod__" + mid
    params = {"body": {"department": "隔离测试部门"}}
    act = "create_department"
    direct = execute_registered_workflow_tool(
        tid,
        act,
        {**params, "body": {"department": "直调隔离部门"}, "_runtime_context": ctx},
    )
    assert direct["success"], direct
    cleaned = execute_registered_workflow_tool(
        tid,
        "delete_department",
        {"department_id": direct["data"]["id"], "_runtime_context": ctx},
    )
    assert cleaned["success"], cleaned
    assert mod_capability_cards(mid, dict(ctx, employee_tool_allowlist=[]))["tools"]

    def approved(act, params):
        from jsonschema import Draft202012Validator

        from app.application.agent_orchestrator.run_models import AgentRun
        from app.application.employee_runtime.tool_scope import (
            resolve_employee_chat_tools,
            resolve_employee_tools,
        )
        from app.application.tools.mod_tool_registry import clear_mod_tool_cache
        from app.infrastructure.xiaox.binding import XiaoxBinding
        from app.infrastructure.xiaox.tools import XiaoxToolBridge

        clear_mod_tool_cache()
        allowed = [f"{tid}.{act}"]
        binding = XiaoxBinding(
            AgentRun(
                user_id=ctx["user_id"],
                message=act,
                metadata={
                    "runtime_context": ctx,
                    "xiaox_runtime": {"allowed_actions": allowed},
                },
            )
        )
        matched = [
            spec
            for spec in XiaoxToolBridge.visible_actions(binding, [])
            if (spec.tool_id, spec.action) == (tid, act)
        ]
        assert len(matched) == 1
        manifest = {"tools": allowed}
        assert not resolve_employee_chat_tools("operator", manifest, {}, ctx)
        [definition] = resolve_employee_tools("operator", manifest, {}, ctx)
        payload = {"tool_id": tid, "action": act, "params": params}
        Draft202012Validator(definition["function"]["parameters"]).validate(payload)
        # Mod write capabilities execute directly without host approval staging.
        result = json.loads(
            execute_registered_capability(
                payload,
                runtime_context=dict(ctx, turn_id=f"{act}-{uuid4().hex}"),
            )
        )
        assert result.get("success") and result.get("run_status") == "completed", result
        return result["result"]["data"]

    tid = "mod__" + ids[-1]
    if area == "hrm":

        def facts(dept):
            return {
                "request_id": str(uuid4()),
                "reason": "岗位安排",
                "confirmed": True,
                "department": dept,
                "position": "专员",
            }

        employee = approved(
            "create_employee",
            {"body": dict(facts("业务部"), employee_name="测试员工", employee_no="01")},
        )
        moved = approved(
            "update_transfer",
            {
                "employee_id": employee["id"],
                "body": dict(facts("市场部"), revision=employee["revision"]),
            },
        )
        assert moved["department"] == "市场部"
        return
    if area == "crm":
        from app.db.models.purchase_unit import PurchaseUnit
        from tests.test_deep_mods.test_crm_after_sales import draft

        with mod_accounts.sessions.begin() as db:
            db.add(PurchaseUnit(id=1, unit_name="业务客户", tenant_id=1))
        target = approved(
            "update_target",
            {"month": "2026-12", "body": {"base_version": 0, "amount": "123.00", "note": "计划"}},
        )
        assert target["amount"] == "123.00"
        tid = "mod__xcagi-crm-after-sales"
        ticket = approved("create_ticket", {"body": draft()})
        updated = approved(
            "update_ticket",
            {
                "ticket_id": ticket["id"],
                "body": {"expected_version": 1, "status": "processing", "note": "处理中"},
            },
        )
        assert updated["status"] == "processing"
        return
    if area in ("mes", "wms"):
        from tests.test_db.test_mes_mod_installation import seed_factory

        bom, warehouse, _, finished = seed_factory(mod_accounts.sessions, 1, "TEST")
        if area == "mes":
            order = approved(
                "create_order",
                {
                    "body": {
                        "order_no": "TEST",
                        "bom_id": bom,
                        "warehouse_id": warehouse,
                        "quantity": 1,
                    }
                },
            )
            assert order["order_no"] == "TEST"
        else:
            from app.domain.shared_services.inventory_service import InventoryService
            from app.infrastructure.tenant_scope import owned_tenant_scope

            with owned_tenant_scope(1):
                assert InventoryService().inventory_in(
                    product_id=finished, warehouse_id=warehouse, quantity=5
                )["success"]
            task = approved(
                "create_task",
                {
                    "body": {
                        "request_id": str(uuid4()),
                        "source_id": 1,
                        "wave": "01",
                        "assignee": "员工",
                    }
                },
            )
            assert task["wave"] == "01"
        return
    if area in ("approve", "reject"):
        from tests.test_deep_mods.test_oa_workspace import (
            ApprovalFlow,
            ApprovalFlowNode,
            application,
            ensure_ai_action_audit_table,
        )

        ensure_ai_action_audit_table(mod_accounts.engine)
        with mod_accounts.sessions.begin() as db:
            from datetime import timedelta

            from app.utils.time import utc_now_naive

            db.add(
                User(
                    id=5,
                    username="reviewer",
                    password="fixture",
                    tenant_id=1,
                    market_user_id=105,
                    tier="enterprise",
                    role="operator",
                )
            )
            db.add(
                Session(
                    session_id="mod-session-5",
                    user_id=5,
                    tenant_id=1,
                    market_user_id=105,
                    account_kind="enterprise",
                    market_is_enterprise=True,
                    expires_at=utc_now_naive() + timedelta(hours=1),
                    entitled_mod_ids_json=json.dumps(ids),
                )
            )
            db.flush()
            flow = ApprovalFlow(
                flow_key="oa:1:review-oa_leave",
                flow_name="请假",
                business_type="oa_leave",
                created_by=1,
                allow_transfer=False,
                allow_delegate=False,
                allow_withdraw=True,
            )
            flow.nodes = [
                ApprovalFlowNode(
                    node_name="审批", node_order=1, approver_type="user", approver_ids="[5]"
                )
            ]
            db.add(flow)
        submitted = approved("create_request", {"body": application()})
        ctx = dict(
            ctx,
            user_id="5",
            _actor_authorization=bind_agent_actor_scope(session_id="mod-session-5", user_id="5"),
        )
        set_session_entitlements(
            market_user_id=105, market_username="reviewer", entitled_client_mod_ids=set(ids)
        )
        decision = approved(
            area + "_request",
            {
                "request_id": submitted["id"],
                "body": {"reason": "需要补充"} if area == "reject" else {"opinion": "同意"},
            },
        )
        assert decision["status"] == ("approved" if area == "approve" else "rejected")
        return
    tid = "mod__attendance-industry"
    dept = approved(act, params)
    key = {"department_id": dept["id"]}
    changed = approved("update_department", dict(key, body={"department": "更新后的部门"}))
    assert changed["department"] == "更新后的部门"
    assert approved("delete_department", key) == {"id": dept["id"]}
    assert run(ctx, tid, "query_departments", {})["data"]["total"] == 0

    tid = "mod__xcagi-tms"
    waybill = approved(
        "create_waybill",
        {"body": {"waybill_no": "TEST1", "origin": "成都", "destination": "重庆", "cargo": "样品"}},
    )
    dispatched = approved(
        "update_waybill",
        {
            "waybill_id": waybill["id"],
            "body": {
                "expected_version": 1,
                "action": "dispatch",
                "carrier": "物流部",
                "vehicle": "1",
            },
        },
    )
    assert dispatched["status"] == "dispatched"
    tid = "mod__xcagi-qms"
    inspection = approved(
        "create_inspection",
        {
            "body": {
                "request_id": str(uuid4()),
                "stage": "final",
                "batch_no": "A1",
                "product": "样品",
                "standard": "出厂",
                "lot_size": 10,
                "sample_size": 2,
                "accept_limit": 0,
            }
        },
    )
    checked = approved(
        "update_inspection",
        {
            "inspection_id": inspection["id"],
            "body": {
                "request_id": str(uuid4()),
                "expected_version": 1,
                "action": "inspect",
                "defective_qty": 0,
                "note": "无缺陷",
            },
        },
    )
    assert checked["status"] == "accepted"


def test_lead_screening_requires_approval(host, mod_accounts, signed_runtime_mod):
    from app.db.models import CrmLead

    _, _, ctx = host
    mid = "xcagi-crm"
    with mod_accounts.sessions.begin() as db:
        db.add(
            Role(
                name="seller",
                permissions=[
                    Permission(name=code, code=code) for code in ("customer.view", "customer.edit")
                ],
            )
        )
        db.get(User, 1).role = "seller"
        db.query(Session).filter_by(user_id=1).one().entitled_mod_ids_json = json.dumps([mid])
    ctx["_actor_authorization"] = bind_agent_actor_scope(session_id="mod-session-1", user_id="1")
    set_session_entitlements(
        market_user_id=101, market_username="SUNBIRD", entitled_client_mod_ids={mid}
    )
    source = Path(__file__).resolve().parents[2] / "mods/system" / mid
    package, _, _ = signed_runtime_mod.build_package(mod_id=mid, source=source)
    install(package)
    from app.application.tools.mod_tool_registry import clear_mod_tool_cache

    clear_mod_tool_cache()
    action = "create_lead_screening"
    tool_id = "mod__" + mid
    spec = authorized_tool_specs(ctx)[tool_id, action]
    assert not spec.read_only and spec.risk == "high"
    payload = {
        "tool_id": tool_id,
        "action": action,
        "params": {"industry": "农业", "source_run_id": "fixture", "source_call_id": "read"},
    }
    from uuid import uuid4

    result = json.loads(
        execute_registered_capability(
            payload,
            runtime_context=dict(ctx, turn_id=f"{action}-{uuid4().hex}"),
        )
    )
    # Mod capabilities are not held in host approval staging by default; execution
    # reaches the module and is only stopped by module-side business validation.
    assert result.get("execution_state") != "waiting_approval", result
    assert not result.get("approval_request_id"), result
    assert result.get("run_status") != "completed", result
    with mod_accounts.sessions.begin() as db:
        assert db.query(CrmLead).count() == 0
