"""GitHub adapter for customer repairs; ticket ownership and acceptance stay here."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from modstore_server.api.deps import get_db, require_admin
from modstore_server.customer_service_tools import (
    audit,
    build_action,
    json_dumps,
    json_loads,
)
from modstore_server.models import User
from modstore_server.models_cs import CustomerServiceAction, CustomerServiceTicket

router = APIRouter()
ISSUE_ACTION = "github.issue"
RUN_ACTION = "github.run"
CLOSE_ACTION = "github.issue.close"


def public_incident(payload):
    workspace = payload["github_workspace"]
    return {
        **{key: payload.get(key) for key in ("scope", "issue_domain", "intent", "source")},
        "title": workspace["public_title"],
        "summary": workspace["public_summary"],
    }


def configuration():
    repo = os.environ.get("MODSTORE_GITHUB_REPOSITORY", "42433422/XCMAX").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise HTTPException(503, "GitHub 仓库配置无效")
    return {
        "repository": repo,
        "url": f"https://github.com/{repo}",
        "configured": bool(os.environ.get("MODSTORE_GITHUB_TOKEN", "").strip()),
        "executor": "现有 AI 员工 → Para · GitHub Actions",
        "para_configured": all(
            os.environ.get(key, "").strip()
            for key in (
                "MODSTORE_PARA_GITHUB_DEVICE_ID",
                "MODSTORE_PARA_GITHUB_API_BASE",
                "MODSTORE_PARA_GITHUB_AUTH_TOKEN",
            )
        ),
    }


def github(method, path, body=None):
    token = os.environ.get("MODSTORE_GITHUB_TOKEN", "").strip()
    if not token:
        raise HTTPException(503, "尚未配置服务端 GitHub 连接")

    def request(verb, endpoint, payload=None):
        return httpx.request(
            verb,
            "https://api.github.com" + endpoint,
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=25,
            follow_redirects=False,
        )

    try:
        # Resolve transferred repositories on a read. Never replay an Issue POST.
        issues = re.fullmatch(
            r"(/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(/issues(?:/.*|[?].*)?)", path
        )
        if issues and method in ("GET", "POST"):
            base, suffix = issues.groups()
            response = request("GET", base if method == "POST" else path)
            if response.status_code == 301:
                expected = "" if method == "POST" else suffix.split("?", 1)[0]
                moved = re.fullmatch(
                    r"https://api[.]github[.]com/repositories/([1-9][0-9]*)" + re.escape(expected),
                    response.headers.get("location", "").split("?", 1)[0],
                )
                if not moved:
                    raise HTTPException(502, "GitHub 仓库迁移地址无法核实")
                metadata = request("GET", "/repositories/" + moved.group(1))
                metadata.raise_for_status()
                repo = metadata.json()
                name = repo.get("full_name", "") if isinstance(repo, dict) else ""
                if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name) or str(
                    repo.get("id")
                ) != moved.group(1):
                    raise HTTPException(502, "GitHub 仓库迁移身份不一致")
                path = "/repos/" + name + suffix
                if method == "GET":
                    response = request("GET", path)
            else:
                response.raise_for_status()
            if method == "POST":
                response = request(method, path, body)
        else:
            response = request(method, path, body)
        response.raise_for_status()
        return response.json() if response.content else {}
    except (httpx.HTTPError, ValueError) as exc:
        # Never return upstream bodies, request headers, or customer data in errors.
        code = getattr(getattr(exc, "response", None), "status_code", None)
        raise HTTPException(502, f"GitHub 请求未确认（{code or '连接中断'}），请查询回执") from exc


def _ticket(db, ticket_id, *, mutable=False):
    ticket = db.get(CustomerServiceTicket, ticket_id)
    if not ticket:
        raise HTTPException(404, "工单不存在")
    from modstore_server.customer_issue_delivery_contract import issue_resolution

    evidence = json_loads(ticket.evidence_json, {})
    route = issue_resolution(ticket, evidence)["route"]
    prerequisite = evidence.get("shared_core_prerequisite")
    pending_host = (
        route == "private_mod"
        and isinstance(prerequisite, str)
        and bool(prerequisite.strip())
        and not evidence.get("shared_core_prerequisite_release")
        and ticket.intent in {"product_issue", "custom_delivery"}
    )
    if not pending_host and (ticket.intent != "product_issue" or route != "shared_core"):
        raise HTTPException(
            409, "客户专属 Mod 保留在原交付流程；仅待发布宿主前置修复可提交公开摘要"
        )
    if mutable and ticket.status not in {"open", "processing"}:
        raise HTTPException(409, "已结束工单不能发起修复")
    return ticket


def _actions(db, ticket_id, kind=ISSUE_ACTION):
    return db.query(CustomerServiceAction).filter_by(ticket_id=ticket_id, action_type=kind)


def _receipt(row):
    return (
        {"status": row.status, **json_loads(row.result_json, {}), "error": row.error}
        if row
        else None
    )


def _claim(db, ticket, kind, target, request, owner_row=None):
    try:
        if owner_row is not None:
            updated = (
                db.query(CustomerServiceAction)
                .filter_by(id=owner_row.id, lock_version=owner_row.lock_version)
                .update(
                    {"lock_version": owner_row.lock_version + 1},
                    synchronize_session=False,
                )
            )
            if not updated:
                db.rollback()
                raise HTTPException(409, "另一请求正在派工，请刷新回执")
        row = build_action(
            db,
            ticket_id=ticket.id,
            user_id=ticket.user_id,
            action_type=kind,
            target_type="github",
            target_id=target,
            request=request,
        )
        # Flush and claim in one transaction. Never strand a pending POST on restart.
    except IntegrityError:
        db.rollback()
        row = _actions(db, ticket.id, kind).filter_by(target_id=target).one()
    if json_loads(row.request_json, {}) != request:
        raise HTTPException(409, "已有提交内容，请先查询原回执")
    claimed = (
        db.query(CustomerServiceAction)
        .filter_by(id=row.id, status="pending")
        .update({"status": "dispatching"}, synchronize_session=False)
    )
    if owner_row is None:
        db.commit()
    db.refresh(row)
    return row, bool(claimed)


def _record(db, row, user, result, status="completed", error=""):
    row.status, row.result_json, row.error = status, json_dumps(result), error
    audit(
        db,
        event_type=row.action_type,
        detail={"status": status, **result},
        actor=user,
        actor_type="xiaox" if user is None else "admin",
        ticket_id=row.ticket_id,
    )
    db.commit()
    return _receipt(row)


def _marker(ticket):
    digest = hashlib.sha256(
        f"{configuration()['repository']}:{ticket.ticket_no}".encode()
    ).hexdigest()
    return f"<!-- xcmax-repair:{digest} -->"


def _link(db, ticket, row, user, issue):
    repo = json_loads(row.request_json, {})["repository"]
    number = int(issue["number"])
    result = {"number": number, "url": f"https://github.com/{repo}/issues/{number}"}
    from modstore_server.db.work_orders import WorkOrderEvent
    from modstore_server.work_order_api import _customer_view

    wo_id = json_loads(ticket.evidence_json, {}).get("work_order_id", "")
    owner = db.get(User, ticket.user_id)
    view = _customer_view(db, wo_id, owner) if wo_id and owner else None
    if view and not view.get("issue_number"):
        db.add(
            WorkOrderEvent(
                wo_id=wo_id,
                event="github_linked",
                source="ticket_github",
                ref=json_dumps({"issue_number": number, "issue_url": result["url"]}),
            )
        )
    if json_loads(row.request_json, {}).get("operator") == "xiaox":
        from modstore_server.customer_ticket_xiaox import notify

        notify(db, ticket, number, "open")
    return _record(db, row, user, result)


def _legacy_guard(db, ticket):
    from modstore_server.customer_ticket_execution import _current_claim, _receipts

    evidence = json_loads(ticket.evidence_json, {})
    _, claim = _current_claim(db, ticket, evidence.get("resolution") or {})
    if claim and (
        claim.get("continuation_pending")
        or not claim.get("ok")
        or any(r.get("requires_reconciliation") or not r.get("completed") for r in _receipts(claim))
    ):
        raise HTTPException(409, "原执行任务尚未核销，请先查询原任务，避免重复修复")


class PublicIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=5, max_length=180)
    body: str = Field(min_length=30, max_length=10000)
    confirm_public: bool = False


class StartRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID


class CloseTechnicalIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_issue_number: int = Field(gt=0)
    confirm_close: bool = False


@router.get("/github/workspace")
def workspace(db: Session = Depends(get_db), user: User = Depends(require_admin)):
    rows = (
        db.query(CustomerServiceAction, CustomerServiceTicket)
        .join(
            CustomerServiceTicket,
            CustomerServiceTicket.id == CustomerServiceAction.ticket_id,
        )
        .filter(CustomerServiceAction.action_type == ISSUE_ACTION)
        .order_by(CustomerServiceAction.id.desc())
        .limit(100)
        .all()
    )
    from modstore_server.para_github_runner import publisher_capability

    config = configuration()
    return {
        **config,
        "publisher_capability": publisher_capability(),
        "xiaox_auto_issue_enabled": os.getenv("MODSTORE_XIAOX_AUTO_ISSUE") == "1",
        "items": [
            {
                "ticket_id": t.id,
                "title": t.title,
                "ticket_status": t.status,
                "issue": _receipt(a),
            }
            for a, t in rows
        ],
    }


@router.post("/tickets/{ticket_id}/github")
def publish(
    ticket_id: int,
    body: PublicIssue,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    ticket = _ticket(db, ticket_id, mutable=True)
    from modstore_server.customer_ticket_xiaox import _CONTACT

    if _CONTACT.search(body.title + "\n" + body.body):
        raise HTTPException(422, "请先移除联系方式、凭据、链接和本地路径")
    if not body.confirm_public:
        raise HTTPException(422, "请确认公开技术摘要，不包含客户身份、凭据或附件")
    config = configuration()
    if not config["configured"]:
        raise HTTPException(503, "尚未配置服务端 GitHub 连接")
    request = {
        "repository": config["repository"],
        "title": body.title,
        "body": body.body + "\n\n" + _marker(ticket),
    }
    # One durable issue receipt per original ticket, including uncertain POST outcomes.
    existing = _actions(db, ticket.id).first()
    if existing:
        return _receipt(existing)
    row, claimed = _claim(db, ticket, ISSUE_ACTION, "issue", request)
    if not claimed:
        return _receipt(row)
    return _send_issue(db, ticket, row, user, request)


def _send_issue(db, ticket, row, user, request):
    try:
        issue = github(
            "POST",
            f"/repos/{request['repository']}/issues",
            {"title": request["title"], "body": request["body"]},
        )
        if (
            not isinstance(issue, dict)
            or type(issue.get("number")) is not int
            or issue["number"] <= 0
        ):
            raise HTTPException(502, "GitHub 未返回有效编号")
        return _link(db, ticket, row, user, issue)
    except HTTPException:
        _record(db, row, user, {}, "unknown", "提交结果未确认，请查询回执；不会自动重复创建")
        raise


@router.post("/tickets/{ticket_id}/github/reconcile")
def reconcile(ticket_id: int, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    ticket = _ticket(db, ticket_id)
    row = _actions(db, ticket.id).first()
    if not row:
        raise HTTPException(409, "尚无提交回执")
    _recover_issue(db, ticket, row, user)
    return detail(ticket_id, db, user)


def _recover_issue(db, ticket, row, user):
    request = json_loads(row.request_json, {})
    repo = request["repository"]
    if row.status != "completed":
        marker = request["body"].splitlines()[-1]
        found: list[dict[str, Any]] = []
        for page in range(1, 11):
            issues = github(
                "GET",
                f"/repos/{repo}/issues?state=all&sort=created&direction=desc&per_page=100&page={page}",
            )
            found.extend(
                i for i in issues if not i.get("pull_request") and marker in (i.get("body") or "")
            )
            if len(issues) < 100:
                break
        if len(found) != 1:
            raise HTTPException(409, "未找到唯一 Issue 回执，保留原记录等待核对")
        _link(db, ticket, row, user, found[0])


def _inbox(db, run):
    from modstore_server.models import IncidentInbox

    event_key = json_loads(run.result_json, {}).get("event_key", "") if run else ""
    key = hashlib.sha256(
        f"ops.intake.customer_ticket:customer-issue-intake:{event_key}".encode()
    ).hexdigest()
    return db.get(IncidentInbox, key) if event_key else None


def _settled(claim, receipts):
    """A failed attempt is not terminal until its recovery and receipts settle."""
    if claim.get("continuation_pending") or any(
        intent.get("state") not in {"completed", "receipt_recorded"}
        for intent in (claim.get("follow_up_intents") or {}).values()
    ):
        return False
    if any(
        r.get("requires_reconciliation")
        or r.get("state") not in {"completed", "failed", "cancelled", "rejected"}
        for r in receipts
    ):
        return False
    handled = claim.get("failure_handled_attempts") or []
    return bool(claim.get("team")) and all(
        row.get("status") in {"completed", "cancelled", "rejected"}
        or (row.get("status") in {"failed", "handler_failed"} and row.get("attempt_id") in handled)
        for row in claim["team"]
    )


def _execution(db, run):
    from modstore_server.customer_issue_delivery_contract import role_progress_state
    from modstore_server.customer_ticket_execution import _receipts
    from modstore_server.models import IncidentEvent

    result = _receipt(run)
    if not run:
        return None, []
    inbox = _inbox(db, run)
    event = db.get(IncidentEvent, inbox.incident_event_id) if inbox else None
    claim = json_loads(event.payload_json, {}).get("_team_claim", {}) if event else {}
    jobs = [
        {
            "name": r.get("role"),
            "employee_id": r.get("employee_id"),
            "status": role_progress_state(r),
            "conclusion": "success" if r.get("ok") else None,
        }
        for r in claim.get("team", [])
    ]
    if jobs:
        receipts = _receipts(claim)
        settled = _settled(claim, receipts)
        failed = any(j["status"] in {"failed", "cancelled", "rejected"} for j in jobs)
        result.update(
            execution_status=(
                "completed" if settled and (claim.get("ok") or failed) else "in_progress"
            ),
            conclusion="success" if claim.get("ok") else "failure" if failed else None,
            event_id=event.id,
            receipts=receipts,
        )
    return result, jobs


@router.get("/tickets/{ticket_id}/github")
def detail(ticket_id: int, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    ticket = _ticket(db, ticket_id)
    row = _actions(db, ticket.id).first()
    run = _actions(db, ticket.id, RUN_ACTION).order_by(CustomerServiceAction.id.desc()).first()
    execution, jobs = _execution(db, run)
    closure = (
        _actions(db, ticket.id, CLOSE_ACTION).order_by(CustomerServiceAction.id.desc()).first()
    )
    result = {
        **configuration(),
        "issue": _receipt(row),
        "technical_close": _receipt(closure),
        "run": execution,
        "jobs": jobs,
        "pulls": [],
    }
    if row and row.status == "completed":
        original = json_loads(row.request_json, {})
        repo = original["repository"]
        number = json_loads(row.result_json, {})["number"]
        result.update(repository=repo, url=f"https://github.com/{repo}")
        original_body = original.get("body")
        if isinstance(original_body, str) and isinstance(original.get("title"), str):
            public_body, separator, marker = original_body.rpartition("\n\n")
            if separator and re.fullmatch(r"<!-- xcmax-repair:[0-9a-f]{64} -->", marker):
                result["issue"]["public_content_sha256"] = hashlib.sha256(
                    json.dumps(
                        [original["title"], public_body], ensure_ascii=False, separators=(",", ":")
                    ).encode()
                ).hexdigest()
        try:
            if execution and execution.get("run_id"):
                worker = github("GET", f"/repos/{repo}/actions/runs/{execution['run_id']}")
                if (
                    worker.get("status") == "completed"
                    and execution.get("execution_status") != "completed"
                ):
                    execution.update(
                        execution_status="unknown",
                        error="GitHub 执行器已结束，原任务回执待核对",
                    )
            issue = github("GET", f"/repos/{repo}/issues/{number}")
            if "public_content_sha256" in result["issue"] and (
                issue.get("number") != number
                or issue.get("pull_request") is not None
                or issue.get("title") != original.get("title")
                or issue.get("body") != original_body
            ):
                result["issue"].pop("public_content_sha256", None)
            result["issue"]["state"] = issue["state"]
            timeline = github("GET", f"/repos/{repo}/issues/{number}/timeline?per_page=100")
            if not isinstance(timeline, list) or any(
                not isinstance(item, dict) for item in timeline
            ):
                raise HTTPException(502, "GitHub 关联记录尚未取得，请稍后刷新")
            numbers = {
                i.get("source", {}).get("issue", {}).get("number")
                for i in timeline
                if i.get("event") == "cross-referenced"
                and i.get("source", {})
                .get("issue", {})
                .get("html_url", "")
                .startswith(f"https://github.com/{repo}/pull/")
            }
            for pr_number in sorted(n for n in numbers if isinstance(n, int)):
                pr = github("GET", f"/repos/{repo}/pulls/{pr_number}")
                result["pulls"].append(
                    {
                        "number": pr_number,
                        "url": f"https://github.com/{repo}/pull/{pr_number}",
                        "state": "merged" if pr.get("merged") else pr["state"],
                        "draft": pr.get("draft", False),
                    }
                )
        except HTTPException as exc:
            result["readback_error"] = exc.detail
    return result


@router.post("/tickets/{ticket_id}/github/start")
def start(
    ticket_id: int,
    body: StartRun,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    from modstore_server.customer_issue_intake import enqueue_issue

    ticket = _ticket(db, ticket_id, mutable=True)
    issue = _actions(db, ticket.id).first()
    if not issue or issue.status != "completed":
        raise HTTPException(409, "请先确认 Issue 已创建")
    if json_loads(issue.request_json, {}).get("reuse_number"):
        raise HTTPException(409, "已关联相同问题，请在原任务跟进修复")
    previous = _actions(db, ticket.id, RUN_ACTION).first()
    if previous:
        return _receipt(previous)
    if json_loads(ticket.evidence_json, {}).get("dispatch_revocation"):
        raise HTTPException(409, "原工单已撤销派发，不能启动新执行")
    from modstore_server.para_github_runner import publisher_capability

    capability = publisher_capability()
    if not capability["available"]:
        raise HTTPException(503, detail=capability)
    _legacy_guard(db, ticket)
    if not configuration()["para_configured"]:
        raise HTTPException(503, "尚未接通 GitHub 临时执行器")
    repo = json_loads(issue.request_json, {})["repository"]
    number = json_loads(issue.result_json, {})["number"]
    if github("GET", f"/repos/{repo}/issues/{number}").get("state") != "open":
        raise HTTPException(409, "Issue 已关闭，请核对原修复与验收记录")
    db.refresh(ticket, with_for_update=True)
    if ticket.closed_at or json_loads(ticket.evidence_json, {}).get("dispatch_revocation"):
        raise HTTPException(409, "原工单已结束或撤销派发，不能启动新执行")
    request = {
        "issue_number": number,
        "request_id": str(body.request_id),
        "repository": repo,
    }
    row, claimed = _claim(db, ticket, RUN_ACTION, str(number), request, issue)
    if not claimed:
        return _receipt(row)
    workspace = {
        **request,
        "action_id": row.id,
        "issue_url": f"https://github.com/{repo}/issues/{number}",
    }
    event_key = enqueue_issue(
        db,
        ticket,
        revision=f"github-{body.request_id}",
        support_report={"github_workspace": workspace},
    )
    # The existing durable outbox drives the existing employee team, then Para.
    # No model call or second execution engine is created by the management API.
    return _record(
        db,
        row,
        user,
        {"event_key": event_key, "request_id": str(body.request_id)},
        "queued",
    )


def _close_binding(db, ticket, number):
    """Only an original, accepted shared-core repair can close its linked issue."""
    from modstore_server.customer_ticket_disposition import read_disposition

    db.refresh(ticket, with_for_update=True)
    evidence = json_loads(ticket.evidence_json, {})
    from modstore_server.customer_issue_delivery_contract import issue_resolution

    resolution = issue_resolution(ticket, evidence)
    target = resolution.get("release_target")
    if (
        ticket.intent != "product_issue"
        or ticket.status != "resolved"
        or ticket.decision_status != "approved"
        or not ticket.closed_at
        or resolution.get("route") != "shared_core"
        or resolution.get("state") != "resolved"
        or resolution.get("repair_verified") is not True
        or evidence.get("fault_remains")
        or evidence.get("dispatch_revocation")
        or read_disposition(evidence)
        or not isinstance(target, dict)
        or target.get("owner_user_id") != int(ticket.user_id)
        or target.get("ticket_id") != int(ticket.id)
        or not all(
            isinstance(target.get(key), str) and re.fullmatch(pattern, target[key])
            for key, pattern in (
                ("fix_sha", r"[0-9a-f]{40}"),
                ("head_sha", r"[0-9a-f]{40}"),
                ("host_sha", r"[0-9a-f]{40}"),
                ("signed_metadata_sha256", r"[0-9a-f]{64}"),
            )
        )
        or target.get("case_id") != f"customer-confirmation:{ticket.id}:{target['fix_sha']}"
        or not isinstance(target.get("release_id"), str)
        or not target["release_id"]
        or type(target.get("action_id")) is not int
        or target["action_id"] <= 0
        or type(target.get("change_request_id")) is not int
        or target["change_request_id"] <= 0
        or not isinstance(target.get("required_checks"), list)
        or not target["required_checks"]
        or any(not isinstance(check, str) or not check for check in target["required_checks"])
    ):
        raise HTTPException(409, "待原客户验收与正式发布核验完成后才能关闭技术 Issue")
    action = db.get(CustomerServiceAction, target.get("action_id"))
    if (
        action is None
        or action.ticket_id != ticket.id
        or action.user_id != ticket.user_id
        or action.status != "completed"
        or action.action_type not in {"issue.repair.result", "issue.repair.shared"}
        or action.target_id != str(target.get("change_request_id"))
        or action.id <= int(resolution.get("reopen_after_action_id") or 0)
        or json_loads(action.result_json, {}).get("team_verified") is not True
    ):
        raise HTTPException(409, "未找到本轮经核验的原研发回执")
    from datetime import datetime

    def after_binding(timestamp):
        try:
            bound = datetime.fromisoformat(target["bound_at"])
            accepted_at = datetime.fromisoformat(timestamp)
            return bool(bound.tzinfo and accepted_at.tzinfo and accepted_at >= bound)
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    source = resolution.get("repair_verified_by")
    decisions = evidence.get("customer_decisions") or []
    decision = decisions[-1] if isinstance(decisions, list) and decisions else None
    accepted = (
        source == "customer_decision"
        and resolution.get("closed_by_user_id") == int(ticket.user_id)
        and isinstance(decision, dict)
        and decision.get("decision") == "resolved"
        and decision.get("user_id") == int(ticket.user_id)
        and after_binding(decision.get("at"))
    ) or (
        source == "customer_runtime_receipt"
        and any(
            isinstance(row, dict)
            and row.get("verified") is True
            and row.get("customer_confirmed") is True
            and row.get("owner_user_id") == int(ticket.user_id)
            and row.get("ticket_id") == int(ticket.id)
            and after_binding(row.get("received_at"))
            and all(
                row.get(key) == target.get(key)
                for key in (
                    "case_id",
                    "host_sha",
                    "release_id",
                    "signed_metadata_sha256",
                )
            )
            for row in evidence.get("host_receipts") or []
        )
    )
    if not accepted:
        raise HTTPException(409, "没有原客户对这一修复的验收记录")
    linked = _actions(db, ticket.id).with_for_update().first()
    config = configuration()
    if not config["configured"] or not os.environ.get("MODSTORE_GITHUB_REPOSITORY", "").strip():
        raise HTTPException(503, "尚未明确登记技术仓库")
    repo = config["repository"]
    if linked is None or linked.status != "completed" or linked.user_id != ticket.user_id:
        raise HTTPException(409, "缺少原工单的 Issue 关联")
    request, receipt = json_loads(linked.request_json, {}), json_loads(linked.result_json, {})
    marker = (request.get("body") or "").split("\n")[-1]
    # A reused Issue belongs to the original repair and cannot be closed from a
    # secondary ticket. Shared/unknown references require independent review.
    if (
        request.get("repository") != repo
        or request.get("reuse_number")
        or receipt.get("number") != number
        or receipt.get("url") != f"https://github.com/{repo}/issues/{number}"
        or marker != _marker(ticket)
    ):
        raise HTTPException(409, "Issue 与原工单、当前授权仓库或唯一标识不符")
    others = (
        db.query(CustomerServiceAction)
        .filter(CustomerServiceAction.action_type == ISSUE_ACTION)
        .filter(CustomerServiceAction.id != linked.id)
        .filter(CustomerServiceAction.request_json.contains(repo))
        .all()
    )
    if any(
        json_loads(other.request_json, {}).get("repository") == repo
        and (
            json_loads(other.request_json, {}).get("reuse_number") == number
            or json_loads(other.result_json, {}).get("number") == number
        )
        for other in others
    ):
        raise HTTPException(409, "Issue 已由多份工单共享，须另行逐单核验，不能直接关闭")
    pr_url = f"https://github.com/{repo}/pull/"
    raw_pr = target.get("pull_request")
    if not isinstance(raw_pr, str) or not re.fullmatch(re.escape(pr_url) + r"[1-9][0-9]*", raw_pr):
        raise HTTPException(409, "正式修复 PR 不属于当前授权仓库")
    pr_number = int(raw_pr.removeprefix(pr_url))
    return {
        "repository": repo,
        "number": number,
        "marker": marker,
        "pull_request": pr_number,
        "head_sha": target["head_sha"],
        "fix_sha": target["fix_sha"],
        "case_id": target["case_id"],
    }


def _observed_issue(binding):
    repo, number = binding["repository"], binding["number"]
    issue = github("GET", f"/repos/{repo}/issues/{number}")
    if (
        not isinstance(issue, dict)
        or issue.get("number") != number
        or issue.get("pull_request") is not None
        or issue.get("html_url") != f"https://github.com/{repo}/issues/{number}"
        or not isinstance(issue.get("body"), str)
        or binding["marker"] not in issue["body"].splitlines()
        or issue.get("state") not in {"open", "closed"}
    ):
        raise HTTPException(409, "GitHub 原 Issue 身份无法核实")
    return issue


def _verify_close_pr(binding):
    repo = binding["repository"]
    pr = github("GET", f"/repos/{repo}/pulls/{binding['pull_request']}")
    if (
        not isinstance(pr, dict)
        or pr.get("number") != binding["pull_request"]
        or pr.get("html_url") != f"https://github.com/{repo}/pull/{binding['pull_request']}"
        or pr.get("merged") is not True
        or (pr.get("base") or {}).get("ref") != "main"
        or ((pr.get("base") or {}).get("repo") or {}).get("full_name") != repo
        or (pr.get("head") or {}).get("sha") != binding["head_sha"]
        or pr.get("merge_commit_sha") != binding["fix_sha"]
    ):
        raise HTTPException(409, "GitHub 正式合入回执与客户验收修复不符")


@router.post("/tickets/{ticket_id}/github/close")
def close_technical_issue(
    ticket_id: int,
    body: CloseTechnicalIssue,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """One explicit administrator decision, never an automatic customer-ticket closure."""
    if not body.confirm_close:
        raise HTTPException(422, "请明确确认关闭该技术 Issue")
    ticket = _ticket(db, ticket_id)
    binding = _close_binding(db, ticket, body.expected_issue_number)
    _verify_close_pr(binding)
    observed = _observed_issue(binding)
    row, claimed = _claim(db, ticket, CLOSE_ACTION, str(binding["number"]), binding)
    # A lost response is settled only by readback, not by a repeated PATCH.
    # Recheck the original ticket after the durable claim's commit, immediately
    # before mutation. Holding the row lock prevents concurrent customer reopen.
    try:
        if _close_binding(db, ticket, body.expected_issue_number) != binding:
            raise HTTPException(409, "原验收或 Issue 关联已变化")
        observed = _observed_issue(binding)
        if observed["state"] == "closed":
            if row.status == "completed":
                return _receipt(row)
            return _record(
                db,
                row,
                user,
                {
                    "number": binding["number"],
                    "state": "closed",
                    "pull_request": binding["pull_request"],
                    "fix_sha": binding["fix_sha"],
                    "observed_closed": True,
                },
            )
        if not claimed:
            raise HTTPException(409, "已有关闭操作或不明确结果，保留原回执，不能重复关闭")
        github(
            "PATCH",
            f"/repos/{binding['repository']}/issues/{binding['number']}",
            {
                "state": "closed",
                "state_reason": "completed",
            },
        )
        if _observed_issue(binding)["state"] != "closed":
            raise HTTPException(502, "GitHub 尚未确认关闭")
        return _record(
            db,
            row,
            user,
            {
                "number": binding["number"],
                "state": "closed",
                "pull_request": binding["pull_request"],
                "fix_sha": binding["fix_sha"],
                "observed_closed": True,
            },
        )
    except HTTPException:
        if claimed:
            _record(db, row, user, {}, "unknown", "关闭未确认，请查询原回执")
        raise


def authorized_incident(db, payload, event_id):
    workspace = payload.get("github_workspace") or {}
    ticket = db.get(CustomerServiceTicket, payload.get("ticket_id") or 0)
    row = db.get(CustomerServiceAction, workspace.get("action_id", 0))
    inbox = _inbox(db, row)
    return bool(
        row
        and ticket
        and row.ticket_id == ticket.id
        and ticket.user_id == row.user_id
        and not json_loads(ticket.evidence_json, {}).get("dispatch_revocation")
        and inbox
        and inbox.incident_event_id == event_id
        and row.action_type == RUN_ACTION
        and row.status == "running"
        and row.ticket_id == payload.get("ticket_id")
        and row.user_id == payload.get("user_id")
        and json_loads(row.request_json, {})
        == {k: workspace.get(k) for k in ("issue_number", "request_id", "repository")}
    )
