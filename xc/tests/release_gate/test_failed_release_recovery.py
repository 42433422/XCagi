from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

MODULE = (
    Path(__file__).resolve().parents[2]
    / "scripts/deploy/lib/failed_release_recovery.py"
)
SPEC = importlib.util.spec_from_file_location("failed_release_recovery", MODULE)
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)
LIVE, PENDING, NEW = "a" * 40, "b" * 40, "c" * 40
ACT_DIGEST = "d" * 64
F_ID = "e" * 12


def sha(data):
    return hashlib.sha256(data).hexdigest()


def exact_inputs(**extra):
    return dict(
        recover_failed_pending="true",
        expected_active_sha=LIVE,
        expected_active_artifact_sha256=ACT_DIGEST,
        expected_pending_sha=PENDING,
        expected_pending_artifact_sha256="f" * 64,
        expected_pending_manifest_sha256="0" * 64,
        failed_deploy_id=F_ID,
        expected_new_sha=NEW,
        **extra,
    )


def run_identity():
    repo = {"full_name": recovery.REPOSITORY, "id": recovery.REPOSITORY_ID}
    return {
        "event": "workflow_dispatch",
        "path": ".github/workflows/publish-release.yml",
        "head_branch": "main",
        "head_sha": NEW,
        "status": "in_progress",
        "repository": repo,
        "head_repository": repo,
        "actor": {"login": "operator"},
        "triggering_actor": {"login": "operator"},
        "id": 100,
        "run_attempt": 1,
    }


def permission(level="admin", login="operator"):
    return {"permission": level, "user": {"login": login}}


def test_admin_dispatch_exact_and_non_admin_denied():
    approved = recovery.dispatch_approval(
        exact_inputs(), run_identity(), permission(), permission(), NEW
    )
    assert approved["approval_source"] == "official_admin_workflow_dispatch"
    for changed_run, left, right in (
        ({**run_identity(), "event": "workflow_run"}, permission(), permission()),
        (run_identity(), permission("write"), permission()),
        (run_identity(), permission(), permission("write")),
        ({**run_identity(), "repository": {"id": 999}}, permission(), permission()),
        ({**run_identity(), "status": "completed"}, permission(), permission()),
        ({**run_identity(), "head_sha": PENDING}, permission(), permission()),
        (
            {k: v for k, v in run_identity().items() if k != "head_sha"},
            permission(),
            permission(),
        ),
    ):
        with pytest.raises(RuntimeError):
            recovery.dispatch_approval(exact_inputs(), changed_run, left, right, NEW)
    with pytest.raises(RuntimeError):
        recovery.dispatch_approval(
            {**exact_inputs(), "recover_failed_pending": "false"},
            run_identity(),
            permission(),
            permission(),
            NEW,
        )
    with pytest.raises(RuntimeError):
        recovery.dispatch_approval(
            exact_inputs(), run_identity(), permission(), permission(), "1" * 40
        )


