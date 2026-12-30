#!/usr/bin/env python3
"""Verify XCAGI SQLite against its exact LangGraph commit and replayable local patch.

Like checkpoint-postgres, --offline checks both installed and reconstructed bytes.
The default additionally verifies the full upstream tree. --gen can restore the
installed manifest only from source matching the reviewed provenance.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "MANIFEST.sha256"
PROVENANCE = HERE / "PROVENANCE.json"
UPSTREAM_MANIFEST = HERE / "UPSTREAM_MANIFEST.sha256"
UPSTREAM_REPO = "https://github.com/langchain-ai/langgraph.git"
UPSTREAM_SHA = "b2926a0ff9589c28c7e01fe7cdbb337b86d5a4b4"
PROVENANCE_SHA = "378b8f597ead9c3452f33aeb95673e74da307dc5dcf3d7be5c9a59156d745bd1"
EXCLUDE_DIRS = {"__pycache__", ".venv", "build", "dist", "caches", ".egg-info"}


def sha256_of(path: Path) -> str:
    if path.is_symlink():
        raise ValueError(f"Unexpected symlink: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect_files(root: Path = HERE) -> dict[str, str]:
    package = root / "langgraph"
    if package.is_symlink() or not package.is_dir():
        raise ValueError("Expected a local langgraph package")
    files = {"LICENSE": sha256_of(root / "LICENSE")}
    for path in package.rglob("*"):
        rel = path.relative_to(root)
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink: {rel}")
        if path.is_file() and path.suffix != ".pyc" and not EXCLUDE_DIRS.intersection(rel.parts):
            files[rel.as_posix()] = sha256_of(path)
    return files


def manifest(root: Path) -> bytes:
    lines = (f"{digest}  {rel}\n" for rel, digest in collect_files(root).items())
    return "".join(sorted(lines)).encode()


def load_provenance() -> dict:
    if sha256_of(PROVENANCE) != PROVENANCE_SHA:
        raise ValueError("Reviewed SQLite provenance changed")
    prov = json.loads(PROVENANCE.read_bytes())
    if (
        prov["upstream_commit_sha"] != UPSTREAM_SHA
        or prov["upstream_sha256_manifest"] != UPSTREAM_MANIFEST.name
        or sha256_of(UPSTREAM_MANIFEST) != prov["upstream_manifest_sha256"]
    ):
        raise ValueError("Invalid upstream manifest or commit")
    return prov


def verify_manifest() -> bool:
    return (
        sha256_of(MANIFEST) == load_provenance()["manifest_sha256"]
        and manifest(HERE) == MANIFEST.read_bytes()
    )


def verify_license() -> bool:
    text = (HERE / "LICENSE").read_text(encoding="utf-8")
    return "MIT License" in text and "LangChain, Inc." in text


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    cmd = ["git", "-c", "core.autocrlf=false", *args]
    return subprocess.check_output(cmd, cwd=root, input=data)


def verify_local_patches(prov: dict) -> bool:
    """Reverse the installed tree, then rebuild it from the exact upstream bytes."""
    if prov != load_provenance():
        return False
    (record,) = prov["local_patches"]
    patch = HERE / record["path"]
    if patch.parent != HERE / "patches" or patch.parent.is_symlink():
        return False
    if sha256_of(patch) != record["sha256"]:
        return False
    raw = base64.b64decode(b"".join(patch.read_bytes().splitlines()), validate=True)
    if hashlib.sha256(raw).hexdigest() != record["decoded_sha256"]:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        for rel in collect_files():
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(HERE / rel, tree / rel)
        git(tree, "init", "--quiet")
        git(tree, "apply", "--whitespace=warn", "--reverse", "-", data=raw)
        if manifest(tree) != UPSTREAM_MANIFEST.read_bytes():
            return False
        git(tree, "apply", "--whitespace=warn", "-", data=raw)
        return manifest(tree) == MANIFEST.read_bytes() and verify_manifest()


def verify_upstream(prov: dict) -> bool:
    if prov != load_provenance():
        return False
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        git(tree, "init", "--quiet")
        git(tree, "fetch", "--quiet", "--depth=1", UPSTREAM_REPO, UPSTREAM_SHA)
        if git(tree, "rev-parse", "FETCH_HEAD").decode().strip() != UPSTREAM_SHA:
            return False
        source = prov["source_path"]
        paths = (f"{source}/langgraph", f"{source}/LICENSE")
        git(tree, "checkout", "--quiet", "FETCH_HEAD", "--", *paths)
        return manifest(tree / source) == UPSTREAM_MANIFEST.read_bytes()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--gen", action="store_true", help="Restore the reviewed installed manifest"
    )
    parser.add_argument("--offline", action="store_true", help="Skip only the remote fetch")
    args = parser.parse_args()
    prov = load_provenance()
    if args.gen:
        data = manifest(HERE)
        if hashlib.sha256(data).hexdigest() != prov["manifest_sha256"] or MANIFEST.is_symlink():
            raise ValueError("Refusing to bless unreviewed SQLite source")
        MANIFEST.write_bytes(data)
    for label, check in (
        ("MIT license", verify_license),
        ("installed manifest", verify_manifest),
        ("bidirectional patch replay", lambda: verify_local_patches(prov)),
    ):
        if not check():
            raise ValueError(f"Invalid {label}")
        print(f"[OK] {label}")
    if not args.offline and not args.gen:
        if not verify_upstream(prov):
            raise ValueError("Upstream manifest mismatch")
        print(f"[OK] upstream {UPSTREAM_SHA}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"[FAIL] {error}") from None
