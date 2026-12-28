import asyncio
import json

import pytest

from app.application import douyin_reception
from app.application.aiopen.catalog_builder import find_operation, get_catalog
from app.application.aiopen.service import TOOL_DEFINITIONS, aiopen_manifest, invoke_tool
from app.application.tools import douyin_tools


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("XCAGI_DESKTOP_WORKSPACE_TOKEN", "test-host-token")
    monkeypatch.setattr(douyin_tools, "_host_key", lambda: b"test-host-token")
    import app.utils.deployment as deployment

    monkeypatch.setattr(deployment, "is_desktop_mode", lambda: True)
    monkeypatch.setattr(douyin_reception, "account", lambda ctx: (("t", "u", "o"), "b" * 64))
    store = {"guests": ["abcdefghijklmnop"]}
    from app.domain.shared_services import kellai_binding_store as wallet

    def contacts(scope, binding, operation=None, profiles=None):
        assert binding == "b" * 64
        if operation == "add":
            for p in profiles:
                if p not in store["guests"]:
                    store["guests"].append(p)
        elif operation == "remove":
            store["guests"] = [g for g in store["guests"] if g not in profiles]
        return list(store["guests"])

    monkeypatch.setattr(wallet, "chat_contacts", contacts)
    douyin_tools._waiters.clear()
    douyin_tools._calls.clear()
    yield store
    douyin_tools._waiters.clear()
    douyin_tools._calls.clear()


class FakeDesktop:
    def __init__(self, handler=None):
        self.handler = handler
        self.calls = []
        self.task = None
        self.stop = False

    async def __aenter__(self):
        async def loop():
            while not self.stop:
                msg = await douyin_tools.receive_poll({}, {"action": "tool_wait"})
                if msg.get("action") != "douyin_tool":
                    if msg.get("action") in ("busy", "idle"):
                        await asyncio.sleep(0.01)
                    continue
                cmd = json.loads(msg["payload"])
                self.calls.append(cmd)
                out = self.handler(cmd) if self.handler else {"ok": True, "tool": cmd["tool"]}
                raw = json.dumps({"id": cmd["id"], **out}, ensure_ascii=False, separators=(",", ":"))
                await douyin_tools.receive_poll(
                    {},
                    {
                        "action": "tool_result",
                        "result": raw,
                        "signature": douyin_tools._sign(raw, result=True),
                    },
                )

        self.task = asyncio.create_task(loop())
        await asyncio.sleep(0.05)
        return self

    async def __aexit__(self, *exc):
        self.stop = True
        for entry in list(douyin_tools._waiters.values()):
            if not entry[1].done():
                entry[1].cancel()
        await asyncio.sleep(0.05)
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass


def test_mcp_definitions_and_authorize_reject_non_admin(env, monkeypatch):
    expected = {f"douyin_{a}" for a in douyin_tools._ACTION_META}
    assert expected.issubset({t["name"] for t in TOOL_DEFINITIONS})
    assert expected.issubset({t["name"] for t in aiopen_manifest()["tools"]})

    import app.utils.deployment as deployment

    monkeypatch.setattr(deployment, "is_desktop_mode", lambda: False)
    assert douyin_tools.run_tool_sync("status", {}, {})["code"] == "DESKTOP_ONLY"
    monkeypatch.setattr(deployment, "is_desktop_mode", lambda: True)
    monkeypatch.setattr(
        douyin_reception, "account", lambda ctx: (_ for _ in ()).throw(PermissionError("仅管理员"))
    )
    assert douyin_tools.run_tool_sync("status", {}, {})["code"] == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_mcp_invoke_tool_and_operation_resolution(env):
    from fastapi import FastAPI

    from app.infrastructure.aiopen.principal_context import execution_context_scope

    async with FakeDesktop(
        lambda cmd: {"success": True, "running": True, "active": True, "tool": cmd["tool"]}
    ):
        with execution_context_scope({"user_id": "u", "tenant_id": "t"}):
            result = await invoke_tool("douyin_start", {"mode": "latest"}, None)
            assert result["success"] is True and result["active"] is True
            status = await invoke_tool("douyin_status", {}, None)
            assert status["success"] is True and status["running"] is True

    app = FastAPI()
    for action in douyin_tools._ACTION_META:
        entry = find_operation(get_catalog(app, None), f"capability.douyin.{action}")
        assert entry is not None and entry["tool_id"] == "douyin" and entry["action"] == action


