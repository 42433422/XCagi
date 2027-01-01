"""Inspect original brief handoffs and retain host reports without declaring execution."""

from __future__ import annotations

import json

from fastapi import HTTPException

from modstore_server.db.employee_ops import PendingBriefTask
from modstore_server.services.employee import handoff_digest


def brief_detail(row):
    # The producer validates its own persisted contract; never accept a browser copy.
    try:
        from modstore_server.brief_escalation import read_handoff
    except ImportError as exc:
        raise HTTPException(503, "市场 brief 交接生产方尚未接入") from exc

    try:
        handoff = read_handoff(row)
    except (ValueError, TypeError, KeyError):
        raise HTTPException(409, "原待办交接合同损坏，需核对") from None
    # read_handoff validates the exact source, canonical task and approval contract.
    if not handoff or handoff["requires_reconciliation"] is not False:
        raise HTTPException(409, "原待办已变化或需要核对")
    result = json.loads(row.dispatched_result_json)
    return {
        "source_record": handoff["source_record"],
        "version": handoff_digest([row.status, row.task_brief, row.payload_json, handoff]),
        "handoff": handoff,
        "business_context": {"task_brief": row.task_brief},
        "host_report": result.get("management_host_report"),
        "host_claim": result.get("management_host_claim"),
        "execution_authorized": False,
    }


def _original(db, record_id, body):
    row = db.get(PendingBriefTask, record_id)
    if row is None:
        raise HTTPException(404, "待办不存在")
    detail = brief_detail(row)
    if any(body.get(k) != detail[k] for k in ("version", "source_record")):
        raise HTTPException(409, "原待办版本不符")
    return row, detail


def claim_brief(db, record_id: int, body: dict, actor_id: int):
    row, detail = _original(db, record_id, body)
    key = body.get("host_key")
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise HTTPException(409, "交接身份不符")
    if detail["host_claim"] or detail["host_report"]:
        raise HTTPException(409, "已有接手记录，请核对原任务，禁止重新派发")
    document = json.loads(row.dispatched_result_json or "{}")
    document["management_host_claim"] = {"actor_id": actor_id, "host_key": key}
    _save(db, row, document)
    return {"claimed": True, "task_id": detail["handoff"]["task_id"]}


def record_host_report(db, record_id: int, body: dict, actor_id: int):
    row, detail = _original(db, record_id, body)
    if detail["host_claim"] != {"actor_id": actor_id, "host_key": body.get("host_key")}:
        raise HTTPException(409, "宿主接手身份不符")
    report = body.get("report")
    if (
        not isinstance(report, dict)
        or set(report) != {"task_id", "run_id", "host_status"}
        or report.get("task_id") != detail["handoff"]["task_id"]
        or not isinstance(report.get("run_id"), str)
        or not 0 < len(report["run_id"]) <= 128
        or report.get("host_status") not in (
            "queued", "running", "waiting_user", "waiting_approval", "completed",
            "failed", "cancelled", "blocked", "paused",
        )
    ):
        raise HTTPException(422, "无效的宿主上报")
    previous = detail["host_report"]
    if previous and (
        previous.get("actor_id") != actor_id
        or previous.get("run_id") != report["run_id"]
        or previous.get("task_id") != report["task_id"]
    ):
        raise HTTPException(409, "原待办已由另一宿主记录接手")
    if previous and previous.get("host_status") in {"completed", "failed", "cancelled"}:
        if any(previous.get(key) != value for key, value in report.items()):
            raise HTTPException(409, "终态回执不能回拨或重放")
    # A host report cannot close the business order or prove tool execution.
    saved = {**report, "actor_id": actor_id, "verification": "requires_reconciliation"}
    document = json.loads(row.dispatched_result_json or "{}")
    document["management_host_report"] = saved
    _save(db, row, document)
    return {
        "source_record": detail["source_record"],
        "host_report": saved,
        "business_completed": False,
    }


def _save(db, row, document):
    from modstore_server.brief_escalation import unchanged

    updated = unchanged(db, PendingBriefTask, row).update(
        {"dispatched_result_json": json.dumps(document, ensure_ascii=False)}, synchronize_session=False
    )
    if updated != 1:
        db.rollback()
        raise HTTPException(409, "待办被并发修改，请读取原回执")
    db.commit()
