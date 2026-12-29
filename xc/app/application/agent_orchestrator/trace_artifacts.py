"""Materialize native attachment projections using the host's trace-safe model codecs."""
from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from itertools import islice
from typing import Any

from xcagi_core import (
    trace_additions,
    trace_artifact_metadata,
    trace_artifact_sources,
    trace_document_format,
    trace_file_kind,
    trace_rows,
)

from .run_models import AgentArtifact, artifact_from_dict
from .trace_payloads import (
    _coerce_trace_float,
    _coerce_trace_int,
    _dict,
    _trace_safe_value,
)

_Row = dict[str, Any]
_refresh_artifact_metadata = partial(trace_artifact_metadata, publish=False)
_append_artifacts_to_final_output = partial(trace_artifact_metadata, publish=True)


def _artifact_signature(artifact: AgentArtifact) -> tuple[str, str, str, str, str]:
    return artifact.artifact_type, artifact.name, artifact.uri, artifact.source, artifact.summary[:240]


def _text(row: _Row, *keys: str, default: Any = "") -> str:
    for key in keys:
        if value := row.get(key):
            return str(value).strip()
    return str(default).strip()


def _artifact_from_ocr_payload(item: _Row) -> AgentArtifact | None:
    text = _text(item, "text", "ocr_text")
    file_path = _text(item, "file_path", "image_path", "uri")
    data = _dict(item.get("data"))
    markers = {"confidence", "ocr_confidence", "analysis", "structured_data"}
    if not text or not (file_path or "raw_text" in data or item.keys() & markers):
        return None
    structured = item.get("structured_data")
    if not isinstance(structured, dict):
        structured = data
    fields = ({"name": key, "value": _trace_safe_value(value)}
              for key, value in structured.items() if value not in (None, "", [], {}))
    return AgentArtifact(
        artifact_type="ocr_text", name=str(item.get("name") or item.get("filename") or "ocr_result"),
        source=str(item.get("source") or "ocr"), uri=file_path, mime_type=str(item.get("mime_type") or "image/*"),
        summary=_text(item, "message", "summary", default="OCR 解析结果"), fields=list(islice(fields, 20)),
        preview={"text": text[:1000], "structured_data": _trace_safe_value(structured),
                 "confidence": _coerce_trace_float(item.get("confidence", item.get("ocr_confidence", 0))),
                 "analysis": _trace_safe_value(_dict(item.get("analysis")))},
        metadata={"parser_used": "ocr", "success": item.get("success")},
    )


def _artifact_from_file_analysis_payload(item: _Row) -> AgentArtifact | None:
    if not item.keys() & {"parser_used", "suggested_use", "db_meta", "extension"}:
        return None
    parser = _text(item, "parser_used")
    extension = _text(item, "extension").lower()
    usage = _text(item, "suggested_use")
    name = _text(item, "saved_name", "name", "filename")
    if not (parser or extension or usage or name):
        return None
    db = _dict(item.get("db_meta"))
    tables = _dict(db.get("table_columns"))
    details = {"parser_used": parser, "extension": extension, "suggested_use": usage}
    return AgentArtifact(
        artifact_type=trace_file_kind(parser, extension, usage),
        name=name or str(item.get("raw_filename") or item.get("filename") or "file_analysis"),
        source=str(item.get("source") or "file_analysis"),
        uri=str(item.get("file_path") or item.get("uri") or name), mime_type=str(item.get("mime_type") or ""),
        summary=str(item.get("ai_summary") or item.get("message") or usage or parser),
        fields=[{"name": str(t), "columns": list(islice(cols or [], 40))} for t, cols in islice(tables.items(), 20)],
        preview={**details, "text_preview": str(item.get("text_preview") or "")[:1000],
                 "db_meta": _trace_safe_value(db), "unit_candidates": _trace_safe_value(item.get("unit_candidates") or [])},
        metadata={**details, "success": item.get("success")},
    )


