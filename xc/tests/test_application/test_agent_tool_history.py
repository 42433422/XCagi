from __future__ import annotations

import json
import logging

import pytest

from app.application import agent_tool_lifecycle as service
from app.application.agent_tool_lifecycle import Actor
from tests.fixtures.agent_tool_lifecycle_support import (
    _base_body,
)


def test_shared_receipts_have_detached_public_and_audit_views():
    from app.application.agent_orchestrator.tool_permission import redact
    from app.application.agent_runtime.public_result import public_runtime_result

    row = {"_id": 3, "value": "sK-example", "goal_coverage": {"errors": ["private"]}}
    source = [row, row]
    public = public_runtime_result(source)
    assert public == [{"value": "***", "goal_coverage": {}}] * 2
    assert public[0] is not public[1] and redact(source)[0]["_id"] == 3
    assert row["goal_coverage"]["errors"] == ["private"]
    source.append(source)
    with pytest.raises(RecursionError):
        redact(source)


def test_audit_keeps_private_detail_out_of_application_logs(caplog):
    caplog.set_level(logging.INFO, logger=service.logger.name)
    with service.sqlite3.connect(":memory:") as conn:
        conn.executescript(service._DDL)
        service._audit(
            conn,
            Actor("admin-1", "admin", None, 1),
            "validate",
            None,
            {"note": "private customer detail", "api_key": "fixture-value"},
        )
        detail = json.loads(conn.execute("SELECT detail_json FROM events").fetchone()[0])
    assert "agent_tool_event kind=validate" in caplog.text
    assert "private customer detail" not in caplog.text
    assert "fixture-value" not in caplog.text
    assert detail == {"note": "private customer detail", "api_key": "[redacted]"}


