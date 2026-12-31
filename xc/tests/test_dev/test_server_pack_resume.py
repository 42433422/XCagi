import base64
import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path
import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts/deploy/lib/server_pack_resume.py"
)
SPEC = importlib.util.spec_from_file_location("server_pack_resume", SCRIPT)
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)


def H(x):
    return hashlib.sha256(x).hexdigest()


SRC = "a" * 40
WF = "b" * 40
CTX = dict(
    run="100",
    attempt="2",
    workflow_sha=WF,
    source=SRC,
    build_run="90",
    build_attempt="1",
)


def receipt():
    raw_archive = b"fixture archive"
    digest = H(raw_archive)
    manifest = dict(
        admin_console_sha256="c" * 64,
        archive_verifier_sha256="d" * 64,
        product="fhd-full",
        channel="stable",
        version="1.0.2.7",
        git_sha=SRC,
        release_id=f"xcagi-1.0.2.7-{SRC}",
        deploy_mode="tarball",
        artifact=f"fhd-full-1.0.2.7-{SRC[:12]}-{digest[:12]}.tar.gz",
        sha256=digest,
        built_at="2026-12-31T00:00:00Z",
        commit_at="2026-12-31T00:00:00Z",
    )
    raw = json.dumps(manifest, indent=2, sort_keys=True).encode()
    rec = dict(
        schema=1,
        **{**CTX, "attempt": "1"},
        archive_size=len(raw_archive),
        manifest_b64=base64.b64encode(raw).decode(),
        manifest_sha256=H(raw),
    )
    return rec, raw, raw_archive


def fake(
    monkeypatch,
    *,
    rec_change=None,
    job_change=None,
    prior_change=None,
    artifact_change=None,
    no_receipt=False,
    bad_zip=False,
):
    rec, raw, archive = receipt()
    if rec_change:
        rec.update(rec_change)
    raw_rec = json.dumps(rec).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("wrong.json" if bad_zip else "server-pack-receipt.json", raw_rec)
    zipped = buf.getvalue()
    repo = dict(id=m.REPO_ID, full_name=m.REPO)
    current = dict(
        id=100,
        run_attempt=2,
        path=m.WORKFLOW,
        head_sha=WF,
        head_branch="main",
        event="workflow_dispatch",
        repository=repo,
        head_repository=repo,
        status="in_progress",
    )
    prior = {
        **current,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "failure",
        "run_started_at": "2026-12-31T00:00:00Z",
        "updated_at": "2026-12-31T01:00:00Z",
    }
    if prior_change:
        prior.update(prior_change)
    job = dict(
        name=m.JOB,
        head_sha=WF,
        run_attempt=1,
        status="completed",
        conclusion="failure",
        steps=[
            dict(name=m.PACK, conclusion="success"),
            dict(name=m.RECEIPT, conclusion="skipped" if no_receipt else "success"),
            dict(name=m.HANDOFF, conclusion="failure"),
        ],
    )
    if job_change:
        job.update(job_change)
    artifact = dict(
        id=44,
        name="fhd-server-pack-receipt-100-1",
        expired=False,
        digest="sha256:" + H(zipped),
        workflow_run=dict(
            id=100, head_sha=WF, repository_id=m.REPO_ID, head_repository_id=m.REPO_ID
        ),
        created_at="2026-12-31T00:30:00Z",
    )
    if artifact_change:
        artifact.update(artifact_change)

    def json_api(path):
        if path.endswith("/runs/100"):
            return current
        if path.endswith("/attempts/1"):
            return prior
        if "/jobs?" in path:
            return {"jobs": [job]}
        if "/artifacts?" in path:
            return {"artifacts": [artifact]}
        raise AssertionError(path)

    monkeypatch.setattr(m, "json_api", json_api)
    monkeypatch.setattr(m, "api", lambda path: zipped)
    return raw, raw_rec, archive


def test_same_run_verified_receipt_reuses_only_metadata(tmp_path, monkeypatch):
    raw, raw_rec, _ = fake(monkeypatch)
    assert m.restore(tmp_path, CTX)
    assert (tmp_path / "fhd-manifest.json").read_bytes() == raw
    assert (tmp_path / "resume-pack-receipt.json").read_bytes() == raw_rec
    assert m.verify_local_resume(tmp_path, CTX)["archive_size"] > 0
    assert len(list(tmp_path.iterdir())) == 2
    (tmp_path / "fhd-manifest.json").write_bytes(b"changed")
    with pytest.raises(ValueError):
        m.verify_local_resume(tmp_path, CTX)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rec_change": {"source": "f" * 40}},
        {"rec_change": {"build_run": "91"}},
        {"rec_change": {"attempt": "2"}},
        {"rec_change": {"manifest_sha256": "0" * 64}},
        {"rec_change": {"archive_size": 0}},
        {"job_change": {"head_sha": "f" * 40}},
        {"job_change": {"run_attempt": 2}},
        {"prior_change": {"conclusion": "success"}},
        {"prior_change": {"path": "other.yml"}},
        {"artifact_change": {"expired": True}},
        {"artifact_change": {"digest": "sha256:" + "0" * 64}},
        {"artifact_change": {"workflow_run": {"id": 101, "head_sha": WF}}},
        {"bad_zip": True},
    ],
)
def test_invalid_reuse_evidence_fails_closed(tmp_path, monkeypatch, kwargs):
    fake(monkeypatch, **kwargs)
    with pytest.raises(ValueError):
        m.restore(tmp_path, CTX)
    assert not list(tmp_path.iterdir())


