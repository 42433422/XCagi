from pathlib import Path
import hashlib
import importlib.util
import struct
import zipfile

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/deploy/lib/verify_fhd_native.py"
SPEC = importlib.util.spec_from_file_location("verify_fhd_native", SCRIPT)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def elf(path, machine=62, elf_type=3):
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<HH", header, 16, elf_type, machine)
    path.write_bytes(bytes(header))


@pytest.mark.parametrize(
    "version,ok",
    [
        ("GLIBC_2.28", True),
        ("GLIBC_2.2.5", True),
        ("GLIBC_2.29", False),
        ("GLIBC_2.39", False),
        ("GLIBC_PRIVATE", False),
        ("GLIBC_2.28.1", False),
        ("NONE", False),
    ],
)
def test_glibc_fails_above_cvm_baseline(tmp_path, version, ok):
    binary = tmp_path / "module.so"
    elf(binary)

    def readelf(args, **kwargs):
        assert args[:3] == ["readelf", "--version-info", "--wide"]
        return f"Version needs section: Name: {version}"

    if ok:
        assert module.verify_elf(binary, run=readelf)["machine"] == "linux/amd64"
    else:
        with pytest.raises(ValueError):
            module.verify_elf(binary, run=readelf)


@pytest.mark.parametrize("machine,elf_type", [(183, 3), (62, 2)])
def test_non_amd64_or_non_shared_fails_before_readelf(tmp_path, machine, elf_type):
    binary = tmp_path / "module.so"
    elf(binary, machine=machine, elf_type=elf_type)
    with pytest.raises(ValueError):
        module.verify_elf(
            binary, run=lambda *_a, **_k: pytest.fail("wrong ELF architecture")
        )


@pytest.mark.parametrize(
    "defect", [None, "wrong-tag", "extra-elf", "duplicate", "missing"]
)
def test_wheel_only_expected_cp311_abi3_native(tmp_path, defect):
    tag = "cp311-abi3-linux_x86_64" if defect == "wrong-tag" else module.TAG
    wheel = tmp_path / f"xcagi_core-0.1.0-{tag}.whl"
    native = b"\x7fELFfixture"
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr("xcagi_core-0.1.0.dist-info/WHEEL", f"Tag: {tag}\n")
        if defect != "missing":
            z.writestr(module.NATIVE, native)
        if defect == "extra-elf":
            z.writestr("xcagi_core.libs/bad.so", b"\x7fELFextra")
        if defect == "duplicate":
            z.writestr(module.NATIVE, native)
    if defect:
        with pytest.raises(ValueError):
            module.verify_wheel(wheel)
    else:
        assert module.verify_wheel(wheel) == hashlib.sha256(native).hexdigest()


