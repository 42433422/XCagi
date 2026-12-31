from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from modstore_server import mod_hotfix_officer as officer
from scripts.dev import mod_publish_plan


def _git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def _commit(root):
    _git(root, "add", "xc")
    _git(root, "commit", "-qm", "synthetic public Mod")
    sha = _git(root, "rev-parse", "HEAD")
    _git(root, "update-ref", "refs/remotes/origin/main", sha)
    return sha


@pytest.fixture
def push_receipt(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Fixture")
    _git(root, "config", "user.email", "fixture@example.invalid")
    mod = root / "xc/mods/synthetic-ui"
    mod.mkdir(parents=True)
    manifest = {
        "id": "synthetic-ui",
        "version": "1.0.0",
        "scope": "global",
        "artifact": "mod",
        "public_listing": True,
    }
    (mod / "manifest.json").write_text(json.dumps(manifest))
    (mod / "frontend").mkdir()
    (mod / "frontend/label.json").write_text('{"title":"old"}')
    (root / "xc/config").mkdir()
    (root / "xc/config/duty_roster.json").write_text("{}")
    (root / "xc/CHANGELOG.md").write_text("## Unreleased\n")
    base = _commit(root)
    manifest["version"] = "1.0.1"
    (mod / "manifest.json").write_text(json.dumps(manifest))
    (mod / "frontend/label.json").write_text('{"title":"new"}')
    (root / "xc/CHANGELOG.md").write_text("## Unreleased\n- Synthetic UI\n")
    sha = _commit(root)
    filepath = tmp_path / "source-plan.json"
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mod_publish_plan",
            "--source-sha",
            sha,
            "--base-sha",
            base,
            "--repository",
            officer.REPO,
            "--public-only",
            "--plan-only",
            "--output",
            str(filepath),
        ],
    )
    assert mod_publish_plan.main() == 0
    report = json.loads(filepath.read_text())
    digest = "sha256:" + hashlib.sha256(filepath.read_bytes()).hexdigest()
    run = {
        "path": f".github/workflows/{officer.WORKFLOW}",
        "event": "push",
        "head_branch": "main",
        "head_repository": {"full_name": officer.REPO},
        "head_sha": sha,
        "id": 10,
        "status": "completed",
        "conclusion": "success",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    artifact = {"name": "mod-source-plan", "id": 20, "digest": digest, "expired": False}
    return report, run, artifact


def test_real_officer_ledger_tracks_only_advisory_source_and_deduplicates(
    push_receipt, tmp_path, monkeypatch
):
    from modstore_server import autonomy_posthoc_github, employee_autonomy_service as service
    from modstore_server.models import PendingBriefTask

    report, run, artifact = push_receipt
    catalog = {}

    def fetch(path, _params):
        if path.endswith("/runs"):
            return {"workflow_runs": [run]}
        assert path.endswith("/runs/10/artifacts")
        return {"total_count": 1, "artifacts": [artifact]}

    def read_plan(aid, digest):
        assert (aid, digest) == (artifact["id"], artifact["digest"])
        return copy.deepcopy(report)

    def read_catalog(mid, version):
        assert (mid, version) == ("synthetic-ui", "1.0.1")
        return catalog or None

    engine = create_engine(f"sqlite:///{tmp_path/'officer.db'}")
    PendingBriefTask.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(service, "get_session_factory", lambda: factory)
    monkeypatch.setattr(service, "_publish_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(autonomy_posthoc_github, "_default_fetch_json", fetch)
    monkeypatch.setattr(officer, "_read_plan", read_plan)
    monkeypatch.setattr(officer, "_read_catalog", read_catalog)
    try:
        result = officer.monitor_officer_hotfix()
        assert result["candidates"][0]["release_authorized"] is False
        assert (
            result["candidates"][0]["packages"][0]["catalog_state"]
            == "requires_original_publication_verification"
        )
        officer.monitor_officer_hotfix()
        with factory() as db:
            rows = db.query(PendingBriefTask).all()
            assert len(rows) == 1 and rows[0].owner_employee_id == "deploy-release-officer"
            assert "原审批" in rows[0].task_brief and "签署或配置缺失时阻塞" in rows[0].task_brief
            assert json.loads(rows[0].payload_json)["release_authorized"] is False
        # Matching public receipt changes the follow-up stage, not installed/accepted state.
        catalog.update(
            id="synthetic-ui",
            version="1.0.1",
            sha256="a" * 64,
            automation_provenance={
                "source_repository": officer.REPO,
                "source_sha": run["head_sha"],
                "package_sha256": "a" * 64,
            },
        )
        result = officer.monitor_officer_hotfix()
        assert (
            result["candidates"][0]["packages"][0]["catalog_state"]
            == "visible_pending_signed_install_acceptance"
        )
        officer.monitor_officer_hotfix()
        with factory() as db:
            assert db.query(PendingBriefTask).count() == 2
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong-source",
        "self-authorized",
        "foreign-repo",
        "failed-workflow",
        "expired-artifact",
        "wrong-scope",
    ],
)
def test_officer_rejects_or_ignore_non_authoritative_evidence(push_receipt, mutation):
    report, run, artifact = push_receipt
    if mutation == "wrong-source":
        report["source_sha"] = "a" * 40
    elif mutation == "self-authorized":
        report["host_hotfix"]["release_authorized"] = True
    elif mutation == "foreign-repo":
        run["head_repository"]["full_name"] = "fixture/other"
    elif mutation == "failed-workflow":
        run["conclusion"] = "failure"
    elif mutation == "expired-artifact":
        artifact["expired"] = True
    elif mutation == "wrong-scope":
        report["host_hotfix"]["sources"] = ["xc/mods/other"]

    def fetch(path, _params):
        return (
            {"workflow_runs": [run]}
            if path.endswith("/runs")
            else {"total_count": 1, "artifacts": [artifact]}
        )

    args = (
        fetch,
        lambda *_: report,
        lambda *_: pytest.fail("must not read catalog"),
        datetime.now(timezone.utc),
    )
    if mutation == "foreign-repo":
        assert officer.inspect_officer_hotfix(*args) == []
    elif mutation == "failed-workflow":
        result = officer.inspect_officer_hotfix(*args)
        assert result[0]["state"] == "planning_blocked" and result[0]["release_authorized"] is False
        assert result[0]["packages"] == []
    else:
        with pytest.raises(ValueError):
            officer.inspect_officer_hotfix(*args)
