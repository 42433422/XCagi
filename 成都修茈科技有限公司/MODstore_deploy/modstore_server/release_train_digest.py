# mypy: disable-error-code="assignment"
"""Daily-digest persistence bridge for release-train state."""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict

from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def attach_release_train_to_digest(record_id: int, bump_result: Dict[str, Any]) -> None:
    try:
        from modstore_server.models import DailyDigestRecord, get_session_factory

        with get_session_factory()() as session:
            row = session.get(DailyDigestRecord, int(record_id))
            if row is None:
                return
            row.release_train_before = str(bump_result.get("before") or "")
            row.release_train_after = str(bump_result.get("after") or "")
            row.release_kind = str(bump_result.get("kind") or "daily")
            session.commit()
    except RECOVERABLE_ERRORS:
        logger.exception("release_train: attach to digest record_id=%s failed", record_id)


def release_train_context_for_digest(
    record_id: int,
    *,
    snapshot_public: Callable[[], Dict[str, Any]],
) -> Dict[str, Any]:
    try:
        from modstore_server.models import DailyDigestRecord, get_session_factory

        with get_session_factory()() as session:
            row = session.get(DailyDigestRecord, int(record_id))
            if row is None:
                return {}
            before = (row.release_train_before or "").strip()
            after = (row.release_train_after or "").strip()
            kind = (row.release_kind or "").strip()
            if not after:
                snapshot = snapshot_public()
                current = snapshot.get("current")
                return {
                    "release_train": current,
                    "release_train_before": before or current,
                    "release_train_after": current,
                    "release_kind": kind or "daily",
                }
            return {
                "release_train": after,
                "release_train_before": before,
                "release_train_after": after,
                "release_kind": kind or "daily",
            }
    except RECOVERABLE_ERRORS:
        logger.exception("release_train: context for digest record_id=%s failed", record_id)
        snapshot = snapshot_public()
        return {
            "release_train": snapshot.get("current"),
            "release_train_before": snapshot.get("current"),
            "release_train_after": snapshot.get("current"),
            "release_kind": "daily",
        }


def _frozen_product_version(fetch, repo, sha):
    """Read the same immutable VERSION.md anchor used by Publish Release."""
    import base64
    import hashlib
    import re

    path = "xc/VERSION.md"
    item = fetch(f"/repos/{repo}/contents/{path}", {"ref": sha})
    if (
        item.get("type") != "file"
        or item.get("path") != path
        or item.get("encoding") != "base64"
        or type(item.get("size")) is not int
        or not 0 < item["size"] <= 65536
    ):
        raise ValueError("invalid frozen product version file")
    data = base64.b64decode("".join(item["content"].split()), validate=True)
    if len(data) != item["size"]:
        raise ValueError("frozen product version size mismatch")
    blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
    if item.get("sha") != blob:
        raise ValueError("frozen product version blob mismatch")
    lines = [line for line in data.decode().splitlines() if "**XCAGI 稳定产品版本**" in line]
    if len(lines) != 1:
        raise ValueError("ambiguous frozen product version")
    version = re.search(r"`([0-9]+(?:\.[0-9]+){3})`", lines[0])
    if not version:
        raise ValueError("invalid stable product version")
    return version.group(1)


