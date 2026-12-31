"""release_train orchestrator 骨架冒烟。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import modstore_server.models as models

pytestmark = pytest.mark.release_gate


def test_orchestrator_installer_day_plan(tmp_path: Path, monkeypatch) -> None:
    models._engine = None
    models._SessionFactory = None
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "orch.sqlite"))
    monkeypatch.setenv("MODSTORE_RELEASE_TRAIN_JSON", str(tmp_path / "rt.json"))
    monkeypatch.setenv("MODSTORE_DAILY_ORCHESTRATOR_DIGEST_MODE", "shadow")
    monkeypatch.setenv("MODSTORE_RELEASE_TRAIN_REQUIRE_PHASE_A", "0")
    models.init_db()

    from modstore_server.daily_release_train_orchestrator_job import (
        run_daily_release_train_orchestrator_job,
    )
    from modstore_server.models import DailyDigestRecord, get_session_factory

    sf = get_session_factory()
    with sf() as session:
        row = DailyDigestRecord(
            day="2026-06-04",
            subject="test",
            release_train_before="1.0.0.9",
            release_train_after="1.0.1.0",
            release_kind="installer",
        )
        session.add(row)
        session.commit()
        rid = int(row.id)

    (tmp_path / "rt.json").write_text(
        json.dumps({"current": "1.0.1.0", "day_index": 10}), encoding="utf-8"
    )

    out = run_daily_release_train_orchestrator_job(record_id=rid)
    assert out["ok"] is True
    assert out["release_kind"] == "installer"
    assert out["push_installer"] is True
    assert out["installer_plan"]["steps"]
    assert out.get("phase_b", {}).get("lines") == ["P-W", "S-R"]
    assert out.get("phase_c", {}).get("employee_chain")
    assert out.get("phase_c_pipeline", {}).get("planned_steps")

    with sf() as session:
        row2 = session.get(DailyDigestRecord, rid)
        meta = json.loads(row2.vibe_prep_meta_json or "{}")
    audit = meta.get("orchestrator_audit") or {}
    assert audit.get("orchestrator_mode") == "shadow"
    assert audit.get("shadow") is True

    models._engine = None
    models._SessionFactory = None


def test_release_officer_follows_candidate_and_deduplicates(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from modstore_server import (
        release_train_digest as duty,
        autonomy_posthoc_github as github,
    )
    from modstore_server.employee_autonomy_service import PendingBriefTask

    now = datetime.now(UTC)
    sha = "a" * 40
    run = dict(
        path=".github/workflows/build-all-packages.yml",
        head_branch="main",
        event="workflow_dispatch",
        head_repository={"full_name": "42433422/XCagi"},
        head_commit={"message": "chore(release): nightly candidate 1.2.3.4 from daily changelog"},
        id=123,
        head_sha=sha,
        created_at=now.isoformat(),
        updated_at=now.isoformat(),
        run_attempt=2,
        status="in_progress",
    )
    job = dict(
        name="macOS arm64",
        status="in_progress",
        head_sha=sha,
        run_id=123,
        run_attempt=2,
    )

    def fetch(path, params):
        if path.endswith("/contents/xc/VERSION.md"):
            import base64
            import hashlib

            data = "| **XCAGI 稳定产品版本** | `1.2.3.4` |".encode()
            assert params == {"ref": sha}
            return {
                "type": "file",
                "path": "xc/VERSION.md",
                "encoding": "base64",
                "size": len(data),
                "sha": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(),
                "content": base64.b64encode(data).decode(),
            }
        if path.endswith("/jobs"):
            return {"total_count": 1, "jobs": [job]}
        return {"workflow_runs": [dict(run, head_commit={"message": "other"}), run]}

    def check():
        return duty.inspect_nightly_release(fetch, now, lambda url: manifest)["state"]

    manifest = dict(
        version="1.2.3.4",
        download_version="1.2.3.4",
        release_ready=True,
        git_sha=sha,
        build_workflow_run_id=123,
    )
    assert check() == "building"
    run.update(status="completed", conclusion="success")
    job.update(status="completed", conclusion="success")
    assert check() == "manifest_matched"
    manifest["build_workflow_run_id"] = 99
    assert check() == "awaiting_publication"
    run["updated_at"] = (now - timedelta(hours=2)).isoformat()
    assert check() == "publication_overdue"
    job["head_sha"] = "b" * 40
    with pytest.raises(ValueError):
        check()
    job.update(head_sha=sha, conclusion="failure")
    run["conclusion"] = "failure"
    monkeypatch.setattr(github, "_default_fetch_json", fetch)
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "monitor.sqlite"))
    monkeypatch.setattr(models, "_engine", None)
    monkeypatch.setattr(models, "_SessionFactory", None)
    models.init_db()
    for _ in range(2):
        with pytest.raises(RuntimeError, match="nightly:123:2:build_blocked"):
            duty.monitor_officer_release()
    with models.get_session_factory()() as db:
        row = db.query(PendingBriefTask).filter_by(source_ref="nightly:123:2:build_blocked").one()
        assert row.owner_employee_id == "deploy-release-officer"
