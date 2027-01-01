"""Actual release-owned manifests + original sealed SQL actor; no dispatch."""

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

ROLE_IDS = {
    "ecosystem-partner-onboard-officer",
    "top-architect",
    "test-qa-runner",
    "deploy-release-officer",
    "site-content-editor",
}


@pytest.fixture(autouse=True)
def company_artifact(tmp_path, monkeypatch, request):
    from app import node_role

    (tmp_path / ".build-identity.json").write_text('{"host_role":"company_platform"}')
    monkeypatch.setattr(node_role, "__file__", str(tmp_path / "app/node_role.py"))
    node_role._company_platform_release.cache_clear()
    request.addfinalizer(node_role._company_platform_release.cache_clear)


def _owner(trusted_actor, monkeypatch, tenant=7, market_id=41):
    from app.application.agent_orchestrator.runtime_context import request_runtime_context
    from app.db.models.user import Session

    x = trusted_actor(tenant_id=tenant, role="admin", tier="admin")
    with x.factory.begin() as db:
        row = db.get(Session, x.session_row_id)
        row.tenant_id, row.account_kind, row.market_is_admin, row.market_user_id = (
            tenant,
            "admin",
            True,
            market_id,
        )
    return x, request_runtime_context(x.request)


def test_company_owner_projection_and_native_registry(trusted_actor, monkeypatch):
    from app.application.admin_control.duty_dispatch import platform_employee_actor
    from app.application.capability_catalog import available_employees
    from app.mod_sdk.employee_directory import (
        build_employee_directory,
        company_duty_directory,
        employee_directory_admin,
        visible_employee_directory,
    )
    from app.node_role import company_platform_host

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    owner, context = _owner(trusted_actor, monkeypatch)
    assert company_platform_host()
    assert platform_employee_actor(context, interactive=True)
    assert not ROLE_IDS.intersection(
        r["pack_id"] for r in build_employee_directory(include_admin=True)
    )
    actual = company_duty_directory(context)
    assert actual.keys() >= ROLE_IDS, sorted(actual)
    assert all(actual[i][1]["source"] == "company_duty_builtin" for i in ROLE_IDS)
    uid = owner.user_id
    with owner.factory() as db:
        from app.db.models.user import User

        assert employee_directory_admin(owner.request, db.get(User, uid))
    visible = {
        r["pack_id"]: r for r in visible_employee_directory(owner.request, include_admin=True)
    }
    assert visible.keys() >= ROLE_IDS, sorted(visible)
    rows = {
        r["employee_id"]: r for r in available_employees(context, include_execution_facts=False)
    }
    assert rows.keys() >= ROLE_IDS, sorted(rows)
    for eid in ROLE_IDS:
        assert rows[eid]["source"] == "company_duty_builtin"
        assert rows[eid]["runtime_ok"] is True
        assert rows[eid]["management_employee"] is True
    assert (
        "prepare_cooperation_proposal"
        in rows["ecosystem-partner-onboard-officer"]["employee_input_schema"]["properties"][
            "action"
        ]["enum"]
    )


@pytest.mark.parametrize(
    "kind",
    [
        "ordinary",
        "other_tenant",
        "wrong_owner",
        "inactive",
        "revoked",
        "missing_pack",
        "not_company",
    ],
)
def test_no_company_visibility_for_invalid_scope(trusted_actor, monkeypatch, kind):
    from app import node_role
    from app.application.agent_orchestrator.runtime_context import request_runtime_context
    from app.application.capability_catalog import available_employees
    from app.application.employee_runtime import loader
    from app.db.models.user import Session
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError
    from app.mod_sdk.employee_directory import company_duty_directory, visible_employee_directory

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    if kind == "ordinary":
        actor = trusted_actor(
            tenant_id=7, role="user", permissions=["tool.employee.list", "tool.employee.execute"]
        )
        context = actor.context
    else:
        actor, context = _owner(
            trusted_actor,
            monkeypatch,
            tenant=8 if kind == "other_tenant" else 7,
            market_id=42 if kind == "wrong_owner" else 41,
        )
    if kind in {"inactive", "revoked"}:
        with actor.factory.begin() as db:
            row = db.get(Session, actor.session_row_id)
            if kind == "inactive":
                row.user.is_active = False
            else:
                row.market_is_admin = False
    if kind == "not_company":
        monkeypatch.setattr(node_role, "_company_platform_release", lambda: False)
    if kind == "missing_pack":
        original = loader.company_duty_pack
        monkeypatch.setattr(
            loader,
            "company_duty_pack",
            lambda p, c: None if p == "ecosystem-partner-onboard-officer" else original(p, c),
        )
        assert "ecosystem-partner-onboard-officer" not in company_duty_directory(context)
        assert "ecosystem-partner-onboard-officer" not in {
            r["employee_id"] for r in available_employees(context, include_execution_facts=False)
        }
        return
    assert not ROLE_IDS.intersection(company_duty_directory(context))
    try:
        rows = available_employees(context, include_execution_facts=False)
        assert not ROLE_IDS.intersection(r["employee_id"] for r in rows)
    except AgentModAuthorizationError:
        assert kind in {"inactive", "revoked"}
    if kind not in {"inactive", "revoked"}:
        visible = visible_employee_directory(actor.request, include_admin=True)
        assert not ROLE_IDS.intersection(r["pack_id"] for r in visible)


def test_original_directory_http_owner_and_ordinary(trusted_actor, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.fastapi_routes.platform_shell_routes import router

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    owner, _ = _owner(trusted_actor, monkeypatch)
    ordinary = trusted_actor(tenant_id=7, role="user", permissions=["tool.employee.list"])
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = "/api/platform-shell/employee-directory"
    assert client.get(url).status_code == 401
    r = client.get(url, headers=owner.headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["scope"] == "platform"
    assert {row["pack_id"] for row in data["employees"]} >= ROLE_IDS
    r = client.get(url, headers=ordinary.headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["scope"] == "tenant"
    assert not ROLE_IDS.intersection(row["pack_id"] for row in data["employees"])


def test_default_intake_route_uses_active_skill_owner():
    from pathlib import Path
    from runpy import run_path

    from app.mod_sdk import duty_roster as roster

    root = Path(__file__).resolve().parents[2] / "mods_admin/_employees/intake-dispatcher"
    run = run_path(str(root / "backend/employees/intake_dispatcher.py"))["run"]
    rows = [{"id": key, "text": "核对虚构库存"} for key in ("r1", "r2")]
    result = run({"requests": rows, "burn_in_read_only": True}, {})
    assert result["duplicate_count"] == 1 and result["side_effects"] == []
    route, = result["routing_plan"]
    owner = roster.load_duty_roster_document()["management_skill_owners"][route["management_skill_id"]]
    assert route["proposed_owner"] == owner in roster.all_planned_duty_employee_ids() - roster.retired_duty_employee_ids()
