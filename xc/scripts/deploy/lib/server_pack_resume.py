#!/usr/bin/env python3
"""Only reuse complete prior same-run server packs with official Actions receipts."""

from __future__ import annotations
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import zipfile

REPO = "42433422/XCagi"
REPO_ID = 1484367460
WORKFLOW = ".github/workflows/publish-release.yml"
JOB = "Hand off management console to existing server updater"
PACK = "Reuse exact management build in the established FHD release package"
RECEIPT = "Preserve verified server pack receipt for same-run resume"
HANDOFF = "Hand off to existing stable updater"
HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
NUM = re.compile(r"[1-9][0-9]*")
MANIFEST_KEYS = {
    "admin_console_sha256",
    "archive_verifier_sha256",
    "product",
    "channel",
    "version",
    "git_sha",
    "release_id",
    "deploy_mode",
    "artifact",
    "sha256",
    "built_at",
    "commit_at",
}


def require(ok, why):
    if not ok:
        raise ValueError(why)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def sha_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def api(path):
    return subprocess.check_output(["gh", "api", path], timeout=40)


def json_api(path):
    return json.loads(api(path))


def current_context(env=os.environ):
    values = dict(
        run=env.get("GITHUB_RUN_ID", ""),
        attempt=env.get("GITHUB_RUN_ATTEMPT", ""),
        workflow_sha=env.get("GITHUB_SHA", ""),
        source=env.get("RELEASE_SHA", ""),
        build_run=env.get("BUILD_RUN_ID", ""),
        build_attempt=env.get("BUILD_ATTEMPT", ""),
    )
    require(
        env.get("GITHUB_ACTIONS") == "true"
        and env.get("GITHUB_REPOSITORY") == REPO
        and env.get("GITHUB_REF") == "refs/heads/main"
        and env.get("GITHUB_EVENT_NAME") in ("workflow_dispatch", "workflow_run"),
        "not official main release context",
    )
    require(
        all(
            NUM.fullmatch(values[k])
            for k in ("run", "attempt", "build_run", "build_attempt")
        )
        and HEX40.fullmatch(values["source"])
        and HEX40.fullmatch(values["workflow_sha"]),
        "invalid exact workflow source identity",
    )
    return values


def manifest(raw, source):
    require(0 < len(raw) <= 65536, "manifest size unsupported")
    doc = json.loads(raw)
    require(
        isinstance(doc, dict) and set(doc) == MANIFEST_KEYS,
        "unexpected receipt manifest fields",
    )
    require(
        doc["product"] == "fhd-full"
        and doc["channel"] == "stable"
        and doc["deploy_mode"] == "tarball"
        and doc["git_sha"] == source,
        "receipt source/channel differs",
    )
    require(
        re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", doc["version"])
        and all(
            HEX64.fullmatch(doc[k])
            for k in ("sha256", "admin_console_sha256", "archive_verifier_sha256")
        ),
        "invalid receipt artifact hashes",
    )
    require(
        doc["artifact"]
        == f"fhd-full-{doc['version']}-{source[:12]}-{doc['sha256'][:12]}.tar.gz"
        and doc["release_id"] == f"xcagi-{doc['version']}-{source}",
        "receipt archive identity differs",
    )
    return doc


def write_receipt(out, ctx):
    out = Path(out)
    raw = (out / "fhd-manifest.json").read_bytes()
    doc = manifest(raw, ctx["source"])
    artifact = out / doc["artifact"]
    require(
        artifact.is_file()
        and not artifact.is_symlink()
        and sha_file(artifact) == doc["sha256"],
        "local packed artifact differs",
    )
    receipt = {
        "schema": 1,
        **ctx,
        "archive_size": artifact.stat().st_size,
        "manifest_b64": base64.b64encode(raw).decode(),
        "manifest_sha256": sha(raw),
    }
    require(receipt["archive_size"] > 0, "empty packed artifact")
    path = out / "server-pack-receipt.json"
    with path.open("x") as f:
        json.dump(receipt, f, sort_keys=True)
    return receipt


def verify_run(run, ctx, attempt, finished):
    require(
        run.get("id") == int(ctx["run"])
        and run.get("run_attempt") == attempt
        and run.get("path") == WORKFLOW
        and run.get("head_sha") == ctx["workflow_sha"]
        and run.get("head_branch") == "main"
        and run.get("event") in ("workflow_dispatch", "workflow_run"),
        "prior/current release workflow identity differs",
    )
    for key in ("repository", "head_repository"):
        require(
            run.get(key, {}).get("id") == REPO_ID
            and run.get(key, {}).get("full_name") == REPO,
            "release repository differs",
        )
    require(
        run.get("status") == ("completed" if finished else "in_progress"),
        "release attempt status differs",
    )
    if finished:
        require(
            run.get("conclusion") in ("failure", "cancelled", "timed_out"),
            "previous attempt did not fail",
        )