def test_stable_handoff_keeps_frozen_source_and_protected_environment():
    import yaml

    repo = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load(
        (repo / ".github/workflows/publish-release.yml").read_text()
    )
    job = workflow["jobs"]["server-auto-update"]
    resolve = workflow["jobs"]["resolve-website"]
    assert "!inputs.recover_failed_pending" in resolve["if"]
    assert "github.event.workflow_run.conclusion == 'success'" in job["if"]
    assert "inputs.recover_failed_pending" in job["if"]
    assert job["environment"] == "production"
    source = next(step for step in job["steps"] if step.get("id") == "source")["run"]
    assert 'test "$RELEASE_SHA" = "$EVENT_RELEASE_SHA"' in source
    assert ".head_sha == $sha" in source and '.conclusion == "success"' in source
    assert 'git merge-base --is-ancestor "$RELEASE_SHA" origin/main' in source
    assert 'test "$RELEASE_SHA" = "$GITHUB_SHA"' in source
    assert 'test "$RELEASE_SHA" = "$EXPECTED_NEW_SHA"' in source
    assert '.path == ".github/workflows/publish-release.yml"' in source
    assert 'build_path=".github/workflows/linux-amd64-build-only.yml"' in source
    assert 'build_path=".github/workflows/build-all-packages.yml"' in source
    assert (
        "length == 4" in source
        and "build-only-xcagi-server-linux-amd64-receipt" in source
    )
    assert "fhd-pack-tooling" not in source
    preflight = next(
        step
        for step in job["steps"]
        if step.get("name", "").startswith("Verify explicit administrator")
    )
    assert "inputs.recover_failed_pending" in preflight["if"]
    assert (
        'approval=$(python3 scripts/deploy/lib/failed_release_recovery.py "$RELEASE_SHA")'
        in preflight["run"]
    )
    assert 'test -n "$approval"' in preflight["run"]
    pack = (repo / "xc/scripts/deploy/fhd-pack-release.sh").read_text()
    assert 'if [[ "$CHANNEL" == stable ]]' in pack
    assert 'cmp -s "$SCRIPT_DIR/$tool"' in pack
    assert 'TOOL_SHA="$GIT_SHA"' in pack
    assert "failed_release_recovery.py" in pack
    assert "--verify-existing" in pack and "native-build-receipt.json" in pack
    assert 'python3 "$ARCHIVE_VERIFY" --archive "$TARBALL"' in pack
    build = next(
        step
        for step in job["steps"]
        if step.get("name", "").startswith("Reuse exact management")
    )["run"]
    assert 'if [[ "$GITHUB_EVENT_NAME" == workflow_dispatch ]]' in build
    assert "RECEIPT_DIGEST#sha256:" in build
    assert ".admin_console.tree_sha256 == $admin_tree" in build
    assert "modstore_contract.py --verify-repo" in build
    assert "npm run build --prefix admin-console" not in build
    assert "bash scripts/deploy/fhd-pack-release.sh" in build
    assert "fhd-pack-tooling" not in build
    deploy = next(
        step
        for step in job["steps"]
        if step.get("name") == "Hand off to existing stable updater"
    )
    assert deploy["env"]["FHD_PUSH_REQUIRE_FORWARD"] == "1"
    assert deploy["env"]["FHD_PUSH_OFFICIAL_MAIN_RELEASE"] == "1"


def test_container_invokes_pinned_maturin_binary_not_python_module():
    builder = (
        Path(__file__).resolve().parents[2]
        / "scripts/deploy/lib/build_fhd_native_wheel.sh"
    ).read_text()
    assert "maturin=/tmp/xcagi-build-tools/bin/maturin" in builder
    assert '--version | grep -Fx "maturin 1.12.6"' in builder
    assert '"$maturin" build --release --locked' in builder
    assert "-m maturin build" not in builder


def test_exact_four_job_candidate_jq_accepts_only_successful_same_attempt():
    import json
    import re
    import shutil
    import subprocess
    import yaml

    if not shutil.which("jq"):
        pytest.skip("jq unavailable")
    repo = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load(
        (repo / ".github/workflows/publish-release.yml").read_text()
    )
    source = next(
        step
        for step in workflow["jobs"]["server-auto-update"]["steps"]
        if step.get("id") == "source"
    )["run"]
    expression = re.search(
        r"jq -e --arg sha .*?--arg attempt .*? '(.*?)' <<< \"\$jobs\"", source, re.S
    ).group(1)
    sha = "a" * 40
    jobs = [
        dict(
            name=name,
            head_sha=sha,
            run_attempt=2,
            status="completed",
            conclusion="success",
        )
        for name in (
            "Verify source candidate version",
            "共享前端",
            "管理端",
            "Linux amd64 production server",
        )
    ]

    def passes(rows):
        return (
            subprocess.run(
                ["jq", "-e", "--arg", "sha", sha, "--arg", "attempt", "2", expression],
                input=json.dumps(rows),
                text=True,
                capture_output=True,
            ).returncode
            == 0
        )

    assert passes(jobs)
    assert not passes(jobs[:-1])
    for key, value in (
        ("head_sha", "b" * 40),
        ("run_attempt", 1),
        ("status", "in_progress"),
        ("conclusion", "skipped"),
        ("name", "unrelated"),
    ):
        assert not passes([{**jobs[0], key: value}, *jobs[1:]])


