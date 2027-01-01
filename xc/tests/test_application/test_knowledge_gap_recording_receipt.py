"""A retrieval result must not conceal a known gap recording exception."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from app.application.dataset_rag.models import DatasetAccessContext
from app.application.dataset_rag_app_service import DatasetRagApplicationService


@pytest.mark.parametrize("operation", ["query", "answer", "multi_query", "multi_answer", "stream"])
def test_gap_write_exception_is_observable_without_replaying(
    tmp_path, monkeypatch, caplog, operation
) -> None:
    service = DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        embedder=None,
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    context = DatasetAccessContext(
        actor_id="alice",
        tenant_id="t1",
        permissions=frozenset({"dataset.read", "dataset.write"}),
        is_admin=False,
    )
    service.ingest_document(
        dataset_id="kb-policy",
        source="policy.md",
        text="退货政策：签收后七天内可以申请无理由退货。" * 6,
        tenant_id="t1",
        chunk_strategy="fixed",
        access_context=context,
    )
    options = dict(
        query="报价单模板",
        top_k=3,
        retrieval_mode="keyword",
        access_context=context,
    )

    def request():
        if operation == "stream":

            async def collect():
                return [
                    event
                    async for event in service.stream_answer(dataset_id="kb-policy", **options)
                ]

            events = asyncio.run(collect())
            return next(event["data"] for event in events if event["event"] == "meta")
        if operation.startswith("multi_"):
            return getattr(service, operation)(dataset_ids=["kb-policy"], **options)
        return getattr(service, operation)(dataset_id="kb-policy", **options)

    with monkeypatch.context() as patcher:
        patcher.setattr("app.application.dataset_rag.query_gaps._MAX_ROWS_PER_DATASET", 0)
        refused = request()
    assert refused["success"] and refused["query_gap_recording_unconfirmed"]
    assert refused["query_gap_receipt"] == {"rejected": 1}
    assert not (tmp_path / "dataset_query_gaps.json").exists()

    initial = request()
    assert initial["query_gap_receipt"] == {"recorded": 1}
    assert initial["success"] and not initial["chunks"]
    assert "query_gap_recording_unconfirmed" not in initial
    path = tmp_path / "dataset_query_gaps.json"
    before = path.read_bytes()
    replace = Path.replace
    attempts = []

    def interrupted(self, target):
        if Path(target) == path:
            attempts.append(target)
            raise OSError("synthetic private query: 报价单模板")
        return replace(self, target)

    with monkeypatch.context() as patcher, caplog.at_level(
        logging.WARNING, logger="app.application.dataset_rag.quality_review"
    ):
        patcher.setattr(Path, "replace", interrupted)
        result = request()
    assert result["success"] and not result["chunks"]
    assert result["query_gap_recording_unconfirmed"] is True
    assert result["query_gap_receipt"] == {"unconfirmed": 1}
    assert len(attempts) == 1
    assert path.read_bytes() == before
    messages = [
        row.getMessage()
        for row in caplog.records
        if row.name == "app.application.dataset_rag.quality_review"
    ]
    assert messages == ["Knowledge gap recording unconfirmed"]

    recovered = request()
    assert recovered["success"] and not recovered["chunks"]
    assert "query_gap_recording_unconfirmed" not in recovered
    gaps = service.query_gaps("kb-policy", access_context=context)
    assert [row["count"] for row in gaps["gaps"]] == [2]


def test_gap_write_after_replace_never_replays(tmp_path, monkeypatch):
    from app.application.dataset_rag import query_gaps

    store = query_gaps.DatasetQueryGapStore(tmp_path / "gaps.json")
    publish = query_gaps.write_dataset_snapshot

    def failed_directory_sync(path, rows):
        publish(path, rows)
        raise OSError("directory sync failed")

    monkeypatch.setattr(query_gaps, "write_dataset_snapshot", failed_directory_sync)
    assert store.record(dataset_id="kb", tenant_id="t1", query="hello") is None
    assert [row["count"] for row in store.list(dataset_id="kb", tenant_id="t1")] == [1]