def inspect_nightly_release(fetch, now, read_manifest):
    """Follow the nightly version and later trusted same-version recovery builds."""
    import re
    from datetime import datetime, timedelta

    repo = "42433422/XCagi"
    actions = f"/repos/{repo}/actions"
    workflow = "build-all-packages.yml"
    runs = fetch(
        f"{actions}/workflows/{workflow}/runs",
        {"branch": "main", "event": "workflow_dispatch", "per_page": "100"},
    )["workflow_runs"]
    candidates = []
    trusted = []
    for run in runs:
        if not (
            run["path"] == f".github/workflows/{workflow}"
            and run["head_branch"] == "main"
            and run["event"] == "workflow_dispatch"
            and run["head_repository"]["full_name"] == repo
            and re.fullmatch(r"[0-9a-f]{40}", run["head_sha"])
        ):
            continue
        trusted.append(run)
        marker = re.fullmatch(
            r"chore\(release\): nightly candidate ([0-9]+(?:\.[0-9]+){3}) from daily changelog",
            (run.get("head_commit") or {}).get("message", "").strip(),
        )
        if marker:
            candidates.append((run, marker.group(1)))
    day = (now + timedelta(hours=8) - timedelta(hours=3)).date().isoformat()
    if not candidates:
        return {"ref": day, "state": "candidate_missing"}

    def order(run):
        return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")), run["id"]

    anchor, version = max(candidates, key=lambda row: order(row[0]))
    created, _ = order(anchor)
    if (created + timedelta(hours=8)).date().isoformat() < day:
        return {"ref": day, "state": "candidate_missing"}
    versions = {}

    def source_version(run):
        sha = run["head_sha"]
        if sha not in versions:
            versions[sha] = _frozen_product_version(fetch, repo, sha)
        return versions[sha]

    if source_version(anchor) != version:
        raise ValueError("nightly marker disagrees with frozen version")
    # Only a settled failed nightly build needs recovery. Never displace a
    # still-running or successful anchor merely because another main build exists.
    run = anchor
    if anchor["status"] == "completed" and anchor.get("conclusion") in {
        "failure",
        "cancelled",
        "timed_out",
        "startup_failure",
    }:
        # Newest trusted recovery of exactly the same version wins; neither
        # an unrelated older build nor an unreadable candidate becomes authority.
        run = next(
            candidate
            for candidate in sorted(trusted, key=order, reverse=True)
            if order(candidate) >= order(anchor) and source_version(candidate) == version
        )
    rid, attempt, sha = run["id"], run["run_attempt"], run["head_sha"]
    evidence = {"ref": f"{rid}:{attempt}", "sha": sha, "version": version}
    jobs = fetch(f"{actions}/runs/{rid}/jobs", {"filter": "latest", "per_page": "100"})
    if not jobs["jobs"] or jobs["total_count"] != len(jobs["jobs"]):
        raise ValueError("incomplete release jobs")
    blocked, pending = [], []
    for job in jobs["jobs"]:
        if job["head_sha"] != sha or job["run_id"] != rid or job["run_attempt"] > attempt:
            raise ValueError("release job identity mismatch")
        if job["status"] != "completed":
            pending.append(job["name"])
        elif job["conclusion"] != "success":
            blocked.append(job["name"])
    evidence.update(blocked=blocked, pending=pending)
    if run["status"] != "completed":
        started = datetime.fromisoformat(
            (run.get("run_started_at") or run["created_at"]).replace("Z", "+00:00")
        )
        state = "build_overdue" if now - started > timedelta(hours=2) else "building"
    elif run["conclusion"] != "success" or blocked or pending:
        state = "build_blocked"
    elif published_candidate_matches(read_manifest, evidence):
        state = "manifest_matched"
    else:
        finished = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
        state = (
            "publication_overdue" if now - finished > timedelta(hours=1) else "awaiting_publication"
        )
    return dict(evidence, state=state)


def _manifest_url(pointer, evidence):
    version, sha = evidence["version"], evidence["sha"]
    legacy = f"https://xiu-ci.com/xcagi-v{version}/manifest.json"
    frozen = f"https://xiu-ci.com/releases/builds/{version}/{sha}/manifest.json"
    url = pointer.get("manifest_url", legacy)
    if url not in (legacy, frozen):
        raise ValueError("unexpected release manifest identity")
    return url


def _matches(doc, key, evidence):
    return (doc.get("release_ready") is True and doc.get(key) == evidence["version"]
            and doc.get("git_sha") == evidence["sha"]
            and str(doc.get("build_workflow_run_id")) == evidence["ref"].split(":")[0])


def published_candidate_matches(read, evidence):
    pointer = read("https://xiu-ci.com/download-release.json")
    return _matches(pointer, "download_version", evidence) and _matches(
        read(_manifest_url(pointer, evidence)), "version", evidence
    )


def inspect_desktop_ota(read_manifest, read_feed, evidence, pointer=None):
    """Official downloads and a signed desktop feed are separate deliverables.

    Only read the existing public origin. Presence is not client signature or
    installation acceptance; those remain the installed updater's responsibility.
    """
    import base64
    import re

    version, sha = evidence["version"], evidence["sha"]
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version) or not re.fullmatch(
        r"[0-9a-f]{40}", sha
    ):
        raise ValueError("invalid desktop OTA identity")
    origin = f"https://xiu-ci.com/xcagi-v{version}"
    manifest = read_manifest(_manifest_url(pointer or {}, evidence))
    if not _matches(manifest, "version", evidence):
        return {"state": "manifest_identity_changed"}
    channel = (manifest.get("channels") or {}).get("auto_update")
    signatures = manifest.get("update_metadata_signatures") or {}
    if not isinstance(channel, dict) or not signatures:
        return {"state": "signed_feed_missing", "official_download_ready": True}
    stable = "https://xiu-ci.com/releases/stable"
    base = channel.get("base_url")
    if base not in (origin, stable) or not isinstance(signatures, dict):
        return {"state": "feed_metadata_unverified"}
    for platform, name in (("win", "latest.yml"), ("mac", "latest-mac.yml")):
        signature = signatures.get(platform)
        if not isinstance(signature, str) or not signature.startswith("ed25519:"):
            return {"state": "signed_feed_missing", "platform": platform}
        try:
            if len(base64.b64decode(signature.partition(":")[2], validate=True)) != 64:
                return {"state": "feed_metadata_unverified", "platform": platform}
        except ValueError:
            return {"state": "feed_metadata_unverified", "platform": platform}
        feed = read_feed(f"{base}/enterprise/{name}")
        if feed is None:
            return {"state": "feed_pointer_missing", "platform": platform}
        if not isinstance(feed, str) or feed.strip().splitlines()[-1:] != [f"signature: {signature}"]:
            return {"state": "feed_metadata_unverified", "platform": platform}
        if base != stable:
            actual = read_feed(f"{stable}/enterprise/{name}")
            if actual is None:
                return {"state": "feed_pointer_missing", "platform": platform}
            if not isinstance(actual, str) or actual.rstrip().splitlines() != feed.rstrip().splitlines():
                return {"state": "feed_metadata_unverified", "platform": platform}
        import yaml

        try:
            metadata = yaml.safe_load(feed)
        except yaml.YAMLError:
            return {"state": "feed_metadata_unverified", "platform": platform}
        if (
            not isinstance(metadata, dict)
            or metadata.get("productVersion") != version
            or metadata.get("buildSha") != sha
            or metadata.get("releaseId") != f"xcagi-{version}-{sha}"
        ):
            return {"state": "feed_metadata_unverified", "platform": platform}
    return {"state": "metadata_present_pending_client_acceptance", "official_download_ready": True}