def previous_receipt(ctx):
    attempt = int(ctx["attempt"])
    if attempt == 1:
        return None
    current = json_api(f"repos/{REPO}/actions/runs/{ctx['run']}")
    verify_run(current, ctx, attempt, False)
    for n in range(attempt - 1, 0, -1):
        prior = json_api(f"repos/{REPO}/actions/runs/{ctx['run']}/attempts/{n}")
        verify_run(prior, ctx, n, True)
        jobs = json_api(
            f"repos/{REPO}/actions/runs/{ctx['run']}/attempts/{n}/jobs?per_page=100"
        )["jobs"]
        matches = [job for job in jobs if job.get("name") == JOB]
        require(len(matches) == 1, "previous server job missing or ambiguous")
        job = matches[0]
        require(
            job.get("head_sha") == ctx["workflow_sha"]
            and job.get("run_attempt") == n
            and job.get("status") == "completed"
            and job.get("conclusion") in ("failure", "cancelled", "timed_out"),
            "previous server job identity differs",
        )
        steps = {step["name"]: step.get("conclusion") for step in job.get("steps", [])}
        if steps.get(PACK) != "success" or steps.get(RECEIPT) != "success":
            continue
        if steps.get(HANDOFF) in (None, "skipped"):
            # No handoff started in that attempt; there is nothing to resume from it.
            continue
        require(
            steps.get(HANDOFF) in ("failure", "cancelled", "timed_out"),
            "prior pack not followed by failed handoff",
        )
        artifacts = json_api(
            f"repos/{REPO}/actions/runs/{ctx['run']}/artifacts?per_page=100"
        )["artifacts"]
        name = f"fhd-server-pack-receipt-{ctx['run']}-{n}"
        found = [
            a
            for a in artifacts
            if a.get("name") == name
            and not a.get("expired")
            and a.get("workflow_run", {}).get("head_sha") == ctx["workflow_sha"]
            and a.get("workflow_run", {}).get("id") == int(ctx["run"])
            and a.get("workflow_run", {}).get("repository_id") == REPO_ID
            and a.get("workflow_run", {}).get("head_repository_id") == REPO_ID
            and isinstance(a.get("created_at"), str)
            and isinstance(prior.get("run_started_at"), str)
            and isinstance(prior.get("updated_at"), str)
            and prior["run_started_at"] <= a["created_at"] <= prior["updated_at"]
        ]
        require(len(found) == 1, "verified prior pack receipt missing or ambiguous")
        artifact = found[0]
        digest = artifact.get("digest", "")
        require(
            isinstance(artifact.get("id"), int)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", digest),
            "prior receipt artifact identity invalid",
        )
        data = api(f"repos/{REPO}/actions/artifacts/{artifact['id']}/zip")
        require(
            len(data) <= 256 * 1024 and "sha256:" + sha(data) == digest,
            "prior receipt immutable digest differs",
        )
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries = z.infolist()
            require(
                len(entries) == 1
                and entries[0].filename == "server-pack-receipt.json"
                and not entries[0].is_dir()
                and entries[0].file_size <= 128 * 1024,
                "prior receipt archive unsafe",
            )
            raw = z.read(entries[0])
            receipt = json.loads(raw)
        expected = {**ctx, "attempt": str(n)}
        require(
            set(receipt)
            == {"schema", *expected, "archive_size", "manifest_b64", "manifest_sha256"}
            and receipt["schema"] == 1
            and all(receipt[k] == v for k, v in expected.items())
            and type(receipt["archive_size"]) is int
            and receipt["archive_size"] > 0,
            "prior pack receipt source identity differs",
        )
        manifest_raw = base64.b64decode(receipt["manifest_b64"], validate=True)
        require(
            sha(manifest_raw) == receipt["manifest_sha256"],
            "prior receipt manifest bytes differ",
        )
        manifest(manifest_raw, ctx["source"])
        return receipt, raw, manifest_raw
    return None


def restore(out, ctx):
    existing = previous_receipt(ctx)
    if existing is None:
        return False
    _, receipt, raw = existing
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for name, content in (
        ("fhd-manifest.json", raw),
        ("resume-pack-receipt.json", receipt),
    ):
        with (out / name).open("xb") as f:
            f.write(content)
    return True


