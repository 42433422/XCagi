"""Original public support tool/SQL execution and WeChat callback regression.

Public HTTP is synthetic in automated tests; never contact a real customer.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

CORE = (
    Path(__file__).resolve().parents[2]
    / "mods/_employees/user-customer-service-officer/backend/vendor/customer_service_im/core.py"
)


@pytest.fixture(autouse=True)
def release_fixture(monkeypatch):
    import httpx

    from app.application import support_public_guide as guide
    from app.application import support_public_release as reader

    version, sha = "9.8.7.6", "a" * 40
    release_id = f"xcagi-{version}-{sha}"
    base = f"https://xiu-ci.com/xcagi-v{version}"

    def installer(name):
        return {
            "filename": name,
            "url": f"{base}/enterprise/{name}",
            "sha256": "b" * 64,
            "size": 42,
        }

    win = installer(f"XCAGI-Enterprise-Setup-{version}-x64.exe")
    mac = [installer(f"XCAGI-Enterprise-{version}-mac-{arch}.dmg") for arch in ("arm64", "x64")]
    pointer = {
        "schema": "xcagi.download_release.public/v1",
        "download_version": version,
        "version_lock": version,
        "git_sha": sha,
        "release_id": release_id,
        "release_ready": True,
        "manifest_url": f"{base}/manifest.json",
    }
    manifest = {
        "schema": "xcagi.download_manifest/v1",
        "version": version,
        "git_sha": sha,
        "release_id": release_id,
        "release_ready": True,
        "channels": {"official_download": {"enterprise": {"win": win, "mac": mac}}},
    }

    def handler(request):
        url = str(request.url)
        if request.method == "GET" and url == reader.POINTER:
            return httpx.Response(200, json=pointer)
        if request.method == "GET" and url == pointer["manifest_url"]:
            return httpx.Response(200, json=manifest)
        if request.method == "HEAD" and url in {win["url"], *(row["url"] for row in mac)}:
            return httpx.Response(200, headers={"content-length": "42"})
        return httpx.Response(404)

    def read():
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
            return reader._read_verified(client)

    monkeypatch.setattr(guide, "read_public_release", read)


from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import setup_gateway as setup_gateway


def test_public_release_real_scope_and_guard(monkeypatch):
    from app.application import support_public_guide as guide
    from app.application import support_public_release as release

    result = guide.query_public_guide({"query": "XCAGI Windows软件怎么下载安装"})
    assert result["success"] is True, result
    data = result["data"]
    assert data["public_release"]["status"] == "verified_public_download_manifest"
    assert guide.valid_public_guide({"query": "XCAGI Windows软件怎么下载安装"}, data)
    assert not guide.query_public_guide({"query": "安装", "user_id": 999})["success"]
    mutated = json.loads(json.dumps(data))
    mutated["sources"][0]["text"] = "假称已发送"
    assert not guide.valid_public_guide({"query": "XCAGI Windows软件怎么下载安装"}, mutated)
    monkeypatch.setattr(
        guide,
        "read_public_release",
        lambda: {"status": "public_download_unverified", "download_page": release.DOWNLOAD},
    )
    bad = guide.query_public_guide({"query": "XCAGI软件怎么下载"})
    assert (
        bad["success"] is False
        and bad["error_code"] == "public_download_unverified"
        and "version" not in bad["data"]["public_release"]
    )


def test_real_sql_runtime_tool_cold_and_replay(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from tests.test_application.test_xiaox_tools import _action_args, _execute, _make_bridge

    spec = get_tool_action_spec("support_public", "guide")
    assert spec and spec.read_only and spec.idempotent
    print("tool exact permission", spec.permission)
    setup = _make_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        kind="read",
        customer_names=(),
        message="查询公开安装资料",
        direct=True,
        extra_permissions=(spec.permission,),
    )
    found = setup.bridge.invoke(
        setup.grant.mcp_token, "capability_search", {"query": "support_public.guide", "limit": 12}
    )
    assert any(
        c.get("tool_id") == "support_public" and c.get("action") == "guide"
        for c in found.get("capabilities", [])
    ), found
    args = _action_args(
        "support_public", "guide", {"query": "XCAGI软件怎么安装"}, call_id="support-guide-first"
    )
    first = _execute(setup, args)
    child = setup.store.repository.get(first["run_id"])
    assert first.get("verified") is True, (first, child.error, [s.output for s in child.steps])
    second = _execute(setup, args)
    assert second["run_id"] == first["run_id"] and second["verified"] is True
    assert len(setup.store.repository.get(first["run_id"]).tool_calls) == 1
    print(
        "persisted runtime first",
        first["status"],
        "replay same child",
        second["run_id"] == first["run_id"],
    )
    # New authenticated ordinary thread, changed query; existing role permission is reused, no new grant.
    third = _make_bridge(
        trusted_actor,
        monkeypatch,
        tmp_path,
        kind="read",
        customer_names=(),
        message="Mac员工如何使用",
        direct=True,
        extra_permissions=(spec.permission,),
    )
    other = _execute(
        third,
        _action_args(
            "support_public",
            "guide",
            {"query": "Mac定制员工怎么安装和使用"},
            call_id="support-guide-next",
        ),
    )
    assert other["verified"] is True and other["run_id"] != first["run_id"]
    print("new thread changed query", other["status"])


def test_verified_parent_receipt_real_sql(trusted_actor, monkeypatch, tmp_path):
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.support_runtime_help import verified_public_guide_receipt
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.tools import XiaoxToolBridge
    from tests.test_application.test_xiaox_tools import _action_args, _bind_goal, _invoke

    actor = trusted_actor(permissions=["tool.support_public.guide"])
    context = {**actor.context, "turn_id": "synthetic-public-assistance"}
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    parent = AgentRun(user_id=str(actor.user_id), message="查询公开安装资料", status="running")
    parent.metadata.update(
        runtime_context=context,
        runtime_completion_basis="receipts",
        runtime_completion_mode="auto",
        runtime_allowed_actions=["support_public.guide"],
    )
    _bind_goal(parent, kind="read")
    repo.save(parent)
    store = XiaoxBindingStore(repo)
    grant = store.create(parent.run_id)
    orchestrator = AgentOrchestrator(
        repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
    )
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    bridge = XiaoxToolBridge(
        store,
        orchestrator,
        gate=lambda tool, action, params: {
            "ok": (tool, action, params)
            == ("support_public", "guide", {"query": "XCAGI软件怎么装"}),
            "reason": "synthetic exact allowlist",
        },
    )
    first = _invoke(
        bridge,
        grant.mcp_token,
        "execute_action",
        _action_args("support_public", "guide", {"query": "XCAGI软件怎么装"}, call_id="catalog"),
    )
    assert first["verified"] is True, first
    rows = store.receipt_snapshot(parent.run_id)
    actual = verified_public_guide_receipt(
        repo.get(parent.run_id),
        rows,
        owner=str(actor.user_id),
        tenant=str(actor.tenant_id),
        turn_id="synthetic-public-assistance",
    )
    assert actual and actual["child_run_id"] == first["run_id"], (actual, rows)
    assert (
        verified_public_guide_receipt(
            repo.get(parent.run_id),
            rows,
            owner="999",
            tenant=str(actor.tenant_id),
            turn_id="synthetic-public-assistance",
        )
        is None
    )
    assert (
        verified_public_guide_receipt(
            repo.get(parent.run_id),
            rows,
            owner=str(actor.user_id),
            tenant=str(actor.tenant_id),
            turn_id="wrong-event",
        )
        is None
    )
    import copy

    corrupt = copy.deepcopy(rows)
    corrupt[0]["receipt"]["verified"] = False
    assert (
        verified_public_guide_receipt(
            repo.get(parent.run_id),
            corrupt,
            owner=str(actor.user_id),
            tenant=str(actor.tenant_id),
            turn_id="synthetic-public-assistance",
        )
        is None
    )


def test_actual_signed_core_passes_help_intent_and_commits_final_reply(monkeypatch, tmp_path):
    import asyncio

    from app.application import (
        support_employee_origin as origin_module,
    )
    from app.application import (
        support_public_guide as guide,
    )
    from app.application import (
        support_runtime_help as help_module,
    )
    from app.application import (
        user_cs_im_bridge as bridge,
    )

    p = CORE
    spec = importlib.util.spec_from_file_location("synthetic_employee_core", p)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_DESKTOP_USER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "_cs_module", lambda: core)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *a, **k: True)
    monkeypatch.setattr(
        origin_module,
        "admit_support_employee_origin",
        lambda *a, **k: origin_module.OriginAdmission(
            "admitted", "synthetic-origin", "synthetic-correlation"
        ),
    )
    monkeypatch.setattr(
        origin_module, "bind_current_support_query", lambda admission, *a: admission
    )
    observed = []
    monkeypatch.setattr(
        origin_module, "settle_support_employee_origin", lambda *a: observed.append(a[-1])
    )
    calls = []
    live = guide.query_public_guide({"query": "XCAGI软件下载怎么安装"})
    assert live["success"] is True

    async def employee_llm(system, prompt):
        return json.dumps(
            {
                "reply": "安装包我这边发你一份吧",
                "intent": "support",
                "should_reply": True,
                "handoff": False,
                "reply_mode": "public_guide",
                "next_question": "os",
                "known_system": "unknown",
            }
        )

    async def solve(ctx, **kwargs):
        calls.append(kwargs)
        # Only gateway transport is mocked here, real core input and resulting receipt shape.
        return {"state": "guide_verified", "receipt": {"data": live["data"]}}

    monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda request: employee_llm)
    monkeypatch.setattr(help_module, "request_public_support_help", solve)
    args = {
        "contact": "合成客户群",
        "message": "软件怎么装",
        "history": [],
        "is_group": True,
        "received_event": "25794a4b-86d6-4707-9f1c-d47592d69e22",
    }
    result = asyncio.run(bridge.reply_wechat(None, {"user_id": 181}, **args))
    assert (
        result["action"] == "reply"
        and result["support_help_state"] == "guide_verified"
        and "发你一份吧" not in result["reply"]
    )
    assert (
        calls[0]["handoff"] is True
        and calls[0]["needs_evidence"] is True
        and calls[0]["origin_run_id"] == "synthetic-origin"
        and len(calls) == 1
    )
    assert observed[0]["action"] == "reply" and observed[0]["handoff"] is True
    assert asyncio.run(bridge.reply_wechat(None, {"user_id": 181}, **args))["action"] == "skip"
    state = core._load_state(181, Path(tmp_path))
    assert next(iter(state["threads"].values()))["last_reply"] == result["reply"]


@pytest.mark.asyncio
async def test_missing_original_event_fails_closed():
    from app.application.support_runtime_help import request_public_support_help

    value = await request_public_support_help(
        {}, received_event="", message="怎么安装软件", intent="support", handoff=True
    )
    assert value == {"state": "not_started", "reason": "original_event_required"}


@pytest.mark.parametrize(
    "raw,expected,help_expected",
    [
        (
            {
                "reply": "明天再说",
                "intent": "support",
                "should_reply": True,
                "handoff": False,
                "reply_mode": "wait_customer",
            },
            "reply",
            False,
        ),
        (
            {
                "reply": "不需要",
                "intent": "support",
                "should_reply": True,
                "handoff": False,
                "reply_mode": "refused",
            },
            "reply",
            False,
        ),
        (
            {
                "reply": "群友聊天",
                "intent": "chat",
                "should_reply": False,
                "handoff": False,
                "reply_mode": "chat",
            },
            "skip",
            False,
        ),
        (
            {
                "reply": "安装包已经发给您",
                "intent": "chat",
                "should_reply": True,
                "handoff": False,
                "reply_mode": "chat",
            },
            "reply",
            False,
        ),
        (
            {
                "reply": "员工包我马上给你发",
                "intent": "support",
                "should_reply": True,
                "handoff": True,
                "reply_mode": "needs_help",
                "need": "public_guide",
                "next_question": "stage",
            },
            "reply",
            True,
        ),
        ("<tool_call>internal</tool_call>", "skip", False),
    ],
)
def test_actual_core_wait_refusal_invalid_and_pending(
    monkeypatch, tmp_path, raw, expected, help_expected
):
    import asyncio

    from app.application import (
        support_employee_origin as origin_module,
    )
    from app.application import (
        support_runtime_help as help_module,
    )
    from app.application import (
        user_cs_im_bridge as bridge,
    )

    p = CORE
    spec = importlib.util.spec_from_file_location("synthetic_employee_core", p)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "_cs_module", lambda: core)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *a, **k: True)
    monkeypatch.setattr(
        origin_module,
        "admit_support_employee_origin",
        lambda *a, **k: origin_module.OriginAdmission(
            "admitted", "synthetic-origin", "synthetic-correlation"
        ),
    )
    monkeypatch.setattr(
        origin_module, "bind_current_support_query", lambda admission, *a: admission
    )
    monkeypatch.setattr(origin_module, "settle_support_employee_origin", lambda *a: None)
    calls = []

    async def llm(*a):
        return json.dumps(raw) if isinstance(raw, dict) else raw

    async def pending(*a, **k):
        calls.append(k)
        return {"state": "pending", "reason": "original_execution_not_verified"}

    monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda request: llm)
    monkeypatch.setattr(help_module, "request_public_support_help", pending)
    misclassified = isinstance(raw, dict) and raw.get("reply") == "安装包已经发给您"
    result = asyncio.run(
        bridge.reply_wechat(
            None,
            {"user_id": 182},
            contact="合成群",
            message="发了吗？" if misclassified else "原测试问题",
            history=["客服：稍后发安装包"] if misclassified else [],
            is_group=True,
            received_event="25794a4b-86d6-4707-9f1c-d47592d69e22",
        )
    )
    if misclassified:
        assert (
            "已经发" not in result["reply"]
            and not calls
            and result["support_help_state"] == "decision_unverified"
        )
    assert result["action"] == expected and bool(calls) == help_expected, result
    if help_expected:
        assert (
            result["support_help_state"] == "pending"
            and result["support_help_reason"] == "original_execution_not_verified"
            and "我马上给你发" not in result["reply"]
        )


@pytest.mark.parametrize(
    ("message", "decision", "expected"),
    [
        (
            "软件多少钱？",
            {"reply_mode": "business_inquiry", "business_question": "price", "need": "price"},
            "价格",
        ),
        (
            "怎么购买？",
            {"reply_mode": "needs_help", "need": "purchase", "public_topic": "download"},
            "购买",
        ),
        (
            "合作怎么谈？",
            {"reply_mode": "business_inquiry", "business_question": "cooperation"},
            "合作目标",
        ),
        ("我想了解业务方案", {"reply_mode": "needs_help", "need": "business"}, "业务或服务"),
        ("想问一下你们的软件", {}, "业务或服务"),
    ],
)
def test_normal_commercial_intake_never_routes_as_installation(
    monkeypatch, tmp_path, message, decision, expected
):
    import asyncio

    from app.application import support_employee_origin as origin
    from app.application import support_runtime_help as helper
    from app.application import user_cs_im_bridge as bridge

    spec = importlib.util.spec_from_file_location("synthetic_commercial_core", CORE)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bridge, "_cs_module", lambda: core)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *a, **k: True)
    monkeypatch.setattr(
        origin,
        "admit_support_employee_origin",
        lambda *a, **k: origin.OriginAdmission(
            "admitted", "synthetic-origin", "synthetic-correlation"
        ),
    )

    def reject_projection(*a, **k):
        pytest.fail("ordinary commercial request must not bind public guide")

    async def reject_guide(*a, **k):
        pytest.fail("ordinary commercial request must not call installation guide")

    monkeypatch.setattr(origin, "bind_current_support_query", reject_projection)
    monkeypatch.setattr(helper, "request_public_support_help", reject_guide)
    outcomes = []
    monkeypatch.setattr(origin, "settle_support_employee_origin", lambda *a: outcomes.append(a[-1]))

    async def llm(*a):
        return json.dumps(
            {
                "reply": "订单已成交，发安装包",
                "intent": "consult",
                "should_reply": True,
                "handoff": False,
                **decision,
            }
        )

    monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda request: llm)
    result = asyncio.run(
        bridge.reply_wechat(
            None,
            {"user_id": 183},
            contact="合成售前客户",
            message=message,
            history=[],
            is_group=False,
            received_event="25794a4b-86d6-4707-9f1c-d47592d69e22",
        )
    )
    assert result["action"] == "reply"
    assert result["support_help_state"] == "business_scope_required"
    assert expected in result["reply"]
    assert "下载安装" not in result["reply"] and "已成交" not in result["reply"]
    assert outcomes[0]["handoff"] is True and outcomes[0]["intent"] == "consult"


def test_same_original_event_reaches_gateway_sql_and_explicit_review(
    setup_gateway, trusted_actor, monkeypatch, tmp_path
):
    """Real gateway admission/SQLite tool execution, synthetic model transport + host desktop authority fixture."""
    import asyncio
    from uuid import uuid4

    from app.application import (
        support_employee_origin as origin,
    )
    from app.application import (
        support_runtime_help as help_module,
    )
    from app.application import (
        user_cs_im_bridge as bridge,
    )
    from app.application.agent_orchestrator import run_repository as repository_module
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.agent_runtime import gateway
    from app.application.agent_runtime.goal_admission import prepare_runtime_goal
    from app.application.agent_tool_lifecycle import (
        Actor,
        create_tool,
        publish_tool,
        register_principal,
        reset_for_tests,
    )
    from app.application.employee_runtime import reviewed_public_guide as reviewed
    from tests.test_application.test_xiaox_tools import _action_args, _invoke

    actor = trusted_actor(role="admin", permissions=["tool.support_public.guide"])
    context = {**actor.context, "_local_admin_request": True}
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    monkeypatch.setattr(gateway, "get_agent_run_repository", lambda: repo)
    monkeypatch.setattr(repository_module, "get_agent_run_repository", lambda: repo)
    monkeypatch.setattr(
        repository_module, "get_agent_run_repository_status", lambda: {"durable": True}
    )
    monkeypatch.setattr(gateway, "runtime_settings", lambda: setup_gateway.settings)
    monkeypatch.setattr(
        gateway, "get_account_runtime_settings", lambda *a, **k: setup_gateway.settings
    )
    # Synthetic transport authentication only; actual original D record and verified
    # runtime/registry SQL, not any production admin session or customer database.
    scope = {
        "owner": str(actor.user_id),
        "tenant": str(actor.tenant_id),
        "authorization_sha256": origin._canonical(context["_actor_authorization"]),
    }
    monkeypatch.setattr(
        origin, "_authorized_request", lambda request, ctx: scope if ctx == context else None
    )
    monkeypatch.setattr(
        origin,
        "_scope",
        lambda ctx: (
            scope
            if all(
                ctx.get(key) == context.get(key)
                for key in ("user_id", "tenant_id", "_actor_authorization", "_local_admin_request")
            )
            else None
        ),
    )
    monkeypatch.setattr(origin, "_repo", lambda: repo)
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    input_calls = []

    async def runtime_transport(**kwargs):
        input_calls.append(kwargs["input_data"])
        store, run_id = kwargs["binding_store"], kwargs["run_id"]
        grant = store.create(
            run_id,
            allowed_actions=kwargs["allowed_actions"],
            runtime_config=kwargs["runtime_config"],
        )
        goal = prepare_runtime_goal(
            grant.binding, history=kwargs.get("history"), repository=store.repository
        )
        assert not goal.question

        def bind(parent, metadata):
            parent.metadata.update(
                runtime_goal_contract=goal.contract, runtime_goal_digest=goal.contract["digest"]
            )
            if parent.status == "queued":
                parent.status = "running"
            metadata["goal_digest"] = goal.contract["digest"]

        store.update(run_id, bind)
        public_query = kwargs["input_data"]["公开问题"]
        # Same original registered executor, in-process fixture instead of spawning unmodified base worker.
        from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
        from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

        kwargs["tool_bridge"].orchestrator = AgentOrchestrator(
            repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
        )
        receipt = _invoke(
            kwargs["tool_bridge"],
            grant.mcp_token,
            "execute_action",
            _action_args("support_public", "guide", {"query": public_query}, call_id="guide"),
        )
        if receipt["verified"] is not True:
            print(
                "JOINT_RECEIPT",
                {
                    k: receipt.get(k)
                    for k in ("status", "error_code", "message", "verification", "tool_calls")
                },
            )
        assert receipt["verified"] is True, receipt
        store.close(run_id, "completed", generation=grant.binding.metadata["generation"])
        store.update(run_id, lambda parent, _metadata: setattr(parent, "status", "completed"))
        return {
            "run_id": run_id,
            "ok": True,
            "business_completed": True,
            "reply_completed": False,
            "execution_state": "completed",
            "exit_status": "completed",
            "output": "已核验公开资料",
            "business_receipts": [receipt],
        }

    monkeypatch.setattr(gateway, "run_xiaox_agent", runtime_transport)
    from time import monotonic

    pairs = [
        ("XCAGI软件怎么安装", "XCAGI主软件要去哪里装", "download"),
        ("Windows电脑如何下载XCAGI主程序", "Windows安装包去哪里下载", "download_windows"),
        ("Mac如何安装企业端", "Mac电脑如何下载企业软件", "download_mac"),
        (
            "示例联系人12300001111 / 演示订单 999000 已经收到了员工包怎么导入",
            "员工包收到了怎么装进去",
            "employee_install",
        ),
        ("员工装好第一次怎么使用", "刚装好员工应该如何开始", "first_use"),
    ]
    topics = {text: topic for cold, warm, topic in pairs for text in (cold, warm)}
    topics["员工装好了但目录不显示"] = "employee_visibility"
    event = str(uuid4())
    query = pairs[0][0]
    raw_denied = asyncio.run(
        help_module.request_public_support_help(
            context, received_event=event, message=pairs[3][0], intent="support", handoff=True
        )
    )
    assert raw_denied["reason"] == "public_topic_required"
    p = CORE
    spec = importlib.util.spec_from_file_location("actual_core_for_origin", p)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    monkeypatch.setattr(bridge, "_cs_module", lambda: core)
    monkeypatch.setattr(bridge, "match_wechat_target", lambda *a, **k: True)

    async def llm(system, prompt):
        selected = next((topic for text, topic in topics.items() if text in prompt), "general")
        return json.dumps(
            {
                "reply": "请小X查询公开资料",
                "intent": "support",
                "should_reply": True,
                "handoff": False,
                "reply_mode": "public_guide",
                "public_topic": selected,
                "next_question": "os",
                "known_system": "unknown",
            }
        )

    monkeypatch.setattr(bridge, "_wechat_llm_caller", lambda request: llm)
    started = monotonic()
    result = asyncio.run(
        bridge.reply_wechat(
            None,
            context,
            contact="合成群",
            message=query,
            history=[],
            is_group=True,
            received_event=event,
        )
    )
    cold_pairs = [(pairs[0][1], pairs[0][2], monotonic() - started, result["reply"])]
    assert result.get("support_help_state") == "guide_verified", result.get("support_help_reason")
    assert len(input_calls) == 1
    item = input_calls[0]
    proof = origin.read_verified_support_origin(
        context,
        origin_run_id=item["origin_run_id"],
        correlation_id=item["correlation_id"],
        query=origin.PUBLIC_SUPPORT_QUERIES[pairs[0][2]],
    )
    assert proof and proof["recipient_employee_id"] == origin.ROLE
    parents = [
        r
        for r in repo.list_recent()
        if (r.metadata.get("_xiaox_input_data") or {}).get("correlation_id")
        == item["correlation_id"]
    ]
    assert len(parents) == 1
    parent = parents[0]
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    receipt = help_module.verified_public_guide_receipt(
        parent,
        XiaoxBindingStore(repo).receipt_snapshot(parent.run_id),
        owner=str(actor.user_id),
        tenant=str(actor.tenant_id),
        turn_id=f"wechat-support-{item['correlation_id']}",
    )
    assert receipt
    assert (
        asyncio.run(
            bridge.reply_wechat(
                None,
                context,
                contact="合成群",
                message=query,
                history=[],
                is_group=True,
                received_event=event,
            )
        )["action"]
        == "skip"
    )
    assert len(input_calls) == 1
    for i, (q, warm, topic) in enumerate(pairs[1:], 1):
        started = monotonic()
        reply = asyncio.run(
            bridge.reply_wechat(
                None,
                context,
                contact=f"冷合成群{i}",
                message=q,
                history=[],
                is_group=True,
                received_event=str(uuid4()),
            )
        )
        assert reply.get("support_help_state") == "guide_verified", reply.get("support_help_reason")
        assert reply.get("support_reviewed_reuse") is not True
        cold_pairs.append((warm, topic, monotonic() - started, reply["reply"]))
    assert len(input_calls) == 5
    assert all(c["公开问题"] in origin.PUBLIC_SUPPORT_QUERIES.values() for c in input_calls)
    assert "12300001111" not in json.dumps(input_calls) and "999000" not in json.dumps(input_calls)
    reset_for_tests(str(tmp_path / "reviewed.sqlite"))
    admin = Actor(str(actor.user_id), "admin", None, actor.tenant_id)
    register_principal(admin, {"principal_id": origin.ROLE, "role": "employee"})
    tool_spec = get_tool_action_spec("support_public", "guide")
    tool = create_tool(
        admin,
        {
            "tool_key": "reviewed_public_guide",
            "name": "已核验公开安装指引",
            "description": "只读公开产品资料",
            "input_schema": tool_spec.input_schema,
        },
    )
    version = tool["current_version_id"]
    published = publish_tool(admin, tool["id"], {"scope": "employee", "employee_id": origin.ROLE})
    # The explicit original administrator approval invokes original public readback.
    import app.application.agent_orchestrator as orchestrator_package
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.tools.registered_capabilities import execute_registered_capability

    monkeypatch.setattr(
        orchestrator_package,
        "AgentOrchestrator",
        lambda: AgentOrchestrator(
            repository=repo, tool_executor=SimpleNamespace(execute=AgentToolExecutor().execute)
        ),
    )
    from app.application.agent_orchestrator import runtime_context as context_module
    from app.fastapi_routes import agent_tool_lifecycle as lifecycle_http

    monkeypatch.setattr(lifecycle_http, "actor_from_request", lambda request: admin)
    monkeypatch.setattr(context_module, "request_runtime_context", lambda request: context)
    body = {
        "version_id": version,
        "parent_run_id": parent.run_id,
        "source_run_id": receipt["child_run_id"],
        "source_call_id": receipt["call_id"],
    }
    response = lifecycle_http.approve_reviewed_public_guide(None, tool["id"], body)
    assert response.status_code == 200, response.body
    approved = json.loads(response.body)["data"]
    assert approved
    first_count = len(input_calls)
    paired = []
    for i, (next_query, topic, cold_elapsed, cold_reply) in enumerate(cold_pairs):
        t0 = monotonic()
        next_event = str(uuid4())
        next_result = asyncio.run(
            bridge.reply_wechat(
                None,
                context,
                contact=f"热合成群{i}",
                message=next_query,
                history=[],
                is_group=True,
                received_event=next_event,
            )
        )
        elapsed = monotonic() - t0
        assert next_result.get("support_help_state") == "guide_verified", next_result.get(
            "support_help_reason"
        )
        assert next_result.get("support_reviewed_reuse") is True
        assert next_result["reply"] == cold_reply
        if topic == "employee_install":
            assert all(
                term in next_result["reply"]
                for term in (".xcemp", "拖入", "确认安装", "核对版本", "打开员工")
            )
        elif topic == "first_use":
            assert all(
                term in next_result["reply"]
                for term in ("核对版本", "打开员工", "样例", "草稿", "不确认写入真实账目")
            )
        assert len(input_calls) == first_count  # no second XiaoX planner
        assert (
            asyncio.run(
                bridge.reply_wechat(
                    None,
                    context,
                    contact=f"热合成群{i}",
                    message=next_query,
                    history=[],
                    is_group=True,
                    received_event=next_event,
                )
            )["action"]
            == "skip"
        )
        paired.append((round(cold_elapsed, 4), round(elapsed, 4)))
    reused = [
        r
        for r in repo.list_recent()
        if (r.metadata.get("runtime_context") or {}).get("reviewed_skill")
    ]
    assert len(reused) == 5 and all(r.status == "completed" for r in reused)
    assert {r.tool_calls[0].params["query"] for r in reused} == {
        origin.PUBLIC_SUPPORT_QUERIES[topic] for _, topic, _, _ in cold_pairs
    }
    from app.application.agent_tool_lifecycle import revoke_permission

    revoke_permission(admin, published["grant_id"])
    revoked = asyncio.run(
        bridge.reply_wechat(
            None,
            context,
            contact="撤权合成群",
            message="员工装好了但目录不显示",
            history=[],
            is_group=True,
            received_event=str(uuid4()),
        )
    )
    assert revoked.get("support_reviewed_reuse") is not True
    assert all(
        term in revoked["reply"]
        for term in ("同一台电脑", "企业账号", "刷新员工目录", "版本", "不重复购买")
    )
    assert (
        len(input_calls) == first_count + 1
    )  # still authorized ordinary public assistance, never reviewed reuse
    print(
        f"synthetic changed-wording matched pairs={paired} cold_takeovers={first_count} hot_takeovers=0 revoked_takeovers=1"
    )
    reset_for_tests()


def _run_bridge_with_model_text(monkeypatch, tmp_path, raw_text, help_state="guide_verified"):
    import asyncio
    import importlib.util

    from app.application import (
        support_employee_origin as origin_module,
        support_runtime_help as help_module,
        user_cs_im_bridge as bridge,
    )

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
            "receipt": {"data": {"sources": [{"text": "官方安装说明。", "source_url": "https://xiu-ci.com/download"}],
                                 "public_release": {"status": "verified_public_download_manifest", "version": "1.0.0"}}},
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
    from types import SimpleNamespace

    from app.application import capability_catalog, support_employee_origin, support_runtime_help as help_module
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
            "admitted": True, "state": "running", "recipient_employee_id": "user-customer-service-officer",
            "owner": "1", "tenant": "10", "origin_run_id": origin_run_id, "correlation_id": correlation_id,
        },
    )
    monkeypatch.setattr(gateway, "run_runtime_task_async", fake_runtime)
    ctx = {"user_id": 1, "tenant_id": 10, "_local_admin_request": True, "_actor_authorization": {"owner": "1"}}
    event = "25794a4b-86d6-4707-9f1c-d47592d69e22"
    corr = help_module._canonical({"source": "wechat_public_support", "owner": "1", "tenant": "10", "event": event})
    out = asyncio.run(
        help_module.request_public_support_help(
            ctx, received_event=event, message="Windows电脑如何下载XCAGI主程序", intent="support",
            handoff=True, origin_run_id="origin-1", origin_correlation_id=corr,
        )
    )
    assert out["state"] == "pending" and captured["completion_mode"] == "reply"
