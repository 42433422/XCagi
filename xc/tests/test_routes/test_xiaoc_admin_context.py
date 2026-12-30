from datetime import timedelta
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.domain.shared_services.user_memory_service as memory_module
from app.application import desktop_admin_gate, persona_style_inject
from app.application.user_memory import projections
from app.db.models import User
from app.db.models.user import Session as UserSession
from app.fastapi_routes import xiaoc_admin_context as bridge
from app.utils.time import utc_now_naive
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def setup_bridge(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    User.__table__.create(engine)
    UserSession.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as db:
        for local, market, tenant in [(7, 42, 11), (8, 43, 12)]:
            db.add(
                User(
                    id=local,
                    username=f"user{local}",
                    password="",
                    tier="admin",
                    tenant_id=tenant,
                    market_user_id=market,
                )
            )
            db.add(
                UserSession(
                    session_id=str(local),
                    user_id=local,
                    expires_at=utc_now_naive() + timedelta(days=1),
                    account_kind="admin",
                    market_user_id=market,
                    market_is_admin=True,
                    tenant_id=tenant,
                )
            )
    monkeypatch.setattr(bridge, "HostSessionLocal", sessions)
    monkeypatch.setattr(desktop_admin_gate, "is_desktop_runtime", lambda: False)
    monkeypatch.setenv("XIAOC_ADMIN_CONTEXT_TOKEN", "test-bridge-key")
    monkeypatch.setattr(memory_module, "MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(memory_module, "JSON_MEMORY_PATH", str(tmp_path / "memories.json"))
    memory_module.reset_user_memory_service()
    monkeypatch.setattr(projections, "_write_current_projection", lambda *args: {})
    from app.application import user_memory_vector_app_service as vector_memory

    index = Mock()
    index.query.return_value = []
    rag = vector_memory.UserMemoryRagApplicationService(
        vector_store=index, embedder=vector_memory.HashEmbedder()
    )
    monkeypatch.setattr(vector_memory, "get_user_memory_rag_app_service", lambda: rag)
    style = Mock(return_value="偏好短句")
    monkeypatch.setattr(persona_style_inject, "persona_style_for_user", style)
    app = FastAPI()
    app.include_router(bridge.router)
    with TestClient(app) as client:
        yield client, sessions, index, style
    memory_module.reset_user_memory_service()
    engine.dispose()


def _call(client, operation, *, market=42, token="test-bridge-key", **fields):
    return client.post(
        "/api/internal/xiaoc-admin/context",
        headers={"X-Internal-Api-Key": token},
        json={"market_user_id": market, "operation": operation, **fields},
    )


def test_management_memory_uses_authoritative_records_and_local_owner(setup_bridge):
    client, _, index, style = setup_bridge
    assert _call(client, "list", token="wrong").status_code == 403
    assert _call(client, "list", market=7).status_code == 403

    record = _call(
        client, "save", memory={"key": "交付", "statement": "交付验收前不要承诺发货日期"}
    ).json()["memory"]
    assert record["source"] == "settings_ui"
    assert _call(client, "list", market=43).json()["memories"] == []
    assert _call(client, "delete", market=43, memory_id=record["memory_id"]).status_code == 404
    _, owner = bridge._owner(42)
    index.query.return_value = [
        {
            "content": "索引文本不是证据",
            "score": 1.0,
            "metadata": {
                "source_memory_id": record["memory_id"],
                "source_revision": record["revision"],
                "source_owner_id": owner,
            },
        }
    ]
    recalled = _call(client, "recall", query="交付").json()
    assert recalled == {"style": "偏好短句", "statements": [record["statement"]]}
    index.query.assert_called_once()
    assert index.query.call_args.kwargs["index_id"] == owner
    style.assert_called_once_with(7)
    corrected = _call(
        client,
        "correct",
        memory_id=record["memory_id"],
        memory={"key": "交付", "statement": "交付验收前先确认测试报告"},
    ).json()["memory"]
    assert corrected["revision"] > record["revision"]
    assert _call(client, "recall", query="交付").json()["statements"] == [corrected["statement"]]
    index.query.side_effect = OSError("projection offline")
    assert _call(client, "recall", query="交付").json()["statements"] == [corrected["statement"]]
    assert _call(client, "delete", memory_id=record["memory_id"]).json() == {"success": True}
    assert _call(client, "recall", query="交付").json()["statements"] == []


@pytest.mark.parametrize(
    ("attrs", "status"),
    [
        ({"market_is_admin": False}, 403),
        ({"impersonating_market_user_id": 43}, 403),
        ({"expires_at": utc_now_naive() - timedelta(seconds=1)}, 403),
        ({"tenant_id": 12}, 403),
    ],
)
def test_bridge_rejects_invalid_market_session_bindings(setup_bridge, attrs, status):
    client, sessions, _, style = setup_bridge
    with sessions.begin() as db:
        row = db.query(UserSession).filter_by(session_id="7").one()
        for key, value in attrs.items():
            setattr(row, key, value)
    assert _call(client, "recall", query="交付").status_code == status
    style.assert_not_called()


def test_two_market_actors_cannot_reuse_one_local_persona(setup_bridge):
    client, sessions, _, style = setup_bridge
    with sessions.begin() as db:
        db.add(
            UserSession(
                session_id="other-admin",
                user_id=7,
                market_user_id=99,
                tenant_id=11,
                market_is_admin=True,
                account_kind="admin",
                expires_at=utc_now_naive() + timedelta(days=1),
            )
        )
    assert _call(client, "recall", market=42).status_code == 403
    assert _call(client, "recall", market=99).status_code == 403
    style.assert_not_called()


def test_legacy_session_rebinding_never_reuses_local_persona(setup_bridge):
    client, sessions, _, style = setup_bridge
    with sessions.begin() as db:
        db.get(User, 7).market_user_id = None

    record = _call(
        client, "save", memory={"key": "交付", "statement": "账号42的私有交付记录"}
    ).json()["memory"]
    original_context = _call(client, "recall", query="交付").json()
    assert original_context["statements"] == [record["statement"]]
    with sessions.begin() as db:
        db.query(UserSession).filter_by(session_id="7").one().expires_at = (
            utc_now_naive() - timedelta(seconds=1)
        )
        db.add(
            UserSession(
                session_id="replacement-admin",
                user_id=7,
                market_user_id=99,
                tenant_id=11,
                market_is_admin=True,
                account_kind="admin",
                expires_at=utc_now_naive() + timedelta(days=1),
            )
        )
    assert _call(client, "recall", market=99, query="交付").json() == {
        "style": "",
        "statements": [],
    }
    assert _call(client, "list", market=99).json()["memories"] == []
    assert _call(client, "delete", market=99, memory_id=record["memory_id"]).status_code == 404
    assert _call(client, "recall", query="交付").status_code == 403
    assert original_context["style"] == ""
    style.assert_not_called()


@pytest.fixture
def capability_bridge(trusted_actor, monkeypatch):
    actor = trusted_actor(permissions=["customer.view"])
    with actor.factory.begin() as db:
        user = db.get(User, actor.user_id)
        user.market_user_id = 42
        row = db.get(UserSession, actor.session_row_id)
        row.market_user_id = 42
        row.market_is_admin = True
        row.account_kind = "admin"
        row.tenant_id = actor.tenant_id
    monkeypatch.setattr(bridge, "HostSessionLocal", actor.factory)
    monkeypatch.setattr(desktop_admin_gate, "is_desktop_runtime", lambda: False)
    monkeypatch.setenv("XIAOC_ADMIN_CONTEXT_TOKEN", "test-bridge-key")
    app = FastAPI()
    app.include_router(bridge.router)
    with TestClient(app) as client:
        yield client, actor


def test_admin_capability_discovery_uses_the_live_host_grant(capability_bridge):
    client, actor = capability_bridge
    result = _call(client, "capabilities", limit=500).json()
    assert result["success"]
    catalog = {row["capability_id"]: row for row in result["capabilities"]}
    assert "customers.query" in catalog
    assert "customers.create" not in catalog
    assert catalog["business_db.read"]["input_schema"]["properties"]["entity"]["enum"] == [
        "customers"
    ]
    assert _call(client, "capabilities", market=43).status_code == 403
    assert _call(client, "capabilities", user_id=actor.user_id).status_code == 422
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).market_is_admin = False
    assert _call(client, "capabilities").status_code == 403


def test_admin_enterprise_read_and_execution_use_the_same_bound_chain(
    capability_bridge, monkeypatch
):
    import json

    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.tenant_scope import current_tenant_id, owned_tenant_id

    client, actor = capability_bridge
    observed = []

    def execute(args, *, runtime_context):
        assert _bound_actor(runtime_context).id == actor.user_id
        assert current_tenant_id() == owned_tenant_id() == actor.tenant_id
        assert runtime_context["idempotency_key"] == "original-turn:0"
        observed.append(args)
        return json.dumps({"success": True, "task_id": "task-original", "run_id": "run-original"})

    monkeypatch.setattr(
        "app.application.tools.registered_capabilities.execute_registered_capability", execute
    )
    fields = {
        "tool_id": "business_db",
        "action": "read",
        "params": {"entity": "customers"},
        "request_id": "original-turn:0",
    }
    for operation in ("enterprise_state", "execute_capability"):
        assert _call(client, operation, **fields).json()["task_id"] == "task-original"
    assert observed == [{key: fields[key] for key in ("tool_id", "action", "params")}] * 2
    assert owned_tenant_id() is None
    assert (
        _call(client, "enterprise_state", tool_id="customers", action="create").status_code == 422
    )
    assert (
        _call(client, "execute_capability", tool_id="customers", action="query").status_code == 422
    )
    assert len(observed) == 2


@pytest.mark.parametrize(
    ("receipt", "public_fields"),
    [
        ({"success": True, "result": {"records": [{"id": 7}]}}, None),
        (
            {
                "success": False,
                "error_code": "schema_validation_failed",
                "error": "数量必须为正数",
                "result": {"row_count": 0},
                "http_status_code": 422,
            },
            {
                "success": False,
                "error_code": "schema_validation_failed",
                "agent_status": "",
                "message": "工具执行尚未完成，请查看任务状态",
            },
        ),
        (
            {
                "success": False,
                "pending_approval": True,
                "approval_request_id": "approval-original",
            },
            {
                "success": False,
                "pending_approval": True,
                "approval_request_id": "approval-original",
                "error_code": "approval_required",
                "agent_status": "waiting_user",
                "message": "工具执行需要审批",
            },
        ),
        (
            {"success": False, "execution_state": "unknown", "retryable": False},
            {
                "success": False,
                "execution_state": "unknown",
                "agent_status": "unknown",
                "retryable": False,
                "reconciliation_required": True,
                "message": "工具结果待核对，请查询原任务，勿重复提交",
            },
        ),
    ],
    ids=["success", "failed", "approval", "unknown"],
)
def test_admin_capability_preserves_public_receipt_contract(
    capability_bridge, monkeypatch, receipt, public_fields
):
    import json

    client, _ = capability_bridge
    identity = {
        "task_id": "task-original",
        "request_id": "original-turn:0",
        "root_task_id": "root-original",
        "attempt": 2,
        "run_id": "run-original",
    }
    original = {**identity, **receipt}
    execute = Mock(return_value=json.dumps(original))
    monkeypatch.setattr(
        "app.application.tools.registered_capabilities.execute_registered_capability",
        execute,
    )
    response = _call(
        client,
        "execute_capability",
        tool_id="business_db",
        action="read",
        params={"entity": "customers"},
        request_id="original-turn:0",
    )
    assert response.status_code == 200
    assert response.json() == (original if public_fields is None else {**identity, **public_fields})
    execute.assert_called_once()


@pytest.mark.parametrize("source", ["index", "empty", "offline"])
def test_xiaoc_chat_recall_excludes_docking_only_records(setup_bridge, source):
    from app.domain.user_memory.records import UserMemory

    client, _, index, _ = setup_bridge
    _, owner = bridge._owner(42)
    rows = [
        {
            "memory_id": key,
            "key": key,
            "value": {"statement": f"交付验收 {key}"},
            "revision": 1,
            "status": "active",
            "eligible_for_planner": True,
            "source_policy": "trusted",
            **({"ai_feature_channel": tag} if tag else {}),
        }
        for key, tag in [("dock", "business_docking"), ("chat", "smart_chat"), ("legacy", None)]
    ]
    memory_module.UserMemoryStore().save_memory(
        owner, UserMemory(user_id=owner, memory_v2_records=rows)
    )
    if source == "index":
        index.query.return_value = [
            {
                "content": "index",
                "score": 0.95,
                "metadata": {
                    "source_memory_id": row["memory_id"],
                    "source_revision": 1,
                    "source_owner_id": owner,
                },
            }
            for row in rows
        ]
    elif source == "offline":
        index.query.side_effect = OSError("projection unavailable")
    response = _call(client, "recall", query="交付验收")
    assert response.status_code == 200
    assert set(response.json()["statements"]) == {"交付验收 chat", "交付验收 legacy"}


def test_admin_model_resource_tool_reads_same_projection_and_rechecks_owner(
    capability_bridge, monkeypatch,
):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application import market_account
    from app.fastapi_routes import xcmax_admin
    from app.fastapi_routes.admin_control.usage_summary import UsageSummary

    client, actor = capability_bridge
    with actor.factory.begin() as db:
        db.get(User, actor.user_id).tier = "admin"
        db.get(UserSession, actor.session_row_id).market_access_token = "synthetic-only"
    identity = SimpleNamespace(
        resolve_token=AsyncMock(return_value="synthetic-token"),
        auth_header=lambda _: "Bearer synthetic-token",
        current_owner=lambda _: actor.user_id,
        owned_session=lambda *_: actor.session_id,
    )
    monkeypatch.setattr(market_account, "_request_identity", lambda: identity)
    now = datetime.now(UTC)
    future = int((now + timedelta(hours=1)).timestamp() * 1000)
    snapshot = {
        "ok": True, "scope": "platform_ai_employees", "actor": "admin:42",
        "live_probe": False, "checked_at": now.isoformat(),
        "providers": [{
            "provider": "xiaomi", "configured": True, "visibility": "exact",
            "source": "xiaomi_token_plan_api", "remaining_percent": 75,
            "resources": [{"resource": "general", "total_credits": 100,
                           "used_credits": 25, "interval_reset_at_ms": future}],
            "credential": "do-not-publish",
        }],
    }
    proxy = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(market_account, "_proxy_json", proxy)
    local = Mock(return_value={
        "available": True, "records": 2, "total_tokens": 25,
        "prompt_tokens": 15, "completion_tokens": 10,
        "by_model": {"kimi/model": {"total": 20}, "mimo/model": {"total": 5}},
        "customer": "do-not-publish",
    })
    forbidden = Mock(side_effect=AssertionError("external or priced collection must not run"))
    summary = UsageSummary(
        errors=SimpleNamespace(recoverable=lambda: (RuntimeError,)),
        to_int=int, collect_codex_usage=forbidden, collect_cursor_usage=forbidden,
        collect_local_ledger=local, collect_mimo_usage=forbidden, collect_trae_usage=forbidden,
        estimate_cost=forbidden, build_token_usage_summary=forbidden,
        collect_platform_quota=market_account.owned_platform_quota_snapshot,
    )
    monkeypatch.setattr(xcmax_admin, "_usage_summary", summary)
    # Both the tool and panel call the same shared UsageSummary projection.
    response = _call(client, "model_resources")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["scope"] == "platform_admin"
    assert result["providers"][0]["quota_status"] == "unknown"
    assert result["providers"][0]["sample_tokens"] == 20
    assert result["providers"][1]["quota_status"] == "verified"
    assert result["providers"][1]["quota_windows"][0]["remaining"] == 75
    assert result["task_budget"]["remaining_cost_units"] is None
    assert "do-not-publish" not in response.text and "synthetic-token" not in response.text
    proxy.assert_awaited_once_with(
        "GET", "/api/llm/admin/runtime-route/quota?live_probe=0",
        authorization="Bearer synthetic-token", return_error_payload=True,
    )
    identity.resolve_token.assert_awaited_once_with(actor.session_id)
    panel = FastAPI()
    panel.add_api_route("/admin/model-resources", summary.admin_model_resources, methods=["GET"])
    monkeypatch.setattr("app.fastapi_routes.xcmax_admin_auth.require_platform_model_admin_session", lambda _: None)
    with TestClient(panel) as panel_client:
        actual = panel_client.get("/admin/model-resources").json()
    assert {k: v for k, v in actual.items() if k != "sampled_at"} == {
        k: v for k, v in result.items() if k != "sampled_at"
    }
    assert _call(client, "model_resources", token="wrong").status_code == 403
    assert _call(client, "model_resources", market=43).status_code == 403
    assert _call(client, "model_resources", params={"market_owner_id": 43}).status_code == 422
    proxy.return_value = {**snapshot, "actor": "admin:43"}
    wrong_provider = _call(client, "model_resources").json()
    assert wrong_provider["providers"][1]["quota_status"] == "unknown"
    assert not wrong_provider["providers"][1]["quota_windows"]

    async def revoke_during_read(*args, **kwargs):
        with actor.factory.begin() as db:
            db.get(UserSession, actor.session_row_id).market_is_admin = False
        return snapshot

    proxy.side_effect = revoke_during_read
    assert _call(client, "model_resources").status_code == 403
    proxy.side_effect = None
    with actor.factory.begin() as db:
        row = db.get(UserSession, actor.session_row_id)
        row.market_is_admin = True
        row.impersonating_market_user_id = 43
    count = proxy.await_count
    assert _call(client, "model_resources").status_code == 403
    assert proxy.await_count == count

    # A stale historical marketplace admin marker is not a current admin grant.
    # The panel's actual gate and the model tool must both reject before collection.
    with actor.factory.begin() as db:
        row = db.get(UserSession, actor.session_row_id)
        row.impersonating_market_user_id = None
        row.market_access_token = None
        db.get(User, actor.user_id).tier = "enterprise"
    from app.fastapi_routes.xcmax_admin_auth import require_live_market_admin_session

    denied = require_live_market_admin_session(actor.request)
    assert denied is not None and denied.status_code == 403
    local.reset_mock()
    assert _call(client, "model_resources").status_code == 403
    local.assert_not_called()
    assert proxy.await_count == count

    # Restoring an actual valid marketplace session restores access, while
    # revocation during collection discards the result instead of leaking it.
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).market_access_token = "synthetic-only"
    assert require_live_market_admin_session(actor.request) is None
    proxy.return_value = snapshot
    assert _call(client, "model_resources").status_code == 200

    async def revoke_token_during_read(*args, **kwargs):
        with actor.factory.begin() as db:
            db.get(UserSession, actor.session_row_id).market_access_token = None
        return snapshot

    proxy.side_effect = revoke_token_during_read
    rejected = _call(client, "model_resources")
    assert rejected.status_code == 403 and "ledger" not in rejected.json()