def verify_local_resume(out, ctx):
    existing = previous_receipt(ctx)
    require(existing is not None, "no officially verified same-run pack receipt")
    receipt, raw, manifest_raw = existing
    out = Path(out)
    require(
        (out / "resume-pack-receipt.json").read_bytes() == raw
        and (out / "fhd-manifest.json").read_bytes() == manifest_raw,
        "local resume evidence differs",
    )
    return receipt


# Same exact checker is used in preflight and again by the uploader. It only
# reads content-addressed release files, never writes a pointer or remote file.
REMOTE_PROBE = r"""
import hashlib, os, pathlib, re, stat, sys

def require(ok):
    if not ok: raise RuntimeError("existing resume artifact is missing, incomplete or untrusted")

def inspect(root,artifact,expected,size,manifest_sha,manifest_size,uid=0,boundary=None):
    root=pathlib.Path(root)
    require(root.is_absolute() and re.fullmatch(r"[A-Za-z0-9._-]+",artifact) and artifact not in (".",".."))
    require(all(re.fullmatch(r"[0-9a-f]{64}",x) for x in (expected,manifest_sha)))
    parents=(root,*root.parents)
    if boundary is not None:
        boundary=pathlib.Path(boundary);require(boundary in parents);parents=parents[:parents.index(boundary)+1]
    for parent in reversed(parents):
        try: st=parent.lstat()
        except FileNotFoundError: return "missing"
        require(stat.S_ISDIR(st.st_mode) and st.st_uid==uid and not st.st_mode&0o022 and not parent.is_symlink())
    missing=False
    for name,digest,length in ((artifact,expected,int(size)),("fhd-manifest."+manifest_sha[:12]+".json",manifest_sha,int(manifest_size))):
        path=root/name
        try: before=path.lstat()
        except FileNotFoundError: missing=True;continue
        require(stat.S_ISREG(before.st_mode) and before.st_uid==uid and not before.st_mode&0o022 and before.st_size==length)
        h=hashlib.sha256()
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),"rb") as stream:
            opened=os.fstat(stream.fileno());require((opened.st_dev,opened.st_ino)==(before.st_dev,before.st_ino) and opened.st_uid==uid and not opened.st_mode&0o022)
            for block in iter(lambda:stream.read(1024*1024),b""):h.update(block)
            after=os.fstat(stream.fileno())
        key=lambda s:(s.st_dev,s.st_ino,s.st_uid,s.st_mode,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        require(h.hexdigest()==digest and key(before)==key(after)==key(path.lstat()))
    return "missing" if missing else "complete"

if __name__=="__main__":
    _, separator, root, artifact, expected, size, manifest_sha, manifest_size = sys.argv
    require(separator == "--" and os.geteuid()==0)
    print(inspect(root,artifact,expected,size,manifest_sha,manifest_size))
"""


def probe_remote(out, ctx, env=os.environ):
    receipt = verify_local_resume(out, ctx)
    raw = (Path(out) / "fhd-manifest.json").read_bytes()
    doc = manifest(raw, ctx["source"])
    root = f"/var/www/update/releases/builds/{doc['version']}/{ctx['source']}/server"
    host, user, key = (
        env.get("FHD_PUSH_HOST", ""),
        env.get("FHD_PUSH_USER", ""),
        env.get("FHD_PUSH_SSH_KEY", ""),
    )
    require(
        re.fullmatch(r"[A-Za-z0-9_.:-]+", host)
        and not host.startswith("-")
        and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user)
        and key
        and Path(key).is_file(),
        "existing protected deployment connection unavailable",
    )
    remote = shlex.join(
        [
            "python3",
            "-",
            "--",
            root,
            doc["artifact"],
            doc["sha256"],
            str(receipt["archive_size"]),
            receipt["manifest_sha256"],
            str(len(raw)),
        ]
    )
    result = subprocess.check_output(
        [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=120",
            "-i",
            key,
            f"{user}@{host}",
            remote,
        ],
        input=REMOTE_PROBE,
        text=True,
        timeout=300,
    ).strip()
    require(result in ("complete", "missing"), "unrecognized remote immutable status")
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["write", "restore", "verify", "probe"])
    p.add_argument("out", type=Path)
    a = p.parse_args()
    ctx = current_context()
    if a.action == "write":
        verify_run(
            json_api(f"repos/{REPO}/actions/runs/{ctx['run']}"),
            ctx,
            int(ctx["attempt"]),
            False,
        )
        write_receipt(a.out, ctx)
    elif a.action == "restore":
        print("true" if restore(a.out, ctx) else "false")
    elif a.action == "probe":
        print(probe_remote(a.out, ctx))
    else:
        r = verify_local_resume(a.out, ctx)
        print(f"{r['archive_size']}|{r['manifest_sha256']}")


if __name__ == "__main__":
    main()