@pytest.mark.asyncio
async def test_contacts_and_send_rendezvous(env):
    async with FakeDesktop(lambda cmd: {"success": True, "echo": cmd["params"]}):
        listed = await asyncio.to_thread(douyin_tools.run_tool_sync, "contacts", {"operation": "list"}, {})
        assert listed["success"] and listed["count"] == 1

        added = await asyncio.to_thread(
            douyin_tools.run_tool_sync,
            "contacts",
            {"operation": "add", "target": "https://www.douyin.com/user/xyz9876543210abcd"},
            {},
        )
        assert added["success"] and added["count"] == 2 and added["synced"]

        bad = await asyncio.to_thread(
            douyin_tools.run_tool_sync, "contacts", {"operation": "add", "target": "bad slug!!"}, {}
        )
        assert bad["success"] is False

        sent = await asyncio.to_thread(
            douyin_tools.run_tool_sync,
            "send",
            {"text": "  你好\n朋友  ", "guest": "https://www.douyin.com/user/xyz9876543210abcd"},
            {},
        )
        assert sent["success"]
        too_long = await asyncio.to_thread(
            douyin_tools.run_tool_sync, "send", {"text": "x" * 241}, {}
        )
        assert too_long["success"] is False


@pytest.mark.asyncio
async def test_offline_and_signature_protection(env):
    offline = await asyncio.to_thread(douyin_tools.run_tool_sync, "stop", {}, {})
    assert offline["success"] is False and offline["code"] == "DESKTOP_OFFLINE"

    async with FakeDesktop(
        lambda cmd: {
            "action": "follow_result",
            "result": '{"id":"x","state":"followed"}',
            "signature": "0" * 64,
        }
    ):
        rejected = await asyncio.to_thread(
            douyin_tools.run_tool_sync,
            "follow",
            {"kind": "number", "target": "123", "check": False, "confirm": True},
            {},
        )
        assert rejected["success"] is False and "签名" in rejected["message"]
        needs_confirm = await asyncio.to_thread(
            douyin_tools.run_tool_sync, "follow", {"kind": "number", "target": "123", "check": False}, {}
        )
        assert needs_confirm["success"] is False and "confirm" in needs_confirm["message"]


def test_workflow_dispatch_routes_douyin(env):
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool

    result = execute_registered_workflow_tool("douyin", "contacts", {"operation": "list", "_runtime_context": {}})
    assert result["success"] is True and result["count"] == 1


@pytest.mark.asyncio
async def test_dispatch_bridges_poll_gap(env):
    async def delayed_desktop():
        await asyncio.sleep(0.4)
        async with FakeDesktop(lambda cmd: {"success": True, "running": True}):
            await asyncio.sleep(0.5)

    task = asyncio.create_task(delayed_desktop())
    try:
        result = await asyncio.to_thread(douyin_tools.run_tool_sync, "status", {}, {})
        assert result["success"] is True and result["running"] is True
    finally:
        await task


def test_douyin_readback_verifier(env):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.verification_readback import _verify_douyin_readback

    assert _verify_douyin_readback(SimpleNamespace(action="send", params={}), {}, {})["code"] == "result_verifier_unavailable"
    listed = _verify_douyin_readback(SimpleNamespace(action="contacts", params={"operation": "list"}), {"guests": ["abcdefghijklmnop"]}, {})
    assert listed["status"] == "verified"
    added = _verify_douyin_readback(SimpleNamespace(action="contacts", params={"operation": "add", "target": "abcdefghijklmnop"}), {}, {})
    assert added["status"] == "verified"


@pytest.mark.asyncio
async def test_tool_invoke_relay_validates_binding_and_dispatches(env, monkeypatch):
    called = {}

    def fake_dispatch(binding, tool, params, timeout=60.0):
        called.update(binding=binding, tool=tool, params=params)
        return {"success": True, "echo": params}

    monkeypatch.setattr(douyin_tools, "_dispatch_sync", fake_dispatch)
    ctx = {"tenant_id": "t1", "user_id": "u1", "account_id": "a1"}
    binding = "b" * 64
    ok = await douyin_tools.receive_poll(
        ctx, {"action": "tool_invoke", "binding": binding, "tool": "status", "params": {"a": 1}, "timeout": 20}
    )
    assert ok["tool_result"] == {"success": True, "echo": {"a": 1}} and called["binding"] == binding
    with pytest.raises(PermissionError):
        await douyin_tools.receive_poll(
            ctx, {"action": "tool_invoke", "binding": "other", "tool": "status", "params": {}, "timeout": 20}
        )
    with pytest.raises(PermissionError):
        await douyin_tools.receive_poll(
            ctx, {"action": "tool_invoke", "binding": binding, "tool": "rm", "params": {}, "timeout": 20}
        )


def test_invoke_desktop_uses_relay_when_no_local_waiter(env, monkeypatch):
    monkeypatch.setattr(douyin_tools, "_relay_invoke", lambda b, t, p, to, ctx: {"success": True, "via": "relay"})
    assert douyin_tools._invoke_desktop("missing-binding", "start", {}, 10, {}) == {"success": True, "via": "relay"}
    monkeypatch.setattr(douyin_tools, "_relay_invoke", lambda *a: None)
    assert douyin_tools._invoke_desktop("missing-binding", "start", {}, 10, {})["code"] == "DESKTOP_OFFLINE"
