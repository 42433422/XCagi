"""Exact, explicitly approved recovery of a failed stable candidate.

Read only the official deployment evidence; callers still hold the existing
updater lock and perform all original archive, controller and forward checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path

REPOSITORY = "42433422/XCagi"
REPOSITORY_ID = 1484367460
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
DEPLOY_ID = re.compile(r"[0-9a-f]{12}\Z")
FIELDS = {
    "expected_active_sha": HEX40,
    "expected_active_artifact_sha256": HEX64,
    "expected_pending_sha": HEX40,
    "expected_pending_artifact_sha256": HEX64,
    "expected_pending_manifest_sha256": HEX64,
    "failed_deploy_id": DEPLOY_ID,
    "expected_new_sha": HEX40,
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def dispatch_approval(
    inputs, run, actor_permission, triggering_permission, new_sha, *, server_only=False
):
    """Bind an explicit official administrator dispatch to exact identities."""
    if server_only:
        require(
            inputs.get("recover_failed_pending") not in (True, "true")
            and isinstance(inputs.get("run_id"), str)
            and re.fullmatch(r"server:[1-9][0-9]*", inputs["run_id"])
            and isinstance(inputs.get("run_attempt"), str)
            and re.fullmatch(r"[1-9][0-9]*", inputs["run_attempt"]),
            "no explicit normal server-only approval",
        )
        require(
            all(not inputs.get(name) for name in FIELDS if name != "expected_new_sha"),
            "normal server-only release must not provide recovery identities",
        )
        require(
            HEX40.fullmatch(new_sha) and inputs.get("expected_new_sha") == new_sha,
            "normal server-only release source differs",
        )
    else:
        require(
            inputs.get("recover_failed_pending") in (True, "true"),
            "no explicit recovery approval",
        )
    require(
        run.get("event") == "workflow_dispatch"
        and run.get("path") == ".github/workflows/publish-release.yml"
        and run.get("head_sha") == new_sha,
        "not the official manual release workflow",
    )
    require(
        run.get("head_branch") == "main" and run.get("status") == "in_progress",
        "recovery dispatch is not running main",
    )
    for repo in (run.get("repository", {}), run.get("head_repository", {})):
        require(
            repo.get("id") == REPOSITORY_ID and repo.get("full_name") == REPOSITORY,
            "wrong recovery repository",
        )
    actor = run.get("actor", {}).get("login")
    raw_trigger = (run.get("triggering_actor") or {}).get("login")
    if type(run.get("run_attempt")) is int and run["run_attempt"] > 1:
        require(bool(raw_trigger), "rerun lacks authenticated triggering administrator")
    triggering = raw_trigger or actor
    for name, permission in (
        (actor, actor_permission),
        (triggering, triggering_permission),
    ):
        require(
            isinstance(name, str)
            and bool(name)
            and permission.get("permission") == "admin"
            and permission.get("user", {}).get("login") == name,
            "recovery requires authenticated repository administrator",
        )
    require(
        type(run.get("id")) is int
        and type(run.get("run_attempt")) is int
        and run["id"] > 0
        and run["run_attempt"] > 0,
        "invalid workflow approval identity",
    )
    if server_only:
        return dict(
            approval_source="official_admin_server_only_dispatch",
            actor=actor,
            triggering_actor=triggering,
            run_id=run["id"],
            run_attempt=run["run_attempt"],
            expected_new_sha=new_sha,
            candidate_run_id=inputs["run_id"].removeprefix("server:"),
            candidate_run_attempt=inputs["run_attempt"],
        )
    ids = {name: inputs.get(name) for name in FIELDS}
    require(
        all(
            isinstance(ids[name], str) and pattern.fullmatch(ids[name])
            for name, pattern in FIELDS.items()
        ),
        "incomplete exact recovery identity",
    )
    require(
        ids["expected_new_sha"] == new_sha
        and len({ids["expected_active_sha"], ids["expected_pending_sha"], new_sha})
        == 3,
        "recovery must target a distinct exact new release",
    )
    require(
        type(run.get("id")) is int
        and type(run.get("run_attempt")) is int
        and run["id"] > 0
        and run["run_attempt"] > 0,
        "invalid workflow approval identity",
    )
    return {
        **ids,
        "approval_source": "official_admin_workflow_dispatch",
        "actor": actor,
        "triggering_actor": triggering,
        "run_id": run["id"],
        "run_attempt": run["run_attempt"],
    }


def verify_forward_versions(pending_version, new_version):
    def parse(value):
        require(
            isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", value),
            "invalid forward release version",
        )
        parts = tuple(map(int, value.split(".")))
        return parts + (0,) * (4 - len(parts))

    require(
        parse(pending_version) <= parse(new_version),
        "failed pending recovery cannot downgrade version",
    )


def frozen_source_version(repo_root, sha):
    source = subprocess.check_output(
        ["git", "-C", str(repo_root), "show", f"{sha}:xc/VERSION.md"], text=True
    )
    # Original verify_version_anchors.canonical_version's SSOT row.
    rows = [line for line in source.splitlines() if "**XCAGI 稳定产品版本**" in line]
    require(len(rows) == 1, "ambiguous frozen product version")
    match = re.search(r"`([0-9]+(?:\.[0-9]+){3})`", rows[0])
    require(match is not None, "invalid frozen product version")
    return match.group(1)


def verify_normal_server_forward(repo_root, active_sha, new_sha):
    require(
        all(
            isinstance(sha, str) and HEX40.fullmatch(sha)
            for sha in (active_sha, new_sha)
        )
        and active_sha != new_sha,
        "invalid or repeated normal server forward identity",
    )
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "merge-base",
            "--is-ancestor",
            active_sha,
            new_sha,
        ],
        capture_output=True,
        check=False,
    )
    require(
        result.returncode == 0,
        "normal server-only release is not a proven forward source",
    )
    # Skipping all client packages is only for an update within the current product version.
    # The original remote pointer/active SHA is independently re-read under lock.
    active_version, new_version = (
        frozen_source_version(repo_root, active_sha),
        frozen_source_version(repo_root, new_sha),
    )
    verify_forward_versions(active_version, new_version)
    require(
        active_version == new_version,
        "normal server-only release must retain the active product version",
    )


def verify_pending_ancestry(repo_root, approval, new_sha):
    pending, active = (
        approval.get("expected_pending_sha"),
        approval.get("expected_active_sha"),
    )
    require(
        all(
            isinstance(sha, str) and HEX40.fullmatch(sha)
            for sha in (pending, active, new_sha)
        )
        and len({pending, active, new_sha}) == 3,
        "invalid pending ancestry identity",
    )
    require(
        approval.get("expected_new_sha") == new_sha, "pending ancestry approval differs"
    )
    # Keep the original active forward check in the push script, and derive
    # both approved predecessor versions from the same frozen Git history.
    for predecessor in (pending, active):
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "merge-base",
                "--is-ancestor",
                predecessor,
                new_sha,
            ],
            capture_output=True,
            check=False,
        )
        require(
            result.returncode == 0,
            "failed pending or active release is not a proven ancestor of the new source",
        )

    versions = dict(
        expected_active_version=frozen_source_version(repo_root, active),
        expected_pending_version=frozen_source_version(repo_root, pending),
        expected_new_version=frozen_source_version(repo_root, new_sha),
    )
    verify_forward_versions(
        versions["expected_active_version"], versions["expected_new_version"]
    )
    verify_forward_versions(
        versions["expected_pending_version"], versions["expected_new_version"]
    )
    return versions


def verify_recovery_versions(approval, pending, new):
    """Bind source-derived versions to the exact locked manifests before replacing the pointer."""
    require(
        pending.get("version") == approval.get("expected_pending_version")
        and new.get("version") == approval.get("expected_new_version"),
        "manifest version differs from frozen approved source",
    )
    verify_forward_versions(
        approval.get("expected_pending_version"), approval.get("expected_new_version")
    )
    verify_forward_versions(
        approval.get("expected_active_version"), approval.get("expected_new_version")
    )


def _safe_file(path, uid, max_size=None):
    path = Path(path)
    require(
        not any(parent.is_symlink() for parent in path.parents),
        "release evidence must not traverse symlinks",
    )
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == uid and not info.st_mode & 0o022,
        "untrusted release evidence file",
    )
    if max_size is not None:
        require(info.st_size <= max_size, "release evidence exceeds bound")
    return info


def _read(path, uid, max_size=16 * 1024 * 1024):
    _safe_file(path, uid, max_size)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == uid
            and not info.st_mode & 0o022
            and info.st_size <= max_size,
            "release evidence changed",
        )
        data = stream.read(max_size + 1)
        require(len(data) <= max_size, "release evidence exceeds bound")
        return data


def _digest(path, uid):
    _safe_file(path, uid)
    h = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == uid
            and not info.st_mode & 0o022,
            "release artifact changed",
        )
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "deployment event has no timezone")
    return parsed.timestamp()


def _event_matches(event, pending):
    return all(
        event.get(k) == v
        for k, v in {
            "git_sha": pending["git_sha"],
            "version": pending["version"],
            "environment": "production",
            "source_workflow": "fhd-auto-update",
            "head_branch": "main",
            "deploy_mode": "tarball",
        }.items()
    )


def _log_corroborates(path, uid, receipt, pointer):
    _safe_file(path, uid)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == uid
            and not info.st_mode & 0o022,
            "untrusted updater log",
        )
        stream.seek(max(0, info.st_size - 2 * 1024 * 1024))
        data = stream.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
    marker = f"发现新版本 version={pointer['version']} sha={pointer['git_sha']}，开始 tarball 应用"
    position = -1
    matches = []
    for index, line in enumerate(data.splitlines()):
        if "发现新版本 version=" in line and "开始 tarball 应用" in line:
            position = index if marker in line else -1
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event == receipt and position >= 0 and position < index:
                matches.append(index)
    require(
        len(matches) == 1,
        "terminal failure has no matching verified updater attempt in log",
    )


def verify_pending_failure(
    approval,
    *,
    pointer_path,
    root,
    builds_root,
    ledger_path,
    updater_log,
    new_sha,
    uid=0,
):
    """Called only while holding the original stable updater lock."""
    require(
        approval.get("approval_source") == "official_admin_workflow_dispatch",
        "missing explicit authenticated recovery approval",
    )
    require(
        all(
            type(approval.get(key)) is int and approval[key] > 0
            for key in ("run_id", "run_attempt")
        ),
        "invalid recovery workflow receipt",
    )
    require(
        all(
            isinstance(approval.get(key), str)
            and re.fullmatch(r"[A-Za-z0-9-]{1,39}", approval[key])
            for key in ("actor", "triggering_actor")
        ),
        "invalid recovery approval actor",
    )
    require(
        all(
            isinstance(approval.get(name), str) and pattern.fullmatch(approval[name])
            for name, pattern in FIELDS.items()
        ),
        "invalid recovery approval identity",
    )
    require(
        approval["expected_new_sha"] == new_sha
        and len(
            {new_sha, approval["expected_pending_sha"], approval["expected_active_sha"]}
        )
        == 3,
        "recovery identities conflict",
    )
    root, pointer_path, builds_root = Path(root), Path(pointer_path), Path(builds_root)
    require(
        not (root / ".deploy-identity-pending").exists(),
        "deployment transaction is pending",
    )
    require(
        not Path(str(pointer_path) + ".frozen").exists(), "stable manifest is frozen"
    )
    require(
        _read(root / ".deploy-git-sha", uid, 256).decode().strip()
        == approval["expected_active_sha"],
        "active source changed",
    )
    require(
        _read(root / ".deploy-sha256", uid, 256).decode().strip()
        == approval["expected_active_artifact_sha256"],
        "active artifact changed",
    )
    pointer_info = _safe_file(pointer_path, uid, 65536)
    pointer_bytes = _read(pointer_path, uid, 65536)
    require(
        hashlib.sha256(pointer_bytes).hexdigest()
        == approval["expected_pending_manifest_sha256"],
        "pending manifest bytes changed",
    )
    pending = json.loads(pointer_bytes)
    require(
        pending.get("git_sha") == approval["expected_pending_sha"]
        and pending.get("sha256") == approval["expected_pending_artifact_sha256"]
        and pending.get("channel") == "stable"
        and pending.get("deploy_mode") == "tarball",
        "pending artifact identity changed",
    )
    version, artifact = pending.get("version"), pending.get("artifact")
    require(
        isinstance(version, str)
        and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,4}", version)
        and isinstance(artifact, str)
        and re.fullmatch(r"[A-Za-z0-9._-]+", artifact),
        "invalid pending archive identity",
    )
    require(artifact not in {".", ".."}, "invalid pending archive path")
    immutable = builds_root / version / pending["git_sha"] / "server"
    immutable_manifest = immutable / (
        "fhd-manifest." + approval["expected_pending_manifest_sha256"][:12] + ".json"
    )
    require(
        _read(immutable_manifest, uid, 65536) == pointer_bytes,
        "pending pointer is not identical to immutable manifest",
    )
    require(
        _digest(immutable / artifact, uid) == pending["sha256"]
        and _digest(pointer_path.parent / artifact, uid) == pending["sha256"],
        "pending archive bytes differ from immutable identity",
    )
    events = [
        json.loads(line)
        for line in _read(ledger_path, uid).splitlines()
        if line.strip()
    ]
    selected = [
        event
        for event in events
        if event.get("deploy_id") == approval["failed_deploy_id"]
    ]
    require(len(selected) == 1, "failed deployment receipt missing or ambiguous")
    receipt = selected[0]
    require(
        _event_matches(receipt, pending)
        and receipt.get("status") == "failed"
        and receipt.get("restored_at") is None,
        "receipt is not the terminal failure of this pending candidate",
    )
    failure_time = _time(receipt["deployed_at"])
    # Legacy events omit artifact digest. Both channel and immutable bytes plus
    # unchanged pointer age and the original digest-verified updater outcome are required.
    require(
        pointer_info.st_mtime <= failure_time
        and _safe_file(pointer_path.parent / artifact, uid).st_mtime <= failure_time,
        "pointer or artifact changed after failed attempt",
    )
    for event in events[events.index(receipt) + 1 :]:
        if event.get("environment") == "production":
            require(
                _time(event["deployed_at"]) >= failure_time,
                "deployment ledger time order conflicts with recovery",
            )
            require(
                event.get("status") == "failed" and _event_matches(event, pending),
                "later deployment outcome conflicts with recovery",
            )
    _log_corroborates(updater_log, uid, receipt, pending)
    require(
        _read(pointer_path, uid, 65536) == pointer_bytes,
        "pending pointer changed during verification",
    )
    return {
        "approval": approval,
        "failed_receipt": receipt,
        "old_manifest_sha256": approval["expected_pending_manifest_sha256"],
        "old_manifest": pending,
    }


def verify_native_abi(archive_path, target_glibc=None):
    """Inspect, never load, the exact x86_64 native module against server libc."""
    if target_glibc is None:
        target = subprocess.check_output(
            ["getconf", "GNU_LIBC_VERSION"], text=True
        ).strip()
        require(target.startswith("glibc "), "server libc identity unavailable")
        target_glibc = target.split()[1]

    def version(value):
        require(
            isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", value),
            "invalid libc version",
        )
        return tuple(map(int, value.split(".")))

    with (
        tempfile.TemporaryDirectory(prefix="fhd-recovery-abi-") as tmp,
        tarfile.open(archive_path, "r:*") as archive,
    ):
        members = [
            item
            for item in archive.getmembers()
            if item.name.removeprefix("./") == "xcagi_core/xcagi_core.abi3.so"
        ]
        require(
            len(members) == 1
            and members[0].isfile()
            and 0 < members[0].size <= 128 * 1024 * 1024,
            "missing or unsafe native release member",
        )
        target_file = Path(tmp) / "native.so"
        with archive.extractfile(members[0]) as src, target_file.open("wb") as dst:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(block)
        header = subprocess.check_output(["readelf", "-h", str(target_file)], text=True)
        require(
            "ELF64" in header and "X86-64" in header.upper(),
            "wrong native server architecture",
        )
        info = subprocess.check_output(
            ["readelf", "--version-info", str(target_file)], text=True
        )
        require("Version needs section" in info, "native ELF requirements unavailable")
        needs = info.split("Version needs section", 1)[1]
        require(
            "GLIBC_PRIVATE" not in needs, "native module requires private libc symbols"
        )
        values = re.findall(r"Name:\s+GLIBC_([0-9]+(?:\.[0-9]+){1,2})\b", needs)
        require(
            bool(values) and max(map(version, values)) <= version(target_glibc),
            "native release exceeds target server glibc",
        )
        return {
            "target_glibc": target_glibc,
            "max_required_glibc": max(values, key=version),
        }


def verify_active_health(root, approval, uid=0):
    """Reuse the installed release identity and health verifier before recovery."""
    root = Path(root)
    verifier = root / "scripts/deploy/lib/verify_release_identity.sh"
    _safe_file(verifier, uid)
    admin_digest = (
        _read(root / ".deploy-admin-console-sha256", uid, 256).decode().strip()
    )
    require(
        HEX64.fullmatch(admin_digest), "active management asset identity unavailable"
    )
    subprocess.run(
        [
            "bash",
            "-c",
            'set -e; . "$1"; verify_release_health_identity "$2" "$3" "" "$4" "$5"',
            "recovery",
            str(verifier),
            "http://127.0.0.1:5100/api/health?lite=true",
            approval["expected_active_sha"],
            approval["expected_active_artifact_sha256"],
            admin_digest,
        ],
        check=True,
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "BASH_ENV"},
    )
    return admin_digest


def _github_json(path):
    return json.loads(subprocess.check_output(["gh", "api", path], text=True))


def github_dispatch_envelope(new_sha, *, server_only=False):
    """Only the explicit authenticated GitHub dispatch provides a recovery envelope."""
    import base64

    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        return ""
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    require(
        bool(event_path) and os.environ.get("GITHUB_ACTIONS") == "true",
        "missing official dispatch environment",
    )
    event = json.loads(Path(event_path).read_text())
    inputs = event.get("inputs", {})
    if not server_only and inputs.get("recover_failed_pending") not in (True, "true"):
        return ""
    require(
        os.environ.get("GITHUB_REPOSITORY") == REPOSITORY
        and os.environ.get("GITHUB_REF") == "refs/heads/main",
        "wrong release dispatch repository or branch",
    )
    run_id, attempt = (
        os.environ.get("GITHUB_RUN_ID", ""),
        os.environ.get("GITHUB_RUN_ATTEMPT", ""),
    )
    require(
        re.fullmatch(r"[1-9][0-9]*", run_id) and re.fullmatch(r"[1-9][0-9]*", attempt),
        "missing verified workflow identity",
    )
    run = _github_json(f"repos/{REPOSITORY}/actions/runs/{run_id}")
    require(
        str(run.get("id")) == run_id and str(run.get("run_attempt")) == attempt,
        "workflow approval identity differs",
    )
    actor = run.get("actor", {}).get("login", "")
    raw_trigger = (run.get("triggering_actor") or {}).get("login")
    env_trigger = os.environ.get("GITHUB_TRIGGERING_ACTOR")
    if int(attempt) > 1:
        require(
            bool(raw_trigger and env_trigger),
            "rerun lacks authenticated triggering administrator",
        )
    trigger = raw_trigger or actor
    require(
        all(re.fullmatch(r"[A-Za-z0-9-]{1,39}", name) for name in (actor, trigger)),
        "invalid GitHub administrator identity",
    )
    require(
        actor == os.environ.get("GITHUB_ACTOR") and trigger == (env_trigger or actor),
        "GitHub actor identity differs",
    )
    from urllib.parse import quote

    perms = []
    for name in (actor, trigger):
        perms.append(
            _github_json(
                f"repos/{REPOSITORY}/collaborators/{quote(name, safe='')}/permission"
            )
        )
    verified = dispatch_approval(inputs, run, *perms, new_sha, server_only=server_only)
    return base64.b64encode(json.dumps(verified, sort_keys=True).encode()).decode()


if __name__ == "__main__":
    import sys

    require(
        (len(sys.argv) == 2 or (len(sys.argv) == 3 and sys.argv[2] == "--server-only"))
        and HEX40.fullmatch(sys.argv[1]),
        "exact new release SHA required",
    )
    print(github_dispatch_envelope(sys.argv[1], server_only=len(sys.argv) == 3))