def test_exact_server_run_and_receipt_jq_do_not_accept_old_source_or_artifact():
    import json
    import re
    import shutil
    import subprocess
    import yaml

    if not shutil.which("jq"):
        pytest.skip("jq unavailable")
    repo = Path(__file__).resolve().parents[3]
    job = yaml.safe_load((repo / ".github/workflows/publish-release.yml").read_text())[
        "jobs"
    ]["server-auto-update"]
    source = next(step for step in job["steps"] if step.get("id") == "source")["run"]
    build = next(
        step
        for step in job["steps"]
        if step.get("name", "").startswith("Reuse exact management")
    )["run"]
    run_filter = re.search(
        r"jq -e --arg path .*? '(.*?)' <<< \"\$run\"", source, re.S
    ).group(1)
    receipt_filter = re.search(
        r"jq -e --arg sha .*?--arg admin_index .*? '(.*?)' \"\$RUNNER_TEMP/fhd-server-build-info.json\"",
        build,
        re.S,
    ).group(1)
    sha, old, digest, tree, index = "a" * 40, "b" * 40, "c" * 64, "d" * 64, "e" * 64
    path, repo_name = ".github/workflows/linux-amd64-build-only.yml", "42433422/XCagi"

    def accepted(expr, args, payload):
        flags = [part for key, value in args.items() for part in ("--arg", key, value)]
        return (
            subprocess.run(
                ["jq", "-e", *flags, expr],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
            ).returncode
            == 0
        )

    args = dict(path=path, sha=sha, repo=repo_name, id="100", attempt="2")
    run = dict(
        path=path,
        head_sha=sha,
        head_repository=dict(full_name=repo_name, id=1484367460),
        repository=dict(id=1484367460),
        head_branch="main",
        event="workflow_dispatch",
        status="completed",
        conclusion="success",
        id=100,
        run_attempt=2,
    )
    assert accepted(run_filter, args, run)
    for key, value in (
        ("head_sha", old),
        ("path", ".github/workflows/build-all-packages.yml"),
        ("head_repository", dict(full_name="fork/other", id=1)),
        ("run_attempt", 1),
        ("conclusion", "failure"),
    ):
        assert not accepted(run_filter, args, {**run, key: value})
    args = dict(
        sha=sha,
        version="1.0.2.7",
        id="100",
        attempt="2",
        admin_id="33",
        admin_digest=digest,
        admin_tree=tree,
        admin_index=index,
    )
    receipt = dict(
        source_sha=sha,
        version="1.0.2.7",
        platform="linux/amd64",
        run_id="100",
        run_attempt="2",
        size=1,
        image_id="sha256:" + digest,
        frontend_index_sha256=index,
        admin_console=dict(
            artifact_id="33",
            archive_sha256=digest,
            tree_sha256=tree,
            index_sha256=index,
        ),
    )
    assert accepted(receipt_filter, args, receipt)
    for key, value in (
        ("source_sha", old),
        ("version", "1.0.2.4"),
        ("run_attempt", "1"),
        ("platform", "linux/arm64"),
        ("admin_console", {**receipt["admin_console"], "archive_sha256": "0" * 64}),
    ):
        assert not accepted(receipt_filter, args, {**receipt, key: value})


def test_normal_server_only_reuses_exact_gate_without_failed_pending_or_website():
    import yaml

    repo = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load(
        (repo / ".github/workflows/publish-release.yml").read_text()
    )
    resolve = workflow["jobs"]["resolve-website"]
    server = workflow["jobs"]["server-auto-update"]
    assert "!startsWith(inputs.run_id, 'server:')" in resolve["if"]
    assert "startsWith(inputs.run_id, 'server:')" in server["if"]
    assert server["environment"] == "production"
    assert server["concurrency"]["group"] == "publish-release-server"
    src = next(step["run"] for step in server["steps"] if step.get("id") == "source")
    assert 'BUILD_RUN_ID="${BUILD_RUN_ID#server:}"' in src
    assert 'test "$RECOVER_FAILED_PENDING" != true' in src
    assert 'test "$RELEASE_SHA" = "$EXPECTED_NEW_SHA"' in src
    assert 'test "$RELEASE_SHA" = "$GITHUB_SHA"' in src
    assert "length == 4" in src
    normal = next(
        step
        for step in server["steps"]
        if step.get("name", "").startswith("Verify explicit normal")
    )
    assert "!inputs.recover_failed_pending" in normal["if"]
    assert "--server-only" in normal["run"]
    push = (repo / "xc/scripts/deploy/fhd-push-release.sh").read_text()
    normal_block = push.split('if [[ "$SERVER_ONLY_REQUESTED" == yes ]]; then', 1)[
        1
    ].split('if [[ "$RECOVERY_REQUESTED" == yes ]]; then', 1)[0]
    assert "--server-only" in normal_block
    assert "verify_normal_server_forward" in normal_block
    assert "RECOVERY_APPROVAL_B64=" not in normal_block
    assert "another release is pending; manifest stays unchanged" in push
