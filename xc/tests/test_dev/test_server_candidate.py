import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.dev.verify_version_anchors import canonical_version

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/package/build-server-candidate.sh"


def test_server_reuses_same_run_frontend_and_only_publishes_raw_archive_privately():
    workflow = yaml.safe_load(
        (ROOT.parent / ".github/workflows/build-all-packages.yml").read_text()
    )
    job = workflow["jobs"]["server"]
    assert set(job["needs"]) == {"candidate-version", "frontend", "admin-console"}
    assert workflow["permissions"] == {"contents": "read"}
    checkout, frontend, admin, build, receipt, package = job["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert frontend["with"] == {"name": "xcagi-vue-dist", "path": "xc/templates/vue-dist"}
    assert admin["with"] == {"name": "xcagi-admin-console", "path": "xc/templates/admin-vue-dist"}
    admin_job = workflow["jobs"]["admin-console"]
    archive = admin_job["steps"][-1]
    assert archive["id"] == "archive" and archive["with"]["if-no-files-found"] == "error"
    assert archive["with"]["include-hidden-files"] is True
    assert "--stamp-git-sha" in admin_job["steps"][-2]["run"]
    assert archive["with"]["path"] == admin["with"]["path"]
    assert admin_job["outputs"]["archive_sha256"] == "${{ steps.archive.outputs.artifact-digest }}"
    assert build["env"] == {
        "PRODUCT_VERSION": "${{ needs.candidate-version.outputs.version }}",
        "ADMIN_ARCHIVE_ID": "${{ needs.admin-console.outputs.archive_id }}",
        "ADMIN_ARCHIVE_SHA256": "${{ needs.admin-console.outputs.archive_sha256 }}",
    }
    assert build["run"] == "bash " + SCRIPT
    assert receipt["with"]["path"] == "${{ runner.temp }}/xcagi-server-receipt/"
    assert package["with"]["path"] == "${{ runner.temp }}/xcagi-server-package/"
    assert package["if"] == "github.event.repository.private == true"
    assert all(step["with"]["if-no-files-found"] == "error" for step in (receipt, package))


def test_production_builder_uses_pinned_target_rust_without_shipping_compiler():
    """Release uses Dockerfile production; its wheels require a current Rust."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    stages = {}
    matches = list(re.finditer(r"^FROM (\S+) AS (\S+)\s*$", dockerfile, re.MULTILINE))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(dockerfile)
        stages[match[2]] = (match[1], dockerfile[match.end() : end])
    rust_base, _ = stages["rust-toolchain"]
    assert rust_base == (
        "rust:1.96.0-slim-trixie@sha256:"
        "c37af730be4fd8104cbf9aedbd6ab259e51ca2d5437817a0f8680edf66ac6c28"
    )
    build_base, toolchain = stages["rust-python-builder"]
    production_base, production = stages["production"]
    assert (
        build_base
        == production_base
        == (
            "python:3.11-slim-trixie@sha256:"
            "460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d"
        )
    )
    for directory in ("/usr/local/cargo", "/usr/local/rustup"):
        assert f"COPY --from=rust-toolchain {directory} {directory}" in toolchain
    assert "CARGO_HOME=/usr/local/cargo" in toolchain
    assert "RUSTUP_HOME=/usr/local/rustup" in toolchain
    assert "RUSTUP_TOOLCHAIN=1.96.0" in toolchain
    assert "PATH=/usr/local/cargo/bin:$PATH" in toolchain
    assert "rustc --version | grep -E '^rustc 1\\.96\\.0 '" in toolchain
    assert "cargo --version | grep -E '^cargo 1\\.96\\.0 '" in toolchain
    assert not re.search(r"\b(?:cargo|rustc)\s+(?:cargo|rustc)\b", dockerfile)
    assert stages["builder"][0] == stages["development"][0] == "rust-python-builder"
    builder = stages["builder"][1]
    assert "COPY packages /build/packages" in builder
    assert (
        "pip wheel --no-cache-dir --wheel-dir /build/wheels -r requirements.txt -r memory-requirements.txt"
        in builder
    )
    assert "COPY --from=builder /build/wheels /wheels" in production
    assert "COPY --from=rust-toolchain" not in production and "/usr/local/cargo" not in production
    assert "USER appuser" in production and "HEALTHCHECK" in production
    assert 'CMD ["gunicorn", "--config", "gunicorn_config.py", "run:app"]' in production


@pytest.fixture
def candidate(tmp_path):
    for path in (
        SCRIPT,
        "scripts/deploy/lib/verify_admin_console.py",
        "scripts/deploy/lib/version.sh",
        "scripts/dev/verify_version_anchors.py",
        "VERSION.md",
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, target)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "Synthetic source",
        ],
        cwd=tmp_path,
        check=True,
    )
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    index = tmp_path / "templates/vue-dist/index.html"
    index.parent.mkdir(parents=True)
    index.write_text("shared frontend")
    admin_index = tmp_path / "templates/admin-vue-dist/index.html"
    admin_index.parent.mkdir()
    from scripts.deploy.lib.verify_admin_console import stamp_root

    admin_index.write_text(
        f'<meta name="xcmax-release-git-sha" content="{sha}"><script type="module" src="/admin/main.js"></script>'
    )
    (admin_index.parent / "main.js").write_text("fixture JS")
    stamp_root(admin_index.parent, sha)
    binary = tmp_path / "docker"
    # This fixture exercises failure handling. A real production build runs in the candidate workflow.
    binary.write_text("""#!/bin/bash
set -eu
echo "$1 $2" >> "$OBSERVED"
case "$1 $2" in
  'buildx build') [[ " $* " == *" --target production --load "* ]] ;;
  'image inspect')
    case "$4" in
      *Architecture*) echo linux/amd64 ;;
      *revision*) echo "$GITHUB_SHA" ;;
      *version*) echo "$PRODUCT_VERSION" ;;
      *) echo 'sha256:fixture' ;;
    esac ;;
  'image save') echo 'synthetic archive' ;;
  'image rm') ;;
  'image load') [[ "$(gzip -dc "$4")" == 'synthetic archive' ]] ;;
  'run --rm')
    [[ " $* " == *" --network none "* ]]
    if [[ " $* " == *" --entrypoint sha256sum "* ]]; then echo "$INDEX_SHA  /app/templates/vue-dist/index.html"; fi
    if [[ " $* " == *" --verify-mounted "* && "$MODE" == "bad-admin" ]]; then exit 23; fi
    if [[ " $* " == *" --entrypoint gunicorn "* && "$MODE" == "bad-server" ]]; then exit 42; fi ;;
  *) exit 93 ;;
