"""Read bounded development-workspace files and the Git worktree identity used in verification."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

from xcagi_core import workspace_name_valid

_MAX_BYTES = 2 * 1024 * 1024


def _root() -> Path:
    from app.infrastructure.workspace import workspace_root

    root = workspace_root()
    if not root.is_dir():
        raise ValueError("development workspace is unavailable")
    return root


def _path(root: Path, value: Any) -> Path:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("development path must be a nonempty relative path")
    if not workspace_name_valid(str.encode(value, errors="surrogatepass"), True):
        raise ValueError("development path escapes the approved workspace")
    cursor = root
    for part in str.split(value, "/"):
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("development paths cannot traverse symbolic links")
    return cursor


def _read(root: Path, path: Path) -> bytes:
    from app.application.shipment_excel_elt_security import open_elt_input_file

    with open_elt_input_file(path, workspace_root=root) as stream:
        content = stream.read(_MAX_BYTES + 1)
    if len(content) > _MAX_BYTES:
        raise ValueError("development file exceeds the evidence budget")
    return content


def development_file(root: Path, value: str, *, missing: bool = False) -> dict:
    path = _path(root, value)
    if missing and not os.path.lexists(path):
        return {"path": value, "exists": False}
    content = _read(root, path)
    return {
        "path": value,
        "exists": True,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
    }


def read_development_file(root: Path, value: str) -> bytes:
    return _read(root, _path(root, value))


def _git(root: Path, *args: str) -> str:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            env={**environment, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            check=True,
            timeout=10,
        )
    except subprocess.SubprocessError as exc:
        raise ValueError("original Git project evidence is unavailable") from exc
    if len(result.stdout) > _MAX_BYTES:
        raise ValueError("Git evidence exceeds its budget")
    return result.stdout.decode("utf-8").strip()


def _git_identity(root: Path) -> dict:
    top = Path(_git(root, "rev-parse", "--show-toplevel")).resolve()
    if top != root:
        raise ValueError("WORKSPACE_ROOT must identify the approved Git project")
    return {
        "workspace_root": str(root),
        "git_dir": _git(root, "rev-parse", "--absolute-git-dir"),
        "head": _git(root, "rev-parse", "--verify", "HEAD"),
    }