def test_legacy_attempt_without_pack_receipt_does_not_claim_reuse(
    tmp_path, monkeypatch
):
    fake(monkeypatch, no_receipt=True)
    assert m.restore(tmp_path, CTX) is False
    assert m.restore(tmp_path, {**CTX, "attempt": "1"}) is False


def test_record_real_archive_bytes_metadata_only(tmp_path):
    rec, raw, archive = receipt()
    doc = json.loads(raw)
    (tmp_path / doc["artifact"]).write_bytes(archive)
    (tmp_path / "fhd-manifest.json").write_bytes(raw)
    result = m.write_receipt(tmp_path, {**CTX, "attempt": "1"})
    assert result["archive_size"] == len(archive)
    assert result["manifest_sha256"] == H(raw)
    assert raw != archive and "archive_payload" not in result


def test_workflow_uses_same_original_remote_promotion_no_pack_or_transfer_when_resumed():
    import yaml

    root = Path(__file__).resolve().parents[3]
    d = yaml.safe_load((root / ".github/workflows/publish-release.yml").read_text())
    job = d["jobs"]["server-auto-update"]
    assert job["environment"] == "production"
    steps = {s.get("name"): s for s in job["steps"] if s.get("name")}
    assert steps[m.PACK]["if"] == "steps.resume.outputs.available != 'true'"
    assert steps[m.RECEIPT]["with"]["path"].endswith("server-pack-receipt.json")
    assert (
        steps[m.HANDOFF]["env"]["FHD_RESUME_PACK_RECEIPT"]
        == "${{ steps.resume.outputs.available }}"
    )
    push = (root / "xc/scripts/deploy/fhd-push-release.sh").read_text()
    assert (
        "verify_existing_resume" in push
        and "official_same_run_verified_immutable_receipt" in push
    )
    assert (
        "REMOTE_PROMOTE" in push
        and "another release is pending; manifest stays unchanged" in push
    )
    assert "--no-owner --no-group" in push and 'chmod 0600 -- "$part"' in push


def test_remote_resume_command_uses_ssh_separator_argv():
    import subprocess
    import sys

    prefix = m.REMOTE_PROBE.split('if __name__=="__main__":', 1)[0]
    probe = (
        prefix
        + "\n_, separator, root, artifact, expected, size, manifest_sha, manifest_size = sys.argv\nrequire(separator == '--')\nprint(separator, root, artifact)\n"
    )
    got = subprocess.run(
        [
            sys.executable,
            "-",
            "--",
            "/var/www/update/releases/builds/1.0.2.7/sha/server",
            "x.tar.gz",
            "a" * 64,
            "123",
            "b" * 64,
            "654",
        ],
        input=probe,
        text=True,
        capture_output=True,
        check=True,
    )
    assert got.stdout.startswith("-- /var/www/update/releases/builds/")


def test_actual_remote_probe_regular_pair_missing_and_tampered(tmp_path):
    import os

    ns = {"__name__": "isolated_fixture"}
    exec(m.REMOTE_PROBE, ns)
    root = tmp_path / "immutable"
    root.mkdir()
    archive = b"synthetic package"
    manifest = b"synthetic manifest"
    tar = root / "file.tar.gz"
    name = root / ("fhd-manifest." + H(manifest)[:12] + ".json")

    def read():
        return ns["inspect"](
            root,
            tar.name,
            H(archive),
            len(archive),
            H(manifest),
            len(manifest),
            uid=os.geteuid(),
            boundary=tmp_path,
        )

    assert read() == "missing"
    tar.write_bytes(archive)
    tar.chmod(0o600)
    assert read() == "missing"
    name.write_bytes(manifest)
    name.chmod(0o600)
    assert read() == "complete"
    tar.write_bytes(b"different")
    with pytest.raises(RuntimeError):
        read()
    tar.write_bytes(archive)
    tar.chmod(0o666)
    with pytest.raises(RuntimeError):
        read()
    tar.unlink()
    tar.symlink_to(name)
    with pytest.raises(RuntimeError):
        read()


def test_remote_probe_complete_missing_and_invalid_do_not_confuse_resume(
    tmp_path, monkeypatch
):
    fake(monkeypatch)
    assert m.restore(tmp_path, CTX)
    key = tmp_path / "fixture-key"
    key.write_text("synthetic")
    env = dict(
        FHD_PUSH_HOST="host.example.invalid",
        FHD_PUSH_USER="root",
        FHD_PUSH_SSH_KEY=str(key),
    )
    outputs = iter(["complete\n", "missing\n", "untrusted\n"])

    def fake_ssh(cmd, **kw):
        assert cmd[0] == "ssh" and "python3 - --" in cmd[-1]
        assert kw["input"] == m.REMOTE_PROBE and kw["text"] is True
        return next(outputs)

    monkeypatch.setattr(m.subprocess, "check_output", fake_ssh)
    assert m.probe_remote(tmp_path, CTX, env) == "complete"
    assert m.probe_remote(tmp_path, CTX, env) == "missing"
    with pytest.raises(ValueError):
        m.probe_remote(tmp_path, CTX, env)
    # Workflow may rebuild only on cleanly missing, not on probe error or wrong hash.
    import yaml

    root = Path(__file__).resolve().parents[3]
    job = yaml.safe_load((root / ".github/workflows/publish-release.yml").read_text())[
        "jobs"
    ]["server-auto-update"]
    step = next(s for s in job["steps"] if s.get("id") == "resume")
    assert 'if [[ "$status" == missing ]]' in step["run"]
    assert "available=false" in step["run"]
    assert 'test "$status" = complete' in step["run"]
