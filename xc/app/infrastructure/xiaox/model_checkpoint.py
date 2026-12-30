"""Bind a host-only recovery wait to the original interrupted model request."""

from __future__ import annotations

from typing import Any

import xcagi_core as core

from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_runtime.goal_admission import INVENTORY_KEY, review_input_identity
from app.application.agent_runtime.verification_budget import VERIFIER_VERSION
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    receipt_settled_failure,
    receipt_verified,
)
from app.domain.task_lifecycle.goal_review_models import reviews_at_delivery
from app.infrastructure.xiaox.lifecycle import native_attempt_unsettled


def original_model_response(
    call: dict[str, Any], terminal: Any, response_model: str
) -> dict[str, Any] | None:
    return core.original_model_response(call, terminal, response_model, canonical_digest)


def _checkpoint_kind(run: Any, call: dict, rows: list[dict]) -> str:
    runtime = run.metadata["xiaox_runtime"]
    if native_attempt_unsettled(runtime) or not all(
        receipt_verified(row) or receipt_settled_failure(row) for row in rows
    ):
        return ""
    return core.checkpoint_kind(
        run.metadata, call, lambda: not rows and not run.tool_calls, reviews_at_delivery, VERIFIER_VERSION
    )


def pending_model_checkpoint(run: Any, rows: list[dict]) -> str:
    """Only a unique host checkpoint may park independently of a native turn."""
    key = core.checkpoint_wait(run, rows, None, True, requires_retry_reconciliation, _checkpoint_kind, canonical_digest)
    return key if key is not None else ""


def checkpoint_recovery_exhausted(run: Any, request_id: str) -> bool:
    call = run.metadata["xiaox_runtime"]["model_requests"][request_id]
    return core.checkpoint_exhausted(run.metadata, call)


def settled_model_checkpoint(run: Any, rows: list[dict], request_id: str) -> bool:
    """Opening this wait requires the exact settled response, even after a restart."""
    return core.checkpoint_wait(
        run, rows, request_id, False, requires_retry_reconciliation, _checkpoint_kind, canonical_digest
    ) is not None


def record_checkpoint_rejection(run: Any, request_id: str, call: dict) -> None:
    """Close only the wait that observed this exact authoritative failed request."""
    core.close_checkpoint(run, request_id, call)


_CHECKPOINT = "model_checkpoint_request_id"


_REPLAY_ERROR = "原核验检查点与已结算的模型响应不一致"
_CLAIM_ERRORS = {
    "replay": _REPLAY_ERROR,
    "identity": "原模型检查点与队列受理身份不一致",
    "changed": "原模型检查点已变化",
    "phase": "原检查点与当前运行阶段不一致",
}


def _claim(metadata: dict, review: bool, *, replay: bool):
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    source, checkpoint = core.checkpoint_claim(metadata, review, replay, reviews_at_delivery)
    if source in _CLAIM_ERRORS:
        raise XiaoxBindingError("goal_verification_evidence_changed", _CLAIM_ERRORS[source])
    return source, checkpoint


def verification_replay_response(binding: Any, job: dict, *, verification_only: bool) -> dict | None:
    """Read the exact response that released a parked review under its original queue claim."""
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    _, checkpoint = _claim(binding.run.metadata, verification_only, replay=True)
    calls = binding.metadata.get("model_requests") or {}
    progress = job.get("progress") or {}
    if checkpoint is None and progress.get("state") == "response_received":
        return progress

    batch = job.get("batch_checkpoint")
    batch_id = f"batch-{len(batch.get('reports') or [])}" if batch else None
    call = core.replay_review_call(
        job, calls, batch_id, VERIFIER_VERSION, canonical_digest, checkpoint
    )
    if call is None:
        if checkpoint is not None:
            raise XiaoxBindingError("goal_verification_evidence_changed", _REPLAY_ERROR)
        return None
    return {
        "state": "response_received",
        "response": call["verification_response"],
        "verifier_version": VERIFIER_VERSION,
        "response_digest": call["verification_response_digest"],
        "attempt": 1,
        "batch_id": call.get("verification_batch_id"),
        "input": review_input_identity(job),
    }


def queued_checkpoint_source(parent: Any, *, verification_only: bool) -> str:
    """Validate the original queue claim before entering native execution."""
    source, _ = _claim(parent.metadata, verification_only, replay=False)
    return source


async def resume_stored_inventory(store: Any, run_id: str, config: Any, generation: int) -> None:
    """Finish only the pre-delivery inventory already bound to this recovered request."""
    import asyncio

    from app.application.agent_runtime.goal_admission import (
        advance_goal_inventory,
        prepare_goal_inventory,
    )
    from app.application.agent_runtime.goal_verification_task import invoke_goal_inventory
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    binding = store.get(run_id)
    parent = binding.run
    if queued_checkpoint_source(parent, verification_only=False) != "independent_goal_inventory":
        raise XiaoxBindingError("goal_inventory_changed", "缺少执行前检查点的原队列回执")
    key = parent.metadata["_xiaox_queued_request"][_CHECKPOINT]

    def consume(run, runtime):
        job = prepare_goal_inventory(run, runtime)
        call = (runtime.get("model_requests") or {}).get(key, {})
        if (
            not isinstance(call.get("reconciled_response"), dict)
            or call.get("inventory_response") != call["reconciled_response"]
            or _checkpoint_kind(run, call, []) != "inventory"
        ):
            raise XiaoxBindingError("goal_inventory_changed", "原执行前检查点与已结算响应不一致")
        updated = advance_goal_inventory(run, runtime)
        if updated == job:
            raise XiaoxBindingError("goal_inventory_changed", "未能消费已核验的原执行前响应")

    binding = store.update(run_id, consume, generation=generation)
    while binding.run.metadata[INVENTORY_KEY]["state"] == "running":
        # Any remaining phase is distinct from the response consumed above.
        # Its original authorization, request ceiling and time/cost budgets apply.
        prior = binding.run.metadata[INVENTORY_KEY]
        await asyncio.to_thread(invoke_goal_inventory, binding, config)
        binding = store.update(run_id, advance_goal_inventory, generation=generation)
        if binding.run.metadata[INVENTORY_KEY] == prior:
            raise XiaoxBindingError("goal_inventory_changed", "原检查点未收到已结算的下一阶段响应")
