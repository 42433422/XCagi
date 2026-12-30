# Modified by XCagi after the Retort 0.4.0 import.
"""Read-only evidence helpers shared by standalone Retort analyzers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def project_files(root: Path, skip_parts: set[str]) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in skip_parts for part in rel_parts):
            continue
        files.append(path)
    return files


def _contains_score_key(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            "score" in str(key).lower() or _contains_score_key(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_score_key(item) for item in value)
    return False


def _project_relative(root: Path, item: str) -> str:
    path = Path(item)
    try:
        return str(path.expanduser().resolve().relative_to(root))
    except (OSError, ValueError):
        return str(path)


def _is_behavior_source(root: Path, item: str) -> bool:
    rel = _project_relative(root, item)
    path = Path(rel)
    return (
        path.suffix == ".py"
        and "tests" not in path.parts
        and path.name
        not in {"absorbed_external_patterns.py", "absorbed_capabilities.py"}
    )


def _is_behavior_test(root: Path, item: str) -> bool:
    rel = _project_relative(root, item)
    path = Path(rel)
    return path.suffix == ".py" and (
        "tests" in path.parts or path.name.startswith("test_")
    )


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def line_count(path: Path) -> int:
    return len(read_text(path).splitlines())