def _fetch_public_ota_feed(url):
    import httpx

    # Only fixed public version feeds generated above; no credentials or redirects.
    with httpx.Client(
        timeout=httpx.Timeout(10.0, connect=5.0), trust_env=False, follow_redirects=False
    ) as client:
        with client.stream("GET", url) as response:
            if response.status_code == 404:
                return None
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > 1024 * 1024:
                    raise ValueError("desktop OTA metadata exceeds read budget")
            return content.decode("utf-8")


def monitor_officer_desktop_ota():
    """Follow the currently public build independently of the nightly candidate."""
    import re
    import httpx

    from modstore_server.employee_autonomy_service import enqueue_daily_brief_todos
    from modstore_server.release_convergence import _fetch_json

    pointer = _fetch_json("https://xiu-ci.com/download-release.json")
    version, sha = pointer.get("download_version"), pointer.get("git_sha")
    run = str(pointer.get("build_workflow_run_id", ""))
    if (
        pointer.get("release_ready") is not True
        or not isinstance(version, str)
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version)
        or not isinstance(sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", sha)
        or not re.fullmatch(r"[1-9][0-9]*", run)
    ):
        raise ValueError("current public desktop release identity unavailable")
    evidence = {"version": version, "sha": sha, "ref": run}
    try:
        ota = inspect_desktop_ota(_fetch_json, _fetch_public_ota_feed, evidence, pointer)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        ota = {"state": "feed_evidence_unavailable", "error": type(exc).__name__}
    report = {"state": "desktop_ota_followup", "published": evidence, "desktop_ota": ota}
    ref = f"desktop-ota:{sha}:{ota['state']}"
    todo = (
        "桌面同版本更新元数据已可读，仅安排获授权的隔离客户端验签、下载、同产品版本新SHA运行回读及失败回滚，不得试推客户或宣布真机验收。"
        if ota["state"] == "metadata_present_pending_client_acceptance"
        else "官网安装包与同版本桌面自动更新分开核验。核查原已授权可信签署配置及Windows/macOS feed真实回读；缺签或404时保持自动更新关闭，不能重签、绕过原批准或将普通Mod热更与宿主发布混为一谈。"
    )
    receipt = enqueue_daily_brief_todos(
        owner_employee_id="deploy-release-officer",
        source_ref=ref,
        payload=report,
        todo_markdown=todo,
    )
    if not receipt.get("ok") or not (receipt.get("created") or receipt.get("skipped")):
        raise RuntimeError("desktop OTA release officer handoff failed")
    return report


def monitor_officer_release():
    from datetime import UTC, datetime

    import httpx

    from modstore_server.autonomy_posthoc_github import _default_fetch_json
    from modstore_server.employee_autonomy_service import enqueue_daily_brief_todos
    from modstore_server.release_convergence import _fetch_json

    owner = "deploy-release-officer"
    now = datetime.now(UTC)
    try:
        report = inspect_nightly_release(_default_fetch_json, now, _fetch_json)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        report = {
            "ref": now.date().isoformat(),
            "state": "evidence_unavailable",
            "error": type(exc).__name__,
        }
    logger.info("release monitor owner=%s report=%s", owner, report)
    if report["state"] in {"building", "awaiting_publication", "manifest_matched"}:
        return report
    ref = f"nightly:{report['ref']}:{report['state']}"
    receipt = enqueue_daily_brief_todos(
        owner_employee_id=owner,
        source_ref=ref,
        payload=report,
        todo_markdown=f"发布部署主管核查 {ref} {report.get('sha', '')}。复核每日日志、出包失败步骤、已有自愈重试和发布清单，提交修复建议与回执，不重复派发或推广。",
    )
    if not receipt.get("ok") or not (receipt.get("created") or receipt.get("skipped")):
        raise RuntimeError("release officer handoff failed")
    raise RuntimeError(ref)
