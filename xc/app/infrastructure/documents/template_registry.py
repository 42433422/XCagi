"""Builtin 文档模板注册表(销售合同 / 价目表默认模板)。

Phase 3B 从 ``legacy-layer.document_template_service`` 吸收而来。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

_DEFAULT_ROWS: list[dict[str, Any]] = [
    {
        "slug": "sales_contract_default",
        "display_name": "销售合同默认模板",
        "role": "sales_contract_docx",
        "storage_relpath": "424/document_templates/sales_cn.docx",
        "is_default": True,
        "is_active": True,
        "sort_order": 100,
    },
    {
        "slug": "price_list_default",
        "display_name": "价目表默认模板",
        "role": "price_list_docx",
        "storage_relpath": "424/document_templates/price_list_default.docx",
        "is_default": True,
        "is_active": True,
        "sort_order": 100,
    },
]


def fhd_repo_root() -> Path:
    return Path(os.environ.get("WORKSPACE_ROOT", os.getcwd())).resolve()


def list_templates(role: str | None = None) -> list[dict[str, Any]]:
    rows = [dict(x) for x in _DEFAULT_ROWS]
    if role:
        rows = [r for r in rows if r.get("role") == role]
    return rows


def resolve_template_path_with_meta(*, role: str, slug: str | None) -> tuple[Path, str]:
    rows = list_templates(role)
    hit = None
    if slug:
        hit = next((r for r in rows if r.get("slug") == slug), None)
    if hit is None:
        hit = next((r for r in rows if r.get("is_default")), rows[0] if rows else None)
    if hit is None:
        raise FileNotFoundError(f"no template for role={role}")
    rel = str(hit.get("storage_relpath") or "").strip()
    p = (fhd_repo_root() / rel).resolve()
    return p, rel


__all__ = [
    "fhd_repo_root",
    "list_templates",
    "resolve_template_path_with_meta",
]
