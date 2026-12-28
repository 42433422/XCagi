"""Bind native trace projections to the host records, event ledger and display limits."""

from __future__ import annotations

import logging
from typing import Any

from xcagi_core import trace_additions, trace_fields, trace_sources

from .run_models import AgentArtifact, AgentRun, MemoryReference, RetrievalCall
from .trace_artifacts import (
    _append_artifacts_to_final_output,
    _artifact_signature,
    _extract_artifacts,
    _refresh_artifact_metadata,
)
from .trace_model_usage import ModelUsageRecorder, _extract_llm_calls
from .trace_payloads import _coerce_trace_int, _event_fields, _iter_payload_dicts, _trace_safe_value

logger = logging.getLogger(__name__)


def _observation(item, default_query, memory):
    fields = trace_fields(item, memory)
    if fields is None:
        return None
    fields["query"] = fields["query"] or default_query or ""
    metadata = fields["metadata"]
    metadata["raw_trace"] = _trace_safe_value(metadata["raw_trace"])
    top_k = _coerce_trace_int(fields.pop("top_k"))
    for key, value in fields.items():
        if key in ("hits", "chunks", "citations"):
            fields[key] = [_trace_safe_value(row) for row in value]
        elif key != "metadata":
            fields[key] = str(value)
    fields["status"] = "failed" if fields["error"] else "completed"
    if memory:
        metadata["top_k"] = top_k
        return MemoryReference(**fields)
    return RetrievalCall(top_k=top_k or len(fields["chunks"]), **fields)


def _memory_reference_from_payload(item, *, default_query):
    return _observation(item, default_query, True)


def _retrieval_call_from_payload(item, *, default_query):
    return _observation(item, default_query, False)


def _iter_memory_payloads(payload):
    yield from trace_sources(list(_iter_payload_dicts(payload)), True)


def _iter_retrieval_payloads(payload):
    yield from trace_sources(list(_iter_payload_dicts(payload)), False)


def _first_list_value(item, keys):
    return next((item[key] for key in keys if isinstance(item.get(key), list)), [])


def _observations(rows, query, memory):
    return [
        entry for row in trace_sources(rows, memory)
        if (entry := _observation(row, query, memory)) is not None
    ]


def _extract_memory_references(payload, *, query=""):
    rows = _observations(list(_iter_payload_dicts(payload)), query, True)
    return trace_additions([], rows, _memory_reference_signature)


def _extract_retrieval_calls(payload, *, query=""):
    rows = _observations(list(_iter_payload_dicts(payload)), query, False)
    return trace_additions([], rows, _retrieval_signature)


def _preview(items, *keys):
    first = items[0] if items else {}
    return str(next((first[key] for key in keys if first.get(key)), ""))[:120]


def _retrieval_signature(call):
    return (
        call.query, call.retriever, call.source, len(call.chunks), len(call.citations),
        _preview(call.chunks, "chunk_index", "id", "text"),
        _preview(call.citations, "source", "chunk_index", "text"),
        call.status, call.error,
    )


def _memory_reference_signature(reference):
    return (
        reference.query, reference.memory_type, reference.source, len(reference.hits),
        reference.summary[:240], _preview(reference.hits, "chunk_id", "id", "content", "text"),
        reference.status, reference.error,
    )


def _refresh_retrieval_metadata(run: AgentRun) -> None:
    run.metadata["retrieval_call_count"] = len(run.retrieval_calls)
    run.metadata["retrieval_chunk_count"] = sum(len(call.chunks) for call in run.retrieval_calls)
    run.metadata["citation_count"] = sum(len(call.citations) for call in run.retrieval_calls)
    if run.retrieval_calls:
        last_call = run.retrieval_calls[-1]
        run.metadata["retriever"] = last_call.retriever
        run.metadata["retrieval_source"] = last_call.source


def _refresh_memory_metadata(run: AgentRun) -> None:
    run.metadata["memory_reference_count"] = len(run.memory_references)
    run.metadata["memory_hit_count"] = sum(
        len(reference.hits) for reference in run.memory_references
    )
    run.metadata["memory_sources"] = sorted(
        {reference.source for reference in run.memory_references if reference.source}
    )