@pytest.fixture
def context(tmp_path):
    root = tmp_path / "live"
    channel = tmp_path / "stable" / "server"
    builds = tmp_path / "builds"
    immutable = builds / "1.0.2.4" / PENDING / "server"
    for p in (root, channel, immutable):
        p.mkdir(parents=True)
    (root / ".deploy-git-sha").write_text(LIVE)
    (root / ".deploy-sha256").write_text(ACT_DIGEST)
    data = b"synthetic already-failed archive, no customer data"
    artifact = "fhd-full-synthetic.tar.gz"
    pending = {
        "version": "1.0.2.4",
        "channel": "stable",
        "deploy_mode": "tarball",
        "git_sha": PENDING,
        "sha256": sha(data),
        "artifact": artifact,
    }
    raw = json.dumps(pending, sort_keys=True).encode()
    pointer = channel / "fhd-manifest.json"
    pointer.write_bytes(raw)
    (immutable / f"fhd-manifest.{sha(raw)[:12]}.json").write_bytes(raw)
    archive = channel / artifact
    archive.write_bytes(data)
    (immutable / artifact).write_bytes(data)
    now = datetime.now(UTC)
    old = (now - timedelta(minutes=5)).timestamp()
    for p in (pointer, archive):
        os.utime(p, (old, old))
    receipt = {
        "deploy_id": F_ID,
        "deployed_at": now.isoformat(),
        "status": "failed",
        "restored_at": None,
        "environment": "production",
        "source_workflow": "fhd-auto-update",
        "head_branch": "main",
        "deploy_mode": "tarball",
        "version": pending["version"],
        "git_sha": PENDING,
    }
    ledger = tmp_path / "dora.jsonl"
    ledger.write_text(json.dumps(receipt) + "\n")
    log = tmp_path / "updater.log"
    log.write_text(
        f"[time] 发现新版本 version={pending['version']} sha={PENDING}，开始 tarball 应用\n"
        + json.dumps(receipt)
        + "\n"
    )
    inputs = {
        **exact_inputs(),
        "expected_pending_artifact_sha256": pending["sha256"],
        "expected_pending_manifest_sha256": sha(raw),
    }
    approved = recovery.dispatch_approval(
        inputs, run_identity(), permission(), permission(), NEW
    )
    return (
        {
            "approval": approved,
            "pointer_path": pointer,
            "root": root,
            "builds_root": builds,
            "ledger_path": ledger,
            "updater_log": log,
            "new_sha": NEW,
            "uid": os.getuid(),
        },
        pending,
        receipt,
        raw,
        archive,
        immutable,
    )


def verify(ctx):
    return recovery.verify_pending_failure(**ctx[0])


def test_failed_candidate_exact_immutable_and_receipt_without_writing(context):
    cfg, pending, receipt, raw, _, _ = context
    result = verify(context)
    assert result["old_manifest"] == pending and result["failed_receipt"] == receipt
    assert cfg["pointer_path"].read_bytes() == raw


@pytest.mark.parametrize(
    "case",
    [
        "pointer",
        "active",
        "archive",
        "immutable",
        "failed_receipt",
        "later_success",
        "same_second_success",
        "newer_pointer",
        "missing_log",
        "frozen",
        "transaction",
        "bad_mode",
        "approval",
        "new_sha",
    ],
)
def test_declines_unproven_or_changed_failure(context, case):
    cfg, pending, receipt, raw, archive, immutable = context
    pointer = cfg["pointer_path"]
    if case == "pointer":
        pointer.write_bytes(raw + b"\n")
    elif case == "active":
        (cfg["root"] / ".deploy-git-sha").write_text("9" * 40)
    elif case == "archive":
        archive.write_bytes(b"changed")
    elif case == "immutable":
        (immutable / pending["artifact"]).write_bytes(b"different")
    elif case == "failed_receipt":
        cfg["ledger_path"].write_text(
            json.dumps({**receipt, "status": "success"}) + "\n"
        )
    elif case in {"later_success", "same_second_success"}:
        later = {
            **receipt,
            "deploy_id": "5" * 12,
            "deployed_at": receipt["deployed_at"]
            if case == "same_second_success"
            else (datetime.now(UTC) + timedelta(seconds=2)).isoformat(),
            "status": "success",
        }
        with cfg["ledger_path"].open("a") as f:
            f.write(json.dumps(later) + "\n")
    elif case == "newer_pointer":
        os.utime(pointer, None)
    elif case == "missing_log":
        cfg["updater_log"].write_text(json.dumps(receipt))
    elif case == "frozen":
        Path(str(pointer) + ".frozen").touch()
    elif case == "transaction":
        (cfg["root"] / ".deploy-identity-pending").touch()
    elif case == "bad_mode":
        cfg["ledger_path"].chmod(0o666)
    elif case == "approval":
        cfg["approval"]["approval_source"] = "manual"
    elif case == "new_sha":
        cfg["new_sha"] = "8" * 40
    current = pointer.read_bytes()
    with pytest.raises(RuntimeError):
        verify(context)
    assert pointer.read_bytes() == current