def _mime_from_document_name(name: str, default: str = "") -> str:
    return trace_document_format(name, "")[1] or default


def _artifact_type_from_document(name: str, mime_type: str) -> str:
    return trace_document_format(name, mime_type)[0]


def _artifact_from_generated_document_payload(item: _Row) -> AgentArtifact | None:
    doc = item.get("document")
    if not isinstance(doc, dict):
        if not item.keys() & {"download_url", "pickup_token", "document_url", "doc_url"}:
            return None
        doc = item
    name = _text(doc, "file_name", "doc_name", "filename", "name")
    uri = _text(doc, "download_url", "document_url", "doc_url", "file_path", "uri")
    token = _text(doc, "pickup_token", "token")
    if not (name or uri or token):
        return None
    mime = _text(doc, "mime_type", "mime")
    kind, inferred = trace_document_format(name, mime)
    source = str(doc.get("source") or item.get("source") or "generated_document")
    return AgentArtifact(
        artifact_type=kind, name=name or uri or "generated_document", source=source, uri=uri,
        mime_type=mime or inferred, summary=_text(doc, "summary", "message", default=item.get("message") or "生成文档"),
        preview={"file_name": name, "download_url": uri, "pickup_token": token},
        metadata={"pickup_token": token, "success": doc.get("success", item.get("success")), "generator": source},
    )


def _artifact_from_excel_analysis_payload(item: _Row) -> AgentArtifact | None:
    preview = _dict(item.get("preview_data"))
    if not preview.keys() & {"sample_rows", "grid_preview", "file_path", "sheet_name", "selected_sheet_name"}:
        return None
    count = item.get("record_count") or preview.get("record_count") or len(preview.get("sample_rows") or [])
    fields = item.get("fields")
    path = _text(item, "file_path", default=preview.get("file_path") or "")
    return AgentArtifact(
        artifact_type="excel_records", name=str(item.get("name") or preview.get("filename") or path or "excel_analysis"),
        source=str(item.get("source") or "excel_analysis"), uri=path,
        mime_type=str(item.get("mime_type") or _mime_from_document_name(".xlsx")),
        summary=str(item.get("summary") or "Excel 解析结果"),
        fields=list(islice((f for f in fields if isinstance(f, dict)), 40)) if isinstance(fields, list) else [],
        preview={"record_count": _coerce_trace_int(count), "preview_data": _trace_safe_value(preview)},
        metadata={"parser_used": "excel_analysis", "success": item.get("success")},
    )


_DECODERS = {"ocr": _artifact_from_ocr_payload, "file": _artifact_from_file_analysis_payload,
             "doc": _artifact_from_generated_document_payload, "excel": _artifact_from_excel_analysis_payload}


def _iter_explicit_artifact_payloads(payload: _Row | list[_Row]) -> Iterator[_Row]:
    rows = payload if isinstance(payload, list) else trace_rows(payload, 3)
    for _, item in trace_artifact_sources(rows, False):
        yield item


def _iter_inferred_artifacts(payload: _Row | list[_Row]) -> Iterator[AgentArtifact]:
    rows = payload if isinstance(payload, list) else trace_rows(payload, 3)
    for kind, item in trace_artifact_sources(rows, True):
        if kind == "nested_doc":
            kind, item = "doc", {"document": item}
        if artifact := _DECODERS[kind](item):
            yield artifact


def _artifact_candidates(rows: list[_Row]) -> list[AgentArtifact]:
    # A live run merges these directly against its history. Explicit records win.
    found = [a for _, item in trace_artifact_sources(rows, False)
             if (a := artifact_from_dict(item)) and a.artifact_type]
    found.extend(a for a in _iter_inferred_artifacts(rows) if a.artifact_type)
    return found


def _extract_artifacts(payload: _Row, *, rows: list[_Row] | None = None) -> list[AgentArtifact]:
    candidates = _artifact_candidates(trace_rows(payload, 3) if rows is None else rows)
    return trace_additions([], candidates, _artifact_signature)