esac
""")
    binary.chmod(0o700)
    env = {
        **os.environ,
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "GITHUB_SHA": sha,
        "PRODUCT_VERSION": canonical_version(),
        "ADMIN_ARCHIVE_ID": "42",
        "ADMIN_ARCHIVE_SHA256": "a" * 64,
        "GITHUB_RUN_ID": "3",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_TEMP": str(tmp_path),
        "MODE": "ok",
        "OBSERVED": str(tmp_path / "docker-calls"),
        "INDEX_SHA": hashlib.sha256(index.read_bytes()).hexdigest(),
    }
    return tmp_path, env


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-source",
        "wrong-version",
        "missing-frontend",
        "wrong-frontend",
        "missing-admin",
        "bad-admin",
        "bad-server",
        "none",
    ],
)
def test_server_receipt_requires_a_reloaded_image_and_matching_source(candidate, fault):
    root, env = candidate
    if fault == "wrong-source":
        env["GITHUB_SHA"] = "0" * 40
    elif fault == "wrong-version":
        env["PRODUCT_VERSION"] += ".1"
    elif fault == "missing-frontend":
        (root / "templates/vue-dist/index.html").unlink()
    elif fault == "wrong-frontend":
        env["INDEX_SHA"] = "0" * 64
    elif fault == "missing-admin":
        (root / "templates/admin-vue-dist/index.html").unlink()
    elif fault in {"bad-server", "bad-admin"}:
        env["MODE"] = fault
    proc = subprocess.run(["bash", SCRIPT], cwd=root, env=env, capture_output=True, text=True)
    receipt = root / "xcagi-server-receipt/build-info.json"
    assert (proc.returncode == 0) == (fault == "none"), proc.stderr
    if fault != "none":
        assert not receipt.exists()
        assert not (receipt.parent / "SHA256SUMS").exists()
        if fault in {"wrong-source", "wrong-version", "missing-frontend"}:
            assert not (root / "docker-calls").exists()
        return
    data = json.loads(receipt.read_text())
    archive = root / "xcagi-server-package" / data["filename"]
    assert data["admin_console"]["artifact_id"] == "42"
    assert data["admin_console"]["archive_sha256"] == "a" * 64
    assert (
        data["admin_console"]["index_sha256"]
        == hashlib.sha256((root / "templates/admin-vue-dist/index.html").read_bytes()).hexdigest()
    )
    assert len(data["admin_console"]["tree_sha256"]) == 64
    assert data["source_sha"] == env["GITHUB_SHA"] and data["version"] == env["PRODUCT_VERSION"]
    assert (
        data["frontend_index_sha256"] == env["INDEX_SHA"] and data["size"] == archive.stat().st_size
    )
    assert sorted(path.name for path in receipt.parent.iterdir()) == [
        "SHA256SUMS",
        "build-info.json",
    ]
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert (receipt.parent / "SHA256SUMS").read_text().split() == [digest, data["filename"]]


@pytest.mark.parametrize("fault", ["none", "missing-module", "foreign-origin", "stale-file"])
def test_admin_verifier_checks_real_same_origin_assets(tmp_path, monkeypatch, fault):
    from app.fastapi_app import static_mounts
    from scripts.deploy.lib.verify_admin_console import stamp_root, verify_mounted, verify_root

    root = tmp_path / "templates/admin-vue-dist"
    assets = root / "assets"
    assets.mkdir(parents=True)
    index = (
        f'<meta name="xcmax-release-git-sha" content="{"a" * 40}">'
        '<link rel="stylesheet" href="/admin/assets/main.css">'
        '<script type="module" src="/admin/assets/main.js"></script>'
    )
    if fault == "foreign-origin":
        index += '<script type="module" src="https://outside.invalid/main.js"></script>'
    (root / "index.html").write_text(index)
    (assets / "main.css").write_bytes(b"body{color:red}")
    if fault != "missing-module":
        (assets / "main.js").write_bytes(b"console.log('fixture')")
    if fault == "missing-module":
        with pytest.raises(ValueError):
            stamp_root(root, "a" * 40)
        return
    identity = stamp_root(root, "a" * 40)
    if fault == "stale-file":
        (assets / "main.css").write_bytes(b"different content")
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))
    if fault == "foreign-origin":
        with pytest.raises(ValueError, match="same-origin"):
            verify_mounted(root)
    elif fault == "none":
        verify_root(root, "a" * 40, identity["sha256"])
        assert verify_mounted(root) == 3
    else:
        with pytest.raises((ValueError, FileNotFoundError)):
            verify_root(root, "a" * 40, identity["sha256"])


@pytest.mark.parametrize("source_form", ["exact", "missing", "short", "different"])
def test_linux_build_only_requires_exact_source(tmp_path, source_form):
    workflow = yaml.safe_load(
        (ROOT.parent / ".github/workflows/linux-amd64-build-only.yml").read_text()
    )
    step = workflow["jobs"]["candidate-version"]["steps"][-1]
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    requested = {
        "exact": sha,
        "missing": "",
        "short": sha[:7],
        "different": "0" * 40,
    }[source_form]
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "REQUESTED_VERSION": canonical_version(),
            "REQUESTED_SOURCE_SHA": requested,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_SHA": sha,
        },
    )
    if source_form == "exact":
        assert result.returncode == 0, result.stderr
        assert output.read_text() == f"version={canonical_version()}\n"
    else:
        assert result.returncode != 0 and not output.exists()


def test_linux_build_only_reuses_original_jobs_without_release_artifacts():
    workflows = ROOT.parent / ".github/workflows"
    full = yaml.safe_load((workflows / "build-all-packages.yml").read_text())
    candidate_path = workflows / "linux-amd64-build-only.yml"
    source = candidate_path.read_text()
    candidate = yaml.safe_load(source)
    assert set(candidate[True]) == {"workflow_dispatch"}
    inputs = candidate[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"source_sha", "version"}
    assert inputs["source_sha"]["required"] is True
    assert candidate["permissions"] == {"contents": "read"}
    assert "secrets." not in source
    assert candidate["defaults"] == full["defaults"]
    jobs = candidate["jobs"]
    assert set(jobs) == {"candidate-version", "frontend", "admin-console", "server"}
    guard = jobs["candidate-version"].pop("if")
    for required in (
        "github.event_name == 'workflow_dispatch'",
        "github.repository == '42433422/XCagi'",
        "github.repository_id == '1484367460'",
        "github.ref == 'refs/heads/main'",
    ):
        assert required in guard
    # Remove the explicit strict SHA guard and diagnostic artifact name prefix;
    # the legitimate build logic is otherwise precisely the original job.
    jobs["candidate-version"]["steps"][-1]["run"] = jobs["candidate-version"]["steps"][-1][
        "run"
    ].replace(
        'if ! [[ "$REQUESTED_SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]; then\n'
        '  echo "::error::A full source SHA is required for build-only validation"\n'
        "  exit 1\n"
        "fi\n",
        "",
        1,
    )
    for name, job in jobs.items():
        assert job["runs-on"] == "ubuntu-latest"
        assert "environment" not in job and "permissions" not in job
        original = full["jobs"][name]
        assert job["steps"][0]["with"]["persist-credentials"] is False
        if "with" not in original["steps"][0]:
            job["steps"][0].pop("with")
        for step in job["steps"]:
            if step.get("uses", "").startswith(
                ("actions/upload-artifact@", "actions/download-artifact@")
            ):
                artifact = step["with"]["name"]
                assert artifact.startswith("build-only-")
                step["with"]["name"] = artifact.removeprefix("build-only-")
        if name == "server":
            assert len(job["steps"]) == len(original["steps"]) - 1
            assert job["steps"][-1]["with"]["path"] == "${{ runner.temp }}/xcagi-server-receipt/"
            assert original["steps"].pop()["with"]["name"] == "xcagi-server-linux-amd64"
        assert job == original


def test_linux_build_only_is_excluded_from_original_automatic_workflow_events():
    workflows = ROOT.parent / ".github/workflows"
    candidate_name = yaml.safe_load((workflows / "linux-amd64-build-only.yml").read_text())["name"]
    for path in workflows.glob("*.yml"):
        workflow = yaml.safe_load(path.read_text())
        if not isinstance(workflow, dict):
            continue
        trigger = (workflow.get(True) or {}).get("workflow_run", {})
        assert candidate_name not in trigger.get("workflows", []), path
    # Mod publication is not a downstream workflow_run or a general dispatch.
    mod = yaml.safe_load((workflows / "fhd-mod-auto-publish.yml").read_text())
    assert set(mod[True]) == {"push", "workflow_dispatch"}
    assert mod[True]["push"]["branches"] == ["main"]


@pytest.mark.parametrize("job_name", ["publish", "server-auto-update"])
@pytest.mark.parametrize("run_path", ["build-all-packages.yml", "linux-amd64-build-only.yml"])
def test_release_run_identity_rejects_build_only_even_for_successful_main_run(job_name, run_path):
    # Execute the actual original jq identity predicate; synthetic metadata
    # does not introduce a new production release gate or perform any request.
    release = yaml.safe_load((ROOT.parent / ".github/workflows/publish-release.yml").read_text())
    steps = release["jobs"][job_name]["steps"]
    step = next(
        s
        for s in steps
        if '.path == ".github/workflows/build-all-packages.yml"' in s.get("run", "")
    )
    pattern = re.search(
        r"jq -e (?P<args>[^\n]+?) '\n(?P<filter>.*?)\n\s*' <<<",
        step["run"],
        re.DOTALL,
    )
    assert pattern
    run = {
        "id": 12,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "head_repository": {"full_name": "42433422/XCagi"},
        "head_branch": "main",
        "event": "workflow_dispatch",
        "head_sha": "a" * 40,
        "path": f".github/workflows/{run_path}",
    }
    result = subprocess.run(
        [
            "jq",
            "-e",
            "--arg",
            "repo",
            "42433422/XCagi",
            "--arg",
            "id",
            "12",
            "--arg",
            "attempt",
            "1",
            "--arg",
            "sha",
            "a" * 40,
            pattern["filter"],
        ],
        input=json.dumps(run),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if run_path == "build-all-packages.yml" else 1), result.stderr
