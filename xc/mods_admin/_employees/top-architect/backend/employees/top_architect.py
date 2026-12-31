"""Deterministic, read-only architecture dependency boundary reviewer."""

from __future__ import annotations

from typing import Any

from app.mod_sdk.employee_failure import _failed


def run(payload: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    architecture = payload.get("architecture")
    action = payload.get("action")
    if action == "read_assigned_ticket":
        return _read_assigned_ticket(architecture, _ctx)
    if action == "prepare_development_task":
        return _prepare_development_task(architecture)
    if action == "prepare_development_candidate":
        return _prepare_development(architecture)
    if action == "prepare_draft_pr_candidate":
        return _prepare_draft_pr_candidate(architecture)
    if action == "prepare_draft_pr_revision":
        return _prepare_draft_pr_revision(architecture)
    if action == "prepare_issue_close_candidate":
        return _prepare_issue_close_candidate(architecture)
    if action == "audit_engineering_queue":
        return _audit_engineering_queue(architecture)
    if not isinstance(architecture, dict):
        return _failed("architecture object is required", "missing_architecture")
    modules = architecture.get("modules")
    dependencies = architecture.get("dependencies")
    allowed = architecture.get("allowed_dependencies")
    if (
        not isinstance(modules, list)
        or not isinstance(dependencies, list)
        or not isinstance(allowed, dict)
    ):
        return _failed(
            "modules, dependencies and allowed_dependencies are required",
            "invalid_architecture",
        )

    module_layers = {
        str(item.get("name") or "").strip(): str(item.get("layer") or "").strip()
        for item in modules
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    }
    violations: list[dict[str, str]] = []
    for raw in dependencies:
        edge = raw if isinstance(raw, dict) else {}
        source = str(edge.get("source") or "").strip()
        target = str(edge.get("target") or "").strip()
        source_layer = module_layers.get(source, "")
        target_layer = module_layers.get(target, "")
        allowed_targets = (
            allowed.get(source_layer) if isinstance(allowed.get(source_layer), list) else []
        )
        if not source_layer or not target_layer:
            violations.append({"source": source, "target": target, "reason": "module_unknown"})
        elif target_layer not in {str(item) for item in allowed_targets}:
            violations.append(
                {
                    "source": source,
                    "target": target,
                    "reason": f"forbidden_layer_dependency:{source_layer}->{target_layer}",
                }
            )

    approved = bool(module_layers) and not violations
    priorities = [
        {"priority": index + 1, "decision": "invert_or_remove_dependency", **item}
        for index, item in enumerate(violations)
    ]
    return {
        "ok": True,
        "status": "approved" if approved else "rejected",
        "summary": (
            f"架构边界已确定性只读审查：{len(module_layers)} 个模块、{len(dependencies)} 条依赖，"
            f"发现 {len(violations)} 条违规依赖；未修改架构。"
        ),
        "violations": violations,
        "priorities": priorities,
        "evidence": [
            "architecture.modules",
            "architecture.dependencies",
            "architecture.allowed_dependencies",
        ],
        "read_only": True,
        "side_effects": [],
    }


def _read_assigned_ticket(architecture: Any, context: Any) -> dict[str, Any]:
    """Consume only the trusted host-selected, minimal assigned ticket receipt."""
    if (
        not isinstance(architecture, dict)
        or set(architecture) != {"ticket_id"}
        or type(architecture["ticket_id"]) is not int
        or architecture["ticket_id"] <= 0
    ):
        return _failed("只能读取宿主已指派的指定工单", "invalid_assigned_ticket")
    receipt = context.get("assigned_ticket_read") if isinstance(context, dict) else None
    if (
        not isinstance(receipt, dict)
        or set(receipt)
        != {
            "source",
            "ticket_id",
            "ticket_no",
            "status",
            "lock_version",
            "title",
            "summary",
            "can_prepare_repair",
            "read_only",
        }
        or receipt.get("source") != "customer_ticket_engineering_intake"
        or type(receipt.get("ticket_id")) is not int
        or receipt["ticket_id"] != architecture["ticket_id"]
        or type(receipt.get("lock_version")) is not int
        or receipt["lock_version"] < 0
        or not isinstance(receipt.get("status"), str)
        or receipt["status"] not in {"open", "processing"}
        or receipt.get("read_only") is not True
        or type(receipt.get("can_prepare_repair")) is not bool
        or receipt["can_prepare_repair"] != (receipt["status"] == "processing")
        or any(
            not isinstance(receipt.get(key), str)
            or not 0 < len(receipt[key].strip()) <= limit
            for key, limit in (("ticket_no", 128), ("title", 180), ("summary", 10000))
        )
    ):
        return _failed(
            "缺少与本次指派一致的原宿主工单回执", "assigned_ticket_unverified"
        )
    next_step = (
        "待原工程审批准备限定补丁"
        if receipt["can_prepare_repair"]
        else "等待原受理流程确认，尚不能开始研发"
    )
    issue_candidate = None
    if receipt["can_prepare_repair"]:
        # This content came from the server's fixed public vocabulary, not the
        # customer's transcript or untrusted Issue instructions.
        issue_candidate = {
            "ticket_id": receipt["ticket_id"],
            "public_title": receipt["title"],
            "public_body": receipt["summary"] + "\n\n验收：在原受影响功能中验证同一问题是否已修复。",
            "operation": "publish_issue",
        }
    return {
        "ok": True,
        "status": "ticket_read",
        "summary": "已读取原宿主核验的固定技术摘要，未写入、派发、关闭或修复工单。",
        "ticket": dict(receipt),
        "issue_candidate": issue_candidate,
        "next": next_step,
        "violations": [],
        "priorities": [],
        "evidence": ["host.assigned_ticket_read"],
        "read_only": True,
        "side_effects": [],
    }


def _prepare_development_task(architecture: Any) -> dict[str, Any]:
    """Propose the existing workspace-scoped editor action, not an edit or approval."""
    import re

    if not isinstance(architecture, dict) or set(architecture) != {"workspace_id", "task"}:
        return _failed("需要登记工作区和明确任务；不得传入自定义命令、发布或授权字段", "invalid_development_task")
    workspace, task = architecture["workspace_id"], architecture["task"]
    if (not isinstance(workspace, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", workspace)
            or not isinstance(task, str) or not 0 < len(task.strip()) <= 12000 or "\x00" in task):
        return _failed("研发任务字段无效", "invalid_development_task")
    return {
        "ok": True, "status": "awaiting_host_approval",
        "summary": "研发候选已提出；尚未调用编码模型、修改、测试或提交。须由小X提交原工作区级审批。",
        "engineering_request": {"tool_id": "super_employee", "action": "develop", "params": {
            "workspace_id": workspace, "task": task.strip(), "operation": "change",
            "publish": False, "open_pr": False,
        }},
        "next": "使用原授权工作区、原宿主编码模型、隔离工作树与既定测试；本地提交以原回执为准，不授权远端发布。",
        "evidence": ["architecture.workspace_id", "architecture.task"],
        "violations": [], "priorities": [], "read_only": True, "side_effects": [],
    }


def _prepare_development(architecture: Any) -> dict[str, Any]:
    import hashlib
    import re
    from pathlib import PurePosixPath

    if not isinstance(architecture, dict) or set(architecture) != {
        "workspace_id", "task", "allowed_paths", "patch"
    }:
        return _failed("需要登记工作区、任务、明确相对路径和文本补丁", "invalid_development_candidate")
    workspace, task, paths, patch = (architecture[k] for k in (
        "workspace_id", "task", "allowed_paths", "patch"
    ))
    if (
        not isinstance(workspace, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", workspace)
        or not isinstance(task, str) or not 0 < len(task.strip()) <= 12000
        or not isinstance(patch, str) or not 0 < len(patch) <= 16000
        or "\x00" in patch or not isinstance(paths, list) or not 1 <= len(paths) <= 20
    ):
        return _failed("研发候选字段无效", "invalid_development_candidate")

    # The original Git executor remains authoritative. This proposal accepts a
    # very narrow text-only modification shape, not rename, binary, mode changes,
    # new files, shell/deploy scripts, test infrastructure or secret paths.
    def allowed(path):
        if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,240}", path):
            return False
        parts = path.split("/")
        if any(not p or p.startswith(".") or p.lower() in {
            "secrets", "_local_secrets", "credentials", "deploy", "security"
        } for p in parts):
            return False
        name = parts[-1].lower()
        if name in {"setup.py", "conftest.py", "build.rs", "package.json", "pyproject.toml", "requirements.txt"}:
            return False
        return PurePosixPath(path).suffix.lower() in {
            ".py", ".js", ".ts", ".tsx", ".jsx", ".vue", ".css", ".html", ".rs", ".dart", ".md"
        }

    if not all(allowed(p) for p in paths) or len(set(paths)) != len(paths):
        return _failed("文件不在明确允许的普通源码范围", "development_path_denied")
    seen = []
    current = None
    header = 0
    has_hunk = False
    old_left = new_left = 0
    for line in patch.splitlines():
        if old_left or new_left:
            if line.startswith(" "):
                old_left -= 1
                new_left -= 1
            elif line.startswith("-"):
                old_left -= 1
            elif line.startswith("+"):
                new_left -= 1
            else:
                return _failed("补丁文本行数无效", "invalid_development_patch")
            if old_left < 0 or new_left < 0:
                return _failed("补丁文本行数超出声明", "invalid_development_patch")
            continue
        if line.startswith("diff --git "):
            if current is not None and not has_hunk:
                return _failed("补丁缺少原文本变更", "invalid_development_patch")
            match = re.fullmatch(r"diff --git a/([^ ]+) b/([^ ]+)", line)
            if not match or match[1] != match[2] or match[1] not in paths or match[1] in seen:
                return _failed("补丁路径超出范围或存在重命名", "development_path_denied")
            current = match[1]
            seen.append(current)
            header, has_hunk = 0, False
        elif current is None:
            return _failed("仅接收标准Git统一文本补丁", "invalid_development_patch")
        elif header == 0 and re.fullmatch(r"index [a-f0-9]+\.\.[a-f0-9]+(?: 100644| 100755)?", line):
            continue
        elif header == 0 and line == f"--- a/{current}":
            header = 1
        elif header == 1 and line == f"+++ b/{current}":
            header = 2
        elif header == 2:
            hunk = re.fullmatch(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@.*", line)
            if not hunk:
                return _failed("不支持的补丁形态；保留原授权工具核验", "invalid_development_patch")
            old_left = int(hunk[1] or "1")
            new_left = int(hunk[2] or "1")
            if old_left + new_left <= 0 or max(old_left, new_left) > 16000:
                return _failed("补丁文本行数无效", "invalid_development_patch")
            has_hunk = True
        else:
            return _failed("不支持的补丁形态；保留原授权工具核验", "invalid_development_patch")
    if not has_hunk or old_left or new_left or set(seen) != set(paths):
        return _failed("补丁与声明路径不一致", "development_path_denied")
    return {
        "ok": True, "status": "awaiting_host_approval",
        "summary": "已准备限定路径文本补丁；尚未执行、测试、提交或推送。须由小X走原授权工程入口。",
        "engineering_request": {"tool_id": "super_employee", "action": "develop", "params": {
            "workspace_id": workspace, "task": task.strip(), "operation": "change", "patch": patch,
            "publish": False, "open_pr": False,
        }},
        "allowed_paths": paths, "patch_sha256": hashlib.sha256(patch.encode()).hexdigest(),
        "next": "平台管理员按原SQL审批卡确认工作区、原版本与完整补丁；独立QA核对真实提交，发布另行审批。",
        "violations": [], "priorities": [], "evidence": ["architecture.allowed_paths", "architecture.patch"],
        "read_only": True, "side_effects": [],
    }


def _prepare_draft_pr_candidate(architecture: Any) -> dict[str, Any]:
    """Request the original approved draft-PR delivery; do not grant or execute it."""
    ticket_id = None
    if isinstance(architecture, dict) and "ticket_id" in architecture:
        ticket_id = architecture["ticket_id"]
        if type(ticket_id) is not int or not 0 < ticket_id < 2**63:
            return _failed("工单标识无效", "invalid_ticket_id")
        architecture = dict(architecture)
        architecture.pop("ticket_id")
    result = _prepare_development(architecture)
    if not result.get("ok"):
        return result
    result["engineering_request"]["params"].update(publish=True, open_pr=True)
    if ticket_id is not None:
        result["engineering_request"]["params"]["ticket_id"] = ticket_id
    result["summary"] = (
        "已准备限定路径草稿 PR 候选，尚未执行、测试、提交或推送；"
        "须由小X走原工程范围与远端推送审批。"
    )
    result["next"] = (
        "由原宿主校验已登记仓库、分支基线、完整补丁及审批，"
        "验证成功才可推送隔离任务分支并创建草稿 PR；不自动合并、部署或关闭 Issue。"
    )
    return result


def _prepare_draft_pr_revision(architecture: Any) -> dict[str, Any]:
    """The original host must verify and approve the same ticket/previous draft."""
    import re

    if not isinstance(architecture, dict) or set(architecture) != {
        "ticket_id", "workspace_id", "task", "allowed_paths", "patch",
        "prior_run_id", "expected_head_sha", "expected_pr_number",
    }:
        return _failed("需要原工单、原已批准任务与草稿PR的准确身份", "invalid_draft_revision")
    revision = {key: architecture[key] for key in (
        "prior_run_id", "expected_head_sha", "expected_pr_number",
    )}
    if (
        not isinstance(revision["prior_run_id"], str)
        or not 0 < len(revision["prior_run_id"]) <= 128
        or not isinstance(revision["expected_head_sha"], str)
        or not re.fullmatch(r"[0-9a-f]{40}", revision["expected_head_sha"])
        or type(revision["expected_pr_number"]) is not int
        or revision["expected_pr_number"] <= 0
    ):
        return _failed("原草稿PR身份无效", "invalid_draft_revision")
    result = _prepare_draft_pr_candidate({k: v for k, v in architecture.items() if k not in revision})
    if not result.get("ok"):
        return result
    result["engineering_request"]["params"]["revision"] = revision
    result["summary"] = "已准备同工单原草稿PR修订候选，尚未修改远端；须经原宿主独立核验上次批准及本次审批。"
    result["next"] = "原宿主仅在同仓原任务草稿PR及旧HEAD仍匹配时测试后普通快进推送，不强推、不合并。"
    return result


def _prepare_issue_close_candidate(architecture: Any) -> dict[str, Any]:
    import re

    if not isinstance(architecture, dict) or set(architecture) != {
        "workspace_id", "task", "ticket_id", "expected_issue_number"
    }:
        return _failed("需要原工单、工作区和技术Issue准确编号", "invalid_issue_close_candidate")
    workspace, task = architecture["workspace_id"], architecture["task"]
    if (
        not isinstance(workspace, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", workspace)
        or not isinstance(task, str) or not 0 < len(task.strip()) <= 12000
        or type(architecture["ticket_id"]) is not int or not 0 < architecture["ticket_id"] < 2**63
        or type(architecture["expected_issue_number"]) is not int
        or architecture["expected_issue_number"] <= 0
    ):
        return _failed("原技术Issue关闭候选无效", "invalid_issue_close_candidate")
    return {
        "ok": True, "status": "awaiting_host_approval",
        "summary": "已提出同工单技术Issue关闭候选，尚未验证或关闭。原服务器必须核验原客户实际验收与合入证据。",
        "engineering_request": {"tool_id": "super_employee", "action": "develop", "params": {
            **architecture, "task": task.strip(), "operation": "close_issue",
        }},
        "next": "由小X提交原审批；不能替客户验收或直接关闭Issue。",
        "violations": [], "priorities": [], "evidence": ["architecture.ticket_id", "architecture.expected_issue_number"],
        "read_only": True, "side_effects": [],
    }


def _audit_engineering_queue(architecture: Any) -> dict[str, Any]:
    import re
    from datetime import UTC, datetime, timedelta

    if not isinstance(architecture, dict) or set(architecture) != {"inventory"}:
        return _failed("需要原授权仓结构化巡检数据，不接收Issue正文或执行指令", "invalid_engineering_inventory")
    data = architecture["inventory"]
    if (
        not isinstance(data, dict) or set(data) != {
            "repository", "repository_id", "main_sha", "observed_at", "complete",
            "source", "open_issues", "pulls"
        }
        or data["repository"] != "42433422/XCagi" or data["repository_id"] != 1484367460
        or data["complete"] is not True or data["source"] != "github_readonly_inventory"
        or not isinstance(data["main_sha"], str) or not re.fullmatch(r"[a-f0-9]{40}", data["main_sha"])
    ):
        return _failed("缺少本公司唯一授权仓的完整观察数据", "invalid_engineering_inventory")
    try:
        observed = datetime.fromisoformat(data["observed_at"])
        now = datetime.now(UTC)
        if not observed.tzinfo or observed > now + timedelta(minutes=1) or now - observed > timedelta(minutes=15):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return _failed("观察时间缺失、过期或无效，需重新读取授权仓", "engineering_inventory_stale")
    issues, pulls = data["open_issues"], data["pulls"]
    if (not isinstance(issues, list) or not isinstance(pulls, list)
            or len(issues) > 500 or len(pulls) > 200
            or any(type(n) is not int or n <= 0 for n in issues) or len(set(issues)) != len(issues)):
        return _failed("工程库存字段无效", "invalid_engineering_inventory")
    tasks = []
    seen = set()
    for row in pulls:
        if (
            not isinstance(row, dict)
            or set(row) != {"number", "head_sha", "merge_state", "failed_checks", "pending_checks", "cancelled_checks"}
            or type(row["number"]) is not int or row["number"] <= 0 or row["number"] in seen
            or not isinstance(row["head_sha"], str) or not re.fullmatch(r"[a-f0-9]{40}", row["head_sha"])
            or not isinstance(row["merge_state"], str) or row["merge_state"] not in {
                "BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"
            }
            or any(type(row[k]) is not int or not 0 <= row[k] <= 2000 for k in (
                "failed_checks", "pending_checks", "cancelled_checks"
            ))
        ):
            return _failed("PR观察字段无效", "invalid_engineering_inventory")
        seen.add(row["number"])
        failed = row["failed_checks"]
        pending = row["pending_checks"]
        cancelled = row["cancelled_checks"]
        if failed or row["merge_state"] == "DIRTY":
            decision, priority = "read_actual_failure_or_conflict_review", 1
        elif pending:
            decision, priority = "await_existing_checks", 3
        elif cancelled:
            decision, priority = "review_cancelled_check_not_code_failure", 2
        else:
            decision, priority = "check_original_review_and_merge_authority", 3
        tasks.append({"kind": "pr", "number": row["number"], "head_sha": row["head_sha"],
                      "priority": priority, "decision": decision, "failed": failed,
                      "pending": pending, "cancelled": cancelled,
                      "status": "candidate_not_dispatched"})
    for number in issues:
        tasks.append({"kind": "issue", "number": number, "priority": 2,
                      "decision": "review_real_scope_and_existing_pr_before_work",
                      "status": "candidate_not_dispatched"})
    tasks.sort(key=lambda x: (x["priority"], x["kind"], x["number"]))
    return {
        "ok": True, "status": "draft_needs_review",
        "summary": f"已整理输入中的 {len(pulls)} 项PR、{len(issues)} 项Issue观察；未认领、评论、提交、合入或关闭任何事项。",
        "observed_at": data["observed_at"], "main_sha": data["main_sha"],
        "inventory_status": "supplied_readonly_observation_not_write_authority",
        "work_items": tasks,
        "next": "核对当前真实原Issue/PR、最新工程快照与重复施工；经原scope/租约与审批后方可执行。取消和等待不视为代码失败。",
        "violations": [], "priorities": tasks, "evidence": ["architecture.inventory"],
        "read_only": True, "side_effects": [],
    }
