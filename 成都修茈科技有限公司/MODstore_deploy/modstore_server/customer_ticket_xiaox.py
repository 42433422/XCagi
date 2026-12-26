"""XiaoX's restricted review of support issues. Only server vocabulary can leave the host."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from modstore_server import customer_ticket_github as bridge
from modstore_server.customer_issue_delivery_contract import issue_resolution
from modstore_server.customer_issue_shared_repairs import (
    active_shared_repair,
    shared_repair_signature,
)
from modstore_server.customer_service_tools import audit, json_dumps, json_loads
from modstore_server.customer_ticket_intake_review import intake_dispatch_block_reason
from modstore_server.eventing import db_outbox
from modstore_server.models_cs import CustomerServiceAction as Action
from modstore_server.models_cs import CustomerServiceMessage, CustomerServiceTicket
from modstore_server.operational_errors import RECOVERABLE_ERRORS
from modstore_server.runtime_async import run_coro_sync

EVENT = db_outbox.XIAOX_ISSUE_EVENT
PRODUCER = "user-customer-service-officer"
# Never interpolate a matched substring, a model completion or a customer field.
_FEATURES = (
    "AI 市场",
    "自选模型",
    "浅色模式",
    "深色模式",
    "员工市场",
    "员工图谱",
    "用户客服",
    "智能对话",
    "工作台",
    "知识库",
    "产品管理",
    "客户管理",
    "出货单",
    "库存管理",
    "采购管理",
    "系统设置",
    "工单",
    "安装包",
    "下载页",
    "登录",
    "注册",
    "更新",
    "导出",
    "导入",
    "打印",
    "安装",
    "启动",
)
_SYMPTOMS = (
    "无法卸载",
    "看不见",
    "无法读取",
    "无法切换",
    "无法安装",
    "无法下载",
    "无法登录",
    "无法启动",
    "无法打开",
    "无法保存",
    "无法导出",
    "无法导入",
    "无法打印",
    "无法提交",
    "无法上传",
    "无法加载",
    "无法显示",
    "登录失败",
    "安装失败",
    "下载失败",
    "更新失败",
    "上传失败",
    "提交失败",
    "加载失败",
    "闪退",
    "崩溃",
    "白屏",
    "黑屏",
    "卡死",
    "空白",
    "无响应",
    "无反应",
    "超时",
    "报错",
    "失败",
)
_PRIVATE = re.compile(
    r"定制|专属|私有|客户专用|内部部署|私服|漏洞|越权|数据泄露|密钥|密码|令牌|token|secret",
    re.I,
)
_CONTACT = re.compile(
    r"@|(?<!\d)(?:\+?86[- ]?)?1[3-9](?:[- ]?\d){9}(?!\d)|\b\d{17}[0-9Xx]\b|"
    r"(?i:bearer\s+|(?:password|token|secret|api[_-]?key|密码|密钥)\s*[:=：]|https?://|/Users/|/home/)"
)


def enabled():
    return os.getenv("MODSTORE_XIAOX_AUTO_ISSUE") == "1"


def public_draft(ticket):
    if (
        ticket.intent != "product_issue"
        or ticket.status not in {"open", "processing"}
        or ticket.submitter_type != "customer"
        or intake_dispatch_block_reason(ticket)
        or ticket.subject_type not in ("", None, "host", "product")
        or ticket.subject_id
    ):
        return None
    evidence = json_loads(ticket.evidence_json, {})
    review = evidence.get("intake_review") or {}
    resolution = issue_resolution(ticket, evidence)
    if (
        not isinstance(review, dict)
        or review.get("disposition") != "actionable"
        or review.get("intent") != "product_issue"
        or evidence.get("issue_domain")
        not in {
            "software",
            "platform",
            "desktop",
            "website",
            "android",
            "fhd",
            "modstore",
        }
        or resolution["route"] != "shared_core"
        or resolution.get("repair_verified")
        or any(
            evidence.get(key)
            for key in (
                "target_mod_id",
                "delivery_managed_by",
                "shared_core_prerequisite",
                "runtime_mod_id",
            )
        )
    ):
        return None
    text = f"{ticket.title} {ticket.summary}".replace("没法", "无法").replace("不能", "无法")
    if _PRIVATE.search(text):
        return None
    text = re.sub(r"(?:请|帮我)?(?:提交|创建|新建)工单", "", text)
    feature = next(
        (s for s in _FEATURES if s.lower().replace(" ", "") in text.lower().replace(" ", "")),
        None,
    )
    symptom = next((s for s in _SYMPTOMS if s in text), None)
    if not feature or not symptom:
        return None
    area = {
        "website": "官网",
        "android": "Android 客户端",
        "desktop": "桌面端",
        "modstore": "市场",
    }.get(evidence.get("issue_domain"), "XCAGI")
    if feature == "自选模型" and symptom == "看不见" and "浅色模式" in text:
        symptom = "浅色模式下文字不可见"
    title = f"[{area}] {feature} · {symptom}"
    body = (
        f"收到产品问题反馈，尚待复现。\n\n涉及功能：{feature}\n反馈现象：{symptom}\n"
        f"建议核查：在隔离测试环境中使用{area}的{feature}功能，检查能否复现上述现象。\n"
        "验收条件：原操作可正常完成，补充回归测试并在发布版本中复测。"
    )
    return {"title": title, "body": body}


def _snapshot(ticket):
    # Internal routing progress mutates resolution; validate current eligibility
    # again when publishing, independently of these original report fields.
    evidence = json_loads(ticket.evidence_json, {})
    return hashlib.sha256(
        json_dumps(
            [
                ticket.id,
                ticket.user_id,
                ticket.ticket_no,
                ticket.summary,
                ticket.title,
                {
                    key: evidence.get(key)
                    for key in (
                        "issue_domain",
                        "intake_review",
                        "source",
                        "source_ref",
                        "git_sha",
                        "product_version",
                        "installed_version",
                        "work_order_id",
                        "target_mod_id",
                    )
                },
            ]
        ).encode()
    ).hexdigest()


def enqueue(db, ticket):
    if not enabled() or ticket.intent != "product_issue":
        return
    db.flush()
    digest = _snapshot(ticket)
    db_outbox.enqueue(
        db, EVENT, digest, {"ticket_id": ticket.id, "digest": digest}, producer=PRODUCER
    )


async def _review(draft, digest):
    from modstore_server.services.llm import (
        chat_dispatch_via_platform_only,
        resolve_platform_bench_llm,
    )

    provider, model = resolve_platform_bench_llm()
    if not provider or not model:
        return None
    prompt = (
        "你是小X，负责审核用户客服提交的 GitHub 公开技术摘要。"
        "仅在属于通用产品、功能和故障明确、不含客户资料或安全细节、没有虚构复现结论时批准。"
        "不确定则拒绝。只输出 JSON，字段为 digest（照抄摘要指纹）、approve（布尔值）。"
    )
    response = await asyncio.wait_for(
        chat_dispatch_via_platform_only(
            provider,
            model,
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json_dumps({**draft, "digest": digest})},
            ],
            max_tokens=768,
            require_json=True,
            allow_fallback=False,
        ),
        timeout=12,
    )
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    raw = (
        response.get("content")
        or response.get("text")
        or (response.get("message") or {}).get("content")
    )
    decision = json.loads(raw)
    if (
        not isinstance(decision, dict)
        or set(decision) != {"approve", "digest"}
        or decision["digest"] != digest
        or type(decision["approve"]) is not bool
    ):
        return None
    return decision["approve"]


def _log(db, ticket, outcome, **detail):
    audit(
        db,
        event_type="xiaox.issue_review",
        ticket_id=ticket.id,
        actor_type="xiaox",
        detail={"outcome": outcome, "employee": PRODUCER, **detail},
    )


def _duplicate(db, ticket, repository):
    """Share only identical reports with matching build and version, across workers."""
    signature = shared_repair_signature(ticket)
    if not signature:
        return None
    key = "github.signature:" + hashlib.sha256(f"{repository}:{signature}".encode()).hexdigest()
    try:
        with db.begin_nested():
            db.add(
                Action(
                    ticket_id=ticket.id,
                    user_id=ticket.user_id,
                    action_type="github.signature",
                    idempotency_key=key,
                    status="completed",
                    target_type="github",
                )
            )
            db.flush()
        return None
    except IntegrityError:
        owner = db.query(Action).filter_by(idempotency_key=key).one()
        if owner.ticket_id == ticket.id:
            return None
        row = bridge._actions(db, owner.ticket_id).first()
        if (
            not row
            or row.status != "completed"
            or json_loads(row.request_json, {}).get("operator") != "xiaox"
        ):
            raise ValueError("pending original receipt")
        return json_loads(row.result_json, {})["number"]


def dispatch(record):
    if not enabled():
        return {"ok": False, "message": "小X自动发布已停用"}
    if record.producer != PRODUCER or record.event_name != EVENT:
        return {"ok": True, "skipped": True}
    data = record.payload
    if record.aggregate_id != data.get("digest") or type(data.get("ticket_id")) is not int:
        return {"ok": True, "skipped": True}
    retry = {"ok": False, "message": "小X审核或发布回执暂不可用"}
    with db_outbox.get_session_factory()() as db:
        ticket = db.get(CustomerServiceTicket, data["ticket_id"])
        if (
            not ticket
            or _snapshot(ticket) != data["digest"]
            or bridge._actions(db, ticket.id).first()
        ):
            return {"ok": True, "skipped": True}
        draft = public_draft(ticket)
        if not draft or active_shared_repair(db, ticket):
            _log(db, ticket, "internal_only")
            db.commit()
            return {"ok": True, "skipped": True}
        config = bridge.configuration()
        if not config["configured"] or not os.getenv("MODSTORE_GITHUB_REPOSITORY", "").strip():
            _log(db, ticket, "github_unconfigured")
            db.commit()
            return retry
        digest = hashlib.sha256(json_dumps([config["repository"], draft]).encode()).hexdigest()
        db.rollback()
        try:
            approved = run_coro_sync(_review(draft, digest))
        except RECOVERABLE_ERRORS:
            approved = None
        db.refresh(ticket, with_for_update=True)
        if (
            _snapshot(ticket) != data["digest"]
            or public_draft(ticket) != draft
            or bridge._actions(db, ticket.id).first()
            or active_shared_repair(db, ticket)
            or not enabled()
            or bridge.configuration()["repository"] != config["repository"]
        ):
            return {"ok": True, "skipped": True}
        if approved is not True:
            _log(
                db,
                ticket,
                "held" if approved is False else "unavailable",
                digest=digest,
            )
            db.commit()
            return retry if approved is None else {"ok": True, "skipped": True}
        try:
            bridge._legacy_guard(db, ticket)
            duplicate = _duplicate(db, ticket, config["repository"])
            _log(db, ticket, "approved", digest=digest)
            request = {
                **draft,
                "repository": config["repository"],
                "operator": "xiaox",
                "digest": digest,
                "body": draft["body"] + "\n\n" + bridge._marker(ticket),
            }
            if duplicate:
                request["reuse_number"] = duplicate
            row, claimed = bridge._claim(db, ticket, bridge.ISSUE_ACTION, "issue", request)
            if claimed:
                if duplicate:
                    bridge._link(db, ticket, row, None, {"number": duplicate})
                else:
                    bridge._send_issue(db, ticket, row, None, request)
        except (HTTPException, ValueError):
            return retry
        return {"ok": True}


def notify(db, ticket, number, state):
    if intake_dispatch_block_reason(ticket):
        return
    note = {
        "open": "已登记技术问题，正在等待修复验证。",
        "closed": "技术问题已关闭，仍需核对发布版本和实际修复效果。",
        "reopened": "技术问题已重新打开，继续跟进。",
    }[state]
    db.add(
        CustomerServiceMessage(
            session_id=ticket.session_id,
            ticket_id=ticket.id,
            user_id=ticket.user_id,
            role="assistant",
            content=f"工单 {ticket.ticket_no} 关联的技术问题 #{number}，{note}",
            payload_json=json_dumps({"origin": "issue_progress"}),
        )
    )


def customer_progress(db, tickets):
    """Project only states from completed receipts for already authorized customer rows."""
    owners = {t.id: t.user_id for t in tickets if not intake_dispatch_block_reason(t)}
    if not owners:
        return {}
    progress = {}
    rows = db.query(Action).filter(
        Action.ticket_id.in_(owners),
        Action.action_type == bridge.ISSUE_ACTION,
        Action.status == "completed",
    )
    for row in rows:
        if (
            owners[row.ticket_id] != row.user_id
            or json_loads(row.request_json, {}).get("operator") != "xiaox"
        ):
            continue
        receipt = json_loads(row.result_json, {})
        state = receipt.get("state", "open")
        if type(receipt.get("number")) is int and state in ("open", "closed"):
            progress[row.ticket_id] = state
    return progress


def sync_progress(limit=5):
    """Poll only XiaoX receipts, without copying GitHub free text or closing customer tickets."""
    if not enabled():
        return
    config = bridge.configuration()
    if not config["configured"] or not os.getenv("MODSTORE_GITHUB_REPOSITORY", "").strip():
        return
    with db_outbox.get_session_factory()() as db:
        cutoff = datetime.now(UTC) - timedelta(minutes=10)
        ids = (
            db.query(Action.id)
            .join(CustomerServiceTicket, Action.ticket_id == CustomerServiceTicket.id)
            .filter(
                Action.action_type == bridge.ISSUE_ACTION,
                Action.status.in_(("dispatching", "unknown", "completed")),
                Action.request_json.contains('"xiaox"'),
                Action.updated_at < cutoff,
                CustomerServiceTicket.status.in_(("open", "processing", "awaiting_customer")),
            )
            .order_by(Action.updated_at)
            .limit(limit)
            .all()
        )
        for (row_id,) in ids:
            row = (
                db.query(Action)
                .filter(Action.id == row_id, Action.updated_at < cutoff)
                .with_for_update(skip_locked=True)
                .populate_existing()
                .first()
            )
            if not row:
                continue
            try:
                _check_receipt(db, row, config)
            except HTTPException:
                db.rollback()
                db.query(Action).filter_by(id=row_id).update({"updated_at": datetime.now(UTC)})
            db.commit()


def _check_receipt(db, row, config):
    request = json_loads(row.request_json, {})
    ticket = db.get(CustomerServiceTicket, row.ticket_id)
    row.updated_at = datetime.now(UTC)
    if (
        request.get("operator") != "xiaox"
        or request["repository"] != config["repository"]
        or intake_dispatch_block_reason(ticket)
    ):
        return
    if row.status != "completed":
        if request.get("reuse_number"):
            bridge._link(db, ticket, row, None, {"number": request["reuse_number"]})
        else:
            bridge._recover_issue(db, ticket, row, None)
        return
    receipt = json_loads(row.result_json, {})
    number = receipt["number"]
    issue = bridge.github("GET", f"/repos/{config['repository']}/issues/{number}")
    state = issue.get("state")
    if (
        issue.get("number") != number
        or issue.get("pull_request")
        or state not in ("open", "closed")
    ):
        return
    if state != receipt.get("state", "open"):
        notify(db, ticket, number, "reopened" if state == "open" else "closed")
        row.result_json = json_dumps({**receipt, "state": state})