def test_tool_history_pages_keep_all_records_and_tenant_scope(tmp_path):
    service.reset_for_tests(str(tmp_path / "history.sqlite3"))
    actor = Actor("admin-1", "admin", None, 1)
    foreign = Actor("admin-2", "admin", None, 2)
    try:
        tool = service.create_tool(actor, _base_body("history_tool"))
        service.create_tool(foreign, _base_body("foreign_tool"))
        for index in range(5):
            tool = service.update_tool(
                actor,
                tool["id"],
                {"name": f"Revision {index}", "expected_version": tool["version_no"]},
            )
        service.publish_tool(actor, tool["id"], {"scope": "tenant"})
        for index in range(5):
            service.invoke_tool(actor, tool["id"], {"arguments": {"name": f"Call {index}"}})
        pages = [
            service.get_tool(actor, tool["id"], {"page": page, "page_size": 3}) for page in (1, 2)
        ]
        assert [page["history_page"] for page in pages] == [1, 2]
        assert all(page["versions_total"] == 6 and page["calls_total"] == 5 for page in pages)
        versions = [item["id"] for page in pages for item in page["versions"]]
        calls = [item["id"] for page in pages for item in page["calls"]]
        assert len(set(versions)) == len(versions) == 6
        assert len(set(calls)) == len(calls) == 5
        assert [
            call["id"] for call in service.calls_for(actor, tool["id"], page=2, page_size=3)
        ] == calls[3:]
        first = service.list_audit(actor, query={"page_size": 3})
        events = [
            item
            for page in range(1, (first["total"] + 2) // 3 + 1)
            for item in service.list_audit(actor, query={"page": page, "page_size": 3})["events"]
        ]
        assert len({item["id"] for item in events}) == len(events) == first["total"]
        assert all(item["tool_id"] == tool["id"] for item in events)
        with pytest.raises(service.ToolLifecycleError, match="分页"):
            service.list_audit(actor, query={"page_size": 101})
    finally:
        service.reset_for_tests(None)


def test_call_pages_keep_append_order_for_calls_in_the_same_second(tmp_path, monkeypatch):
    from types import SimpleNamespace

    service.reset_for_tests(str(tmp_path / "same-second.sqlite3"))
    actor = Actor("admin-1", "admin", None, 1)
    try:
        tool = service.create_tool(actor, _base_body("call_pages"))
        service.publish_tool(actor, tool["id"], {"scope": "tenant"})
        ids = iter(("b", "c", "a"))
        monkeypatch.setattr(service.uuid, "uuid4", lambda: SimpleNamespace(hex=next(ids)))
        monkeypatch.setattr(
            service, "_now", lambda: ("2026-11-06T00:00:00Z", "2026-11-06T08:00:00+08:00")
        )
        for _ in range(2):
            service.invoke_tool(actor, tool["id"], {"arguments": {"name": "same-second"}})
        assert service.calls_for(actor, tool["id"], page=1, page_size=1)[0]["id"] == "b"
        service.invoke_tool(actor, tool["id"], {"arguments": {"name": "late-append"}})
        assert service.calls_for(actor, tool["id"], page=2, page_size=1)[0]["id"] == "c"
        assert service.calls_for(actor, tool["id"], page=3, page_size=1)[0]["id"] == "a"
    finally:
        service.reset_for_tests(None)


def test_registry_initialization_and_cache_follow_configured_database(tmp_path, monkeypatch):
    from app.application import agent_tool_registry_store as store

    monkeypatch.setattr(store, "_DB_OVERRIDE", None)
    monkeypatch.setattr(store, "_SCHEMA_READY", None)
    monkeypatch.setattr(store, "_CACHE", type(store._CACHE)())
    for name in ("first", "second", "first"):
        monkeypatch.setenv("XCAGI_AGENT_TOOL_DB", str(tmp_path / f"{name}.sqlite3"))
        connection = store._connect()
        try:
            assert connection.execute("SELECT COUNT(*) FROM tools").fetchone()[0] == 0
        finally:
            connection.close()
        assert store._cached(("same-tool",), lambda: {"database": name}) == {"database": name}

def test_existing_tool_history_database_gets_tenant_pagination_index(tmp_path):
    from app.application import agent_tool_registry_store as store
    from app.application.agent_tool_history import read_calls

    path = str(tmp_path / "legacy-history.sqlite3")
    store.reset_for_tests(path)
    actor = Actor("admin-1", "admin", None, 1)
    foreign = Actor("admin-2", "admin", None, 2)
    try:
        conn = store._connect()
        try:
            conn.execute("DROP INDEX idx_calls_tool_tenant")
            conn.executemany(
                "INSERT INTO calls (id,tenant_id,tool_id,version_id,definition_json,"
                "args_json,status,actor_id,started_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    (
                        str(i), 1 if i % 2 == 0 else 2,
                        "target" if i % 2 == 0 else "other", "v",
                        "{}", "{}", "completed", "admin-1", str(2000 - i),
                    )
                    for i in range(2000)
                ),
            )
            conn.execute("ANALYZE")
            before = [read_calls(conn, actor, "target", p, 100) for p in (1, 2)]
        finally:
            conn.close()
        # Simulate opening the existing registry with the new DDL after restart.
        store.reset_for_tests(path)
        conn = store._connect()
        try:
            conn.execute("ANALYZE")
            indexes = {row["name"] for row in conn.execute("PRAGMA index_list(calls)")}
            assert "idx_calls_tool_tenant" in indexes
            assert "idx_calls_tool" in indexes
            after = [read_calls(conn, actor, "target", p, 100) for p in (1, 2)]
            assert after == before
            assert after[0][1] == 1000
            assert [row["id"] for row in after[0][0]][:3] == ["0", "2", "4"]
            assert read_calls(conn, foreign, "target", 1, 100) == ([], 0)
            count_plan = " ".join(
                row["detail"] for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM calls "
                    "WHERE tenant_id=? AND tool_id=?", (1, "target")
                )
            )
            page_plan = " ".join(
                row["detail"] for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT id,version_id,definition_json,args_json,"
                    "status,started_at FROM calls WHERE tenant_id=? AND tool_id=? "
                    "ORDER BY rowid ASC LIMIT ? OFFSET ?", (1, "target", 100, 0)
                )
            )
            assert "COVERING INDEX idx_calls_tool_tenant" in count_plan
            assert "idx_calls_tool_tenant" in page_plan
            assert "TEMP B-TREE" not in page_plan
        finally:
            conn.close()
    finally:
        store.reset_for_tests(None)
