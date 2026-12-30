"""Deterministic, read-only architecture dependency boundary reviewer."""

from __future__ import annotations

from typing import Any

from app.mod_sdk.employee_failure import _failed


def run(payload: dict[str, Any], _ctx: dict[str, Any]) -> dict[str, Any]:
    architecture = payload.get("architecture")
    action = payload.get("action")
    if action == "prepare_development_task":
        return _prepare_development_task(architecture)
    if action == "prepare_development_candidate":
        return _prepare_development(architecture)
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
