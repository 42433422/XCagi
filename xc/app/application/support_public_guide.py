"""Public-only support capability. No delivery, identity or private source arguments."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.application.support_public_release import read_public_release, valid_release_projection
from app.domain.shared_services import service_failure, service_success
from app.infrastructure.rag.enterprise_cs_knowledge import (
    _PUBLIC_PRODUCT_GUIDE,
    is_product_url,
    retrieve_public_product_guide,
)

ACTION = "support_public.guide"


def _public_rows(query: str) -> list[dict[str, str]]:
    # Host-defined nonpersonal topics map to the original public source.
    # General XiaoX queries still use the existing approved retrieval.
    from app.application.support_employee_origin import PUBLIC_SUPPORT_QUERIES

    topic = next((key for key, value in PUBLIC_SUPPORT_QUERIES.items() if value == query), None)
    path = {
        "employee_install": "/market/customer-service",
        "employee_visibility": "/market/customer-service",
        "installation_error": "/market/customer-service",
        "first_use": "/index.html#product",
        "account_login": "/download",
        "general": "/download",
    }.get(topic, "/download" if topic and topic.startswith("download") else None)
    if path:
        return [{"text": _PUBLIC_PRODUCT_GUIDE[path], "source_url": "https://xiu-ci.com" + path}]
    chunks = retrieve_public_product_guide(query)
    return [
        {"text": str(c.text), "source_url": str(c.source_url)}
        for c in chunks[:3]
        if c.text and len(str(c.text)) <= 2000 and is_product_url(str(c.source_url))
    ]


def query_public_guide(params: dict[str, Any]) -> dict[str, Any]:
    if set(params) != {"query"} or type(params.get("query")) is not str:
        return service_failure(
            error_code="invalid_public_guide_query", message="仅接受公开手册查询"
        )
    query = params["query"].strip()
    if not query or len(query) > 500:
        return service_failure(
            error_code="invalid_public_guide_query", message="请说明要查的公开产品问题"
        )
    rows = _public_rows(query)
    if not rows:
        return service_failure(error_code="public_guide_not_found", message="暂未找到相关公开资料")
    release = read_public_release()
    evidence = {"sources": rows, "public_release": release}
    digest = hashlib.sha256(
        json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    data = {
        "scope": "public_product_guide",
        **evidence,
        "evidence_sha256": digest,
        "read_only": True,
        "side_effects": [],
    }
    if release.get("status") != "verified_public_download_manifest":
        return service_failure(
            error_code="public_download_unverified",
            message="未核实当前官方下载清单，请以 https://xiu-ci.com/download 为准",
            data=data,
        )
    return service_success(data=data)


def valid_public_guide(params: dict[str, Any], data: dict[str, Any]) -> bool:
    """Independent contract check against the shipped public source, without new HTTP."""
    if (
        set(params) != {"query"}
        or not isinstance(params.get("query"), str)
        or not params["query"].strip()
        or len(params["query"]) > 500
    ):
        return False
    if (
        data.get("scope") != "public_product_guide"
        or data.get("read_only") is not True
        or data.get("side_effects") != []
    ):
        return False
    rows, release = data.get("sources"), data.get("public_release")
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= 3
        or not valid_release_projection(release)
        or release.get("status") != "verified_public_download_manifest"
    ):
        return False
    official = {"https://xiu-ci.com" + k: v for k, v in _PUBLIC_PRODUCT_GUIDE.items()}
    if any(
        not isinstance(row, dict)
        or set(row) != {"source_url", "text"}
        or official.get(row.get("source_url")) != row.get("text")
        for row in rows
    ):
        return False
    expected = _public_rows(params["query"].strip())
    if rows != expected:
        return False
    digest = hashlib.sha256(
        json.dumps(
            {"sources": rows, "public_release": release},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return data.get("evidence_sha256") == digest