@pytest.mark.parametrize(
    "required,accept", [("2.28", True), ("2.39", False), ("PRIVATE", False)]
)
def test_abi_requirements_no_binary_execution(tmp_path, monkeypatch, required, accept):
    archive = tmp_path / "synthetic.tar.gz"
    data = b"not executable: mocked readelf checks only"
    with tarfile.open(archive, "w:gz") as stream:
        item = tarfile.TarInfo("./xcagi_core/xcagi_core.abi3.so")
        item.size = len(data)
        stream.addfile(item, io.BytesIO(data))

    def inspect(args, **kwargs):
        assert args[0] == "readelf"
        return (
            "ELF64 X86-64"
            if args[1] == "-h"
            else f"Version needs section\n Name: GLIBC_{required}  Flags: none\n"
        )

    monkeypatch.setattr(recovery.subprocess, "check_output", inspect)
    if accept:
        assert (
            recovery.verify_native_abi(archive, "2.28")["max_required_glibc"] == "2.28"
        )
    else:
        with pytest.raises(RuntimeError):
            recovery.verify_native_abi(archive, "2.28")


def test_rerun_requires_real_triggering_administrator(tmp_path, monkeypatch):
    run = {**run_identity(), "run_attempt": 2, "triggering_actor": None}
    with pytest.raises(RuntimeError, match="rerun lacks"):
        recovery.dispatch_approval(exact_inputs(), run, permission(), permission(), NEW)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": exact_inputs()}))
    for key, value in {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": recovery.REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ID": "100",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_ACTOR": "operator",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_TRIGGERING_ACTOR", raising=False)
    actual = {
        **run_identity(),
        "run_attempt": 2,
        "triggering_actor": {"login": "reviewer"},
    }
    monkeypatch.setattr(recovery, "_github_json", lambda _: actual)
    with pytest.raises(RuntimeError, match="rerun lacks"):
        recovery.github_dispatch_envelope(NEW)
    monkeypatch.setenv("GITHUB_TRIGGERING_ACTOR", "reviewer")

    def github(path):
        if "/actions/runs/" in path:
            return actual
        return permission("write", "reviewer") if "/reviewer/" in path else permission()

    monkeypatch.setattr(recovery, "_github_json", github)
    with pytest.raises(RuntimeError, match="administrator"):
        recovery.github_dispatch_envelope(NEW)


def test_recovery_pointer_receipt_follows_exact_readback():
    source = (MODULE.parents[1] / "fhd-push-release.sh").read_text()
    before = source.index('preserve_recovery("verified_intent")')
    write = source.index("atomic_bytes(target, manifest_bytes, 0o644)", before)
    read = source.index("promoted = target.read_bytes()", write)
    check = source.index(
        'hashlib.sha256(promoted).hexdigest() != recovery_receipt["new_manifest_sha256"]',
        read,
    )
    receipt = source.index('preserve_recovery("pointer_promoted")', check)
    assert before < write < read < check < receipt


@pytest.mark.parametrize(
    "pending,new,ok",
    [
        ("1.0.2.4", "1.0.2.7", True),
        ("1.0.2.7", "1.0.2.7", True),
        ("1.0.2.9", "1.0.2.7", False),
        ("1.0.3", "1.0.2.7", False),
        ("1.0.2.4", "invalid", False),
    ],
)
def test_recovery_version_is_actual_forward_not_downgrade(pending, new, ok):
    if ok:
        recovery.verify_forward_versions(pending, new)
    else:
        with pytest.raises(RuntimeError):
            recovery.verify_forward_versions(pending, new)