def _append_retrieval_calls_to_run(run: AgentRun, calls: list[RetrievalCall]) -> None:
    for call in trace_additions(run.retrieval_calls, calls, _retrieval_signature):
        run.retrieval_calls.append(call)
        citation_sources = [
            str(citation.get("source") or citation.get("chunk_index") or "")
            for citation in call.citations[:5]
        ]
        run.add_event(
            "rag.retrieved" if call.status == "completed" else "rag.failed",
            f"记录 RAG 检索 {call.retriever}",
            {
                **_event_fields(call, "call_id", "query", "retriever", "source", "top_k"),
                "chunk_count": len(call.chunks),
                "citation_count": len(call.citations),
                "citation_sources": citation_sources,
                "error": call.error,
                "outcome": call.metadata.get("outcome"),
            },
        )
    if run.retrieval_calls:
        _refresh_retrieval_metadata(run)


def _append_memory_references_to_run(run: AgentRun, references: list[MemoryReference]) -> None:
    for reference in trace_additions(run.memory_references, references, _memory_reference_signature):
        run.memory_references.append(reference)
        first_sources = [
            str(hit.get("source") or hit.get("chunk_id") or hit.get("id") or "")
            for hit in reference.hits[:5]
        ]
        run.add_event(
            "memory.recalled" if reference.status == "completed" else "memory.failed",
            f"记录用户记忆召回 {reference.memory_type}",
            {
                **_event_fields(reference, "reference_id", "query", "memory_type", "source"),
                "hit_count": len(reference.hits),
                "summary_preview": reference.summary[:500],
                "hit_sources": first_sources,
                "error": reference.error,
            },
        )
    if run.memory_references:
        _refresh_memory_metadata(run)


def _publish(run, field, *counts):
    if rows := getattr(run, field):
        output = dict(run.final_output or {})
        output[field] = [row.to_dict() for row in rows]
        output.update((key, run.metadata.get(key, 0)) for key in counts)
        run.final_output = output


def _append_memory_references_to_final_output(run: AgentRun) -> None:
    _publish(run, "memory_references", "memory_hit_count")


def _append_retrieval_calls_to_final_output(run: AgentRun) -> None:
    _publish(run, "retrieval_calls", "retrieval_chunk_count", "citation_count")


class TraceRecorder:
    def __init__(self, model_usage: ModelUsageRecorder) -> None:
        self.model_usage = model_usage

    def enrich(self, run: AgentRun, payload: dict[str, Any], *, query: str) -> None:
        self.model_usage.append(run, _extract_llm_calls(payload))
        rows = list(_iter_payload_dicts(payload))
        _append_retrieval_calls_to_run(run, _observations(rows, query, False))
        _append_memory_references_to_run(run, _observations(rows, query, True))
        self.append_artifacts(run, _extract_artifacts(payload))

    def finalize(self, run: AgentRun) -> None:
        self.model_usage.finalize(run)
        _append_retrieval_calls_to_final_output(run)
        _append_memory_references_to_final_output(run)
        _append_artifacts_to_final_output(run)

    def append_artifacts(self, run: AgentRun, artifacts: list[AgentArtifact]) -> None:
        for artifact in trace_additions(run.artifacts, artifacts, _artifact_signature):
            # A response-side artifact is evidence, not an execution grant.
            artifact.metadata = {**artifact.metadata, "skip_dataset_ingest": True}
            run.artifacts.append(artifact)
            logger.info(
                "agent artifact recorded: run_id=%s artifact_id=%s artifact_type=%s name=%s uri=%s",
                run.run_id,
                artifact.artifact_id,
                artifact.artifact_type,
                artifact.name,
                artifact.uri,
            )
            run.add_event(
                "artifact.attached",
                f"Artifact 已附加: {artifact.artifact_type}",
                _event_fields(artifact, "artifact_id", "artifact_type", "name", "source", "uri"),
            )
        if run.artifacts:
            _refresh_artifact_metadata(run)
