"""Follow existing Mod publish plans; the release officer cannot grant publication.

The push workflow's exact-source advisory receipt is the only candidate input.
Publishing remains the existing separately authorized, signed workflow; hosts
continue to discover/install/rollback using their existing account entitlement.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

REPO = "42433422/XCagi"
WORKFLOW = "fhd-mod-auto-publish.yml"
SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
MOD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
VERSION = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?\Z"
)


def _candidate(plan, source_sha):
    if not isinstance(plan, dict) or plan.get("plan_only") is not True:
        raise ValueError("hotfix source plan is not advisory")
    scope = plan.get("host_hotfix")
    if scope is None:  # A historical plan predates hotfix classification.
        return None
    if not isinstance(scope, dict) or scope.get("status") != "candidate_only":
        return None
    if (
        plan.get("source_sha") != source_sha
        or scope.get("source_sha") != source_sha
        or not SHA.fullmatch(str(scope.get("base_sha", "")))
        or scope["base_sha"] == source_sha
        or scope.get("release_authorized") is not False
        or scope.get("blocking_reasons") != []
        or any(
            scope.get(name) is not True
            for name in (
                "requires_signed_package",
                "requires_compatibility_and_rollback",
                "requires_installed_host_identity",
                "requires_user_update_confirmation",
            )
        )
    ):
        raise ValueError("invalid hotfix source identity or release boundary")
    rows = plan.get("include")
    if not isinstance(rows, list) or not 0 < len(rows) <= 20:
        raise ValueError("invalid hotfix package set")
    sources, ids, selected = set(), set(), []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid hotfix package")
        mid, version, source = (row.get(key) for key in ("id", "version", "source"))
        if (
            not isinstance(mid, str)
            or not MOD_ID.fullmatch(mid)
            or mid in ids
            or not isinstance(version, str)
            or len(version) > 31
            or not VERSION.fullmatch(version)
            or not isinstance(source, str)
            or not source.startswith("xc/mods/")
            or source.split("/")[-1] != mid
            or any(x in {"", ".", "..", "_employees", "employees"} for x in source.split("/"))
            or source in sources
        ):
            raise ValueError("invalid ordinary Mod scope")
        sources.add(source)
        ids.add(mid)
        selected.append({"id": mid, "version": version, "source": source})
    if (
        not isinstance(scope.get("sources"), list)
        or len(scope["sources"]) != len(sources)
        or set(scope["sources"]) != sources
    ):
        raise ValueError("hotfix candidate scope differs from publication plan")
    return {"source_sha": source_sha, "base_sha": scope["base_sha"], "packages": selected}


def inspect_officer_hotfix(fetch, read_plan, read_catalog, now):
    """Read bounded recent trusted original workflow receipts, not caller claims."""
    actions = f"/repos/{REPO}/actions"
    runs = fetch(
        f"{actions}/workflows/{WORKFLOW}/runs",
        {"branch": "main", "event": "push", "per_page": "20"},
    )["workflow_runs"]
    if not isinstance(runs, list) or len(runs) > 20:
        raise ValueError("incomplete Mod publication run listing")
    result = []
    seen = set()
    for run in runs:
        if (
            run.get("path") != f".github/workflows/{WORKFLOW}"
            or run.get("event") != "push"
            or run.get("head_branch") != "main"
            or (run.get("head_repository") or {}).get("full_name") != REPO
            or not SHA.fullmatch(str(run.get("head_sha", "")))
            or type(run.get("id")) is not int
        ):
            continue
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if not now - timedelta(hours=24) <= created <= now:
            continue
        sha = run["head_sha"]
        if sha in seen:
            continue
        seen.add(sha)
        if run.get("status") != "completed":
            continue  # A pending plan is not a release candidate.
        if run.get("conclusion") != "success":
            result.append(
                {
                    "source_sha": sha,
                    "plan_run_id": run["id"],
                    "packages": [],
                    "state": "planning_blocked",
                    "release_authorized": False,
                }
            )
            continue
        artifacts = fetch(f"{actions}/runs/{run['id']}/artifacts", {"per_page": "100"})
        rows = artifacts["artifacts"]
        if artifacts["total_count"] != len(rows):
            raise ValueError("incomplete Mod workflow artifact listing")
        plans = [a for a in rows if a.get("name") == "mod-source-plan" and not a.get("expired")]
        if len(plans) != 1:
            raise ValueError("missing or ambiguous source plan artifact")
        artifact = plans[0]
        if (
            type(artifact.get("id")) is not int
            or not str(artifact.get("digest", "")).startswith("sha256:")
            or not DIGEST.fullmatch(artifact["digest"][7:])
        ):
            raise ValueError("missing GitHub source plan archive digest")
        candidate = _candidate(read_plan(artifact["id"], artifact["digest"]), sha)
        if candidate is None:
            continue
        for row in candidate["packages"]:
            # Catalog visibility is not installation or independently verified delivery.
            detail = read_catalog(row["id"], row["version"])
            provenance = detail.get("automation_provenance") if isinstance(detail, dict) else None
            digest = detail.get("sha256") if isinstance(detail, dict) else None
            if (
                isinstance(provenance, dict)
                and isinstance(digest, str)
                and DIGEST.fullmatch(digest)
                and detail.get("id") == row["id"]
                and detail.get("version") == row["version"]
                and provenance.get("source_repository") == REPO
                and provenance.get("source_sha") == sha
                and provenance.get("package_sha256") == digest
            ):
                row["catalog_state"] = "visible_pending_signed_install_acceptance"
                row["package_sha256"] = digest
            else:
                row["catalog_state"] = "requires_original_publication_verification"
        result.append(
            {
                **candidate,
                "plan_run_id": run["id"],
                "plan_artifact_id": artifact["id"],
                "state": "followup_required",
                "release_authorized": False,
            }
        )
    return result


def _read_plan(artifact_id, digest):
    from modstore_server.retort_github_workspace import _download_artifact

    with TemporaryDirectory(prefix="mod-hotfix-plan-") as directory:
        root = Path(directory)
        _download_artifact(
            REPO,
            artifact_id,
            root,
            digest,
            max_bytes=256 * 1024,
            max_unpacked_bytes=512 * 1024,
            max_members=4,
        )
        path = root / "source-plan.json"
        return json.loads(path.read_text(encoding="utf-8"))


def _read_catalog(mod_id, version):
    import httpx
    from modstore_server.release_convergence import _fetch_json

    try:
        return _fetch_json(
            f"https://xiu-ci.com/v1/packages/{quote(mod_id, safe='')}/{quote(version, safe='')}"
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise


def monitor_officer_hotfix():
    """Existing release-officer ledger; no new scheduler or publishing principal."""
    from modstore_server.autonomy_posthoc_github import _default_fetch_json
    from modstore_server.employee_autonomy_service import enqueue_daily_brief_todos

    reports = inspect_officer_hotfix(
        _default_fetch_json, _read_plan, _read_catalog, datetime.now(timezone.utc)
    )
    for report in reports:
        sha = report["source_sha"]
        if report["state"] == "planning_blocked":
            receipt = enqueue_daily_brief_todos(
                owner_employee_id="deploy-release-officer",
                source_ref=f"mod-plan-blocked:{sha}",
                payload=report,
                todo_markdown="原普通模块发布候选计划失败，核对原工作流和源提交，定位阻塞；不得将失败计划当热更候选、授权签署或重复发布。",
            )
            if not receipt.get("ok") or not (receipt.get("created") or receipt.get("skipped")):
                raise RuntimeError("Mod plan blocked handoff failed")
            continue
        for row in report["packages"]:
            identity = f"{sha}:{row['id']}:{row['version']}:{row['catalog_state']}"
            ref = "mod-hotfix:" + hashlib.sha256(identity.encode()).hexdigest()
            receipt = enqueue_daily_brief_todos(
                owner_employee_id="deploy-release-officer",
                source_ref=ref,
                payload={**report, "packages": [row]},
                todo_markdown=(
                    f"发布部署主管跟进同宿主版本普通模块 {row['id']} {row['version']}，"
                    "先以真实已安装宿主身份核对兼容性；沿用原审批、必需检查、可信签署与公开目录回执，"
                    "签署或配置缺失时阻塞。仅安排授权隔离客户端的用户确认更新、真实运行读回、失败回滚及重复不重装验收；"
                    "不得把候选或目录可见当安装完成，不得更改宿主/内核或越权推送。"
                ),
            )
            if not receipt.get("ok") or not (receipt.get("created") or receipt.get("skipped")):
                raise RuntimeError("Mod hotfix release officer handoff failed")
    return {"state": "followup_checked", "candidates": reports}