def test_real_git_pending_ancestry_and_wrong_identity(tmp_path):
    import subprocess

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(tmp_path), *args], text=True, stderr=subprocess.DEVNULL
        ).strip()

    def commit_version(version):
        version_file = tmp_path / "xc" / "VERSION.md"
        version_file.parent.mkdir(exist_ok=True)
        version_file.write_text(f"| **XCAGI 稳定产品版本** | `{version}` |\n")
        git("add", "xc/VERSION.md")
        git("commit", "-m", version)
        return git("rev-parse", "HEAD")

    git("init", "-b", "main")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Synthetic fixture")
    active = commit_version("1.0.2.3")
    pending = commit_version("1.0.2.4")
    git("checkout", "-b", "unrelated")
    side = commit_version("1.0.2.6")
    git("checkout", "main")
    new = commit_version("1.0.2.7")
    approval = {
        "expected_active_sha": active,
        "expected_pending_sha": pending,
        "expected_new_sha": new,
    }
    versions = recovery.verify_pending_ancestry(tmp_path, approval, new)
    assert versions == dict(
        expected_active_version="1.0.2.3",
        expected_pending_version="1.0.2.4",
        expected_new_version="1.0.2.7",
    )
    recovery.verify_recovery_versions(
        versions, {"version": "1.0.2.4"}, {"version": "1.0.2.7"}
    )
    for wrong in (side, new, "f" * 40):
        with pytest.raises(RuntimeError):
            recovery.verify_pending_ancestry(
                tmp_path, {**approval, "expected_pending_sha": wrong}, new
            )
    with pytest.raises(RuntimeError):
        recovery.verify_pending_ancestry(
            tmp_path, {**approval, "expected_new_sha": side}, new
        )
    high_active = commit_version("1.0.2.9")
    new_lower = commit_version("1.0.2.8")
    with pytest.raises(RuntimeError, match="downgrade"):
        recovery.verify_pending_ancestry(
            tmp_path,
            {
                "expected_active_sha": high_active,
                "expected_pending_sha": pending,
                "expected_new_sha": new_lower,
            },
            new_lower,
        )

    # Normal server-only update accepts a distinct descendant within the same product version, not a replay, side branch, or client-version bump.
    git("commit", "--allow-empty", "-m", "same 1.0.2.8 hotfix")
    same_version = git("rev-parse", "HEAD")
    recovery.verify_normal_server_forward(tmp_path, new_lower, same_version)
    for old, target in (
        (same_version, same_version),
        (high_active, new_lower),
        (active, pending),
        (side, new),
        (new_lower, high_active),
    ):
        with pytest.raises(RuntimeError):
            recovery.verify_normal_server_forward(tmp_path, old, target)


def test_manifest_versions_must_match_frozen_approval_and_active_not_downgrade():
    versions = dict(
        expected_active_version="1.0.2.3",
        expected_pending_version="1.0.2.4",
        expected_new_version="1.0.2.7",
    )
    for approved, pending, new in (
        (versions, "1.0.2.5", "1.0.2.7"),
        (versions, "1.0.2.4", "1.0.2.8"),
        ({**versions, "expected_active_version": "1.0.2.9"}, "1.0.2.4", "1.0.2.7"),
    ):
        with pytest.raises(RuntimeError):
            recovery.verify_recovery_versions(
                approved, {"version": pending}, {"version": new}
            )


def test_normal_server_only_dispatch_requires_explicit_mode_and_admin():
    inputs = dict(
        run_id="server:800",
        run_attempt="2",
        recover_failed_pending="false",
        expected_new_sha=NEW,
    )
    approved = recovery.dispatch_approval(
        inputs, run_identity(), permission(), permission(), NEW, server_only=True
    )
    assert approved["approval_source"] == "official_admin_server_only_dispatch"
    assert approved["candidate_run_id"] == "800"
    assert approved["candidate_run_attempt"] == "2"
    assert "expected_pending_sha" not in approved and "failed_deploy_id" not in approved
    for changed in (
        {**inputs, "run_id": "800"},
        {**inputs, "recover_failed_pending": "true"},
        {**inputs, "expected_pending_sha": PENDING},
        {**inputs, "failed_deploy_id": F_ID},
        {**inputs, "expected_active_sha": LIVE},
        {**inputs, "expected_new_sha": LIVE},
        {**inputs, "run_attempt": "0"},
    ):
        with pytest.raises(RuntimeError):
            recovery.dispatch_approval(
                changed,
                run_identity(),
                permission(),
                permission(),
                NEW,
                server_only=True,
            )
    with pytest.raises(RuntimeError):
        recovery.dispatch_approval(
            inputs,
            run_identity(),
            permission("write"),
            permission(),
            NEW,
            server_only=True,
        )
    with pytest.raises(RuntimeError):
        recovery.dispatch_approval(
            inputs,
            {**run_identity(), "head_sha": PENDING},
            permission(),
            permission(),
            NEW,
            server_only=True,
        )
    with pytest.raises(RuntimeError):
        recovery.dispatch_approval(
            inputs, run_identity(), permission(), permission(), NEW
        )
