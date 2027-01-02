"""Independent result gates over the existing run, tool receipts and read ports.

Execution receipts are immutable observations, not proof of a business effect.
The host freezes the acceptance contract before dispatch; a separate readback
adapter supplies evidence afterwards. No model or tool payload can select a
verifier, supply its verdict, or turn an unavailable verifier into a pass.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable
from xcagi_core import (
    VERIFICATION_PROTOCOL as PROTOCOL,
)
from xcagi_core import (
    clone_contract,
    latest_by_step,
    preview_proof,
    receipt_retention,
    verification_binding,
    verification_totals,
)

from app.application.agent_orchestrator.artifact_attachment import (
    _declared_files,
    _files_have_evidence,
    restore_artifact_projection,
)
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    AgentStep,
    ToolCall,
    active_plan_steps,
    utc_now_iso,
)
from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2, execution_tool_identity
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
from app.domain.task_lifecycle.results import (
    StepOutputs,
    execution_result_envelopes,
    execution_result_error,
    execution_result_pending_state,
)
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

ACCEPTED_STATUSES = frozenset({"verified", "not_required"})


def _scope(run: AgentRun, context: dict[str, Any]) -> dict[str, str]:
    from xcagi_core import verification_contract_scope

    return verification_contract_scope(run, context, canonical_hash)


def freeze_verification_contract(
    run: AgentRun,
    step: AgentStep,
    call: ToolCall,
    spec: ToolActionSpecV2 | None,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Called by the host before dispatch, never from tool/model JSON."""
    from xcagi_core import readback_routes, verification_capture

    contract = {
        "protocol": PROTOCOL,
        "scope": _scope(run, context),
        "step_id": step.step_id,
        "node_id": step.node_id,
        "call_id": call.call_id,
        "attempt": int(call.metadata.get("attempt_count") or step.attempt_count),
        "tool_id": step.tool_id,
        "action": step.action,
        "input_sha256": canonical_hash(call.params),
        "tool_version": str(spec.version) if spec else "",
        "schema_digest": spec.schema_digest if spec else "",
        "read_only": bool(spec and spec.is_read_only_call(call.params)),
    }
    declared = (step.tool_id, step.action)
    capture, contract["result_semantics"] = verification_capture(declared, spec)
    contract["output_schema"] = clone_contract(spec.output_schema) if spec else {}
    if capture == "report":
        from app.application.agent_orchestrator.verification_reports import capture_report_baseline

        contract["report_baseline"] = capture_report_baseline(run, step, context)
    elif capture in {"sales", "purchase"}:
        from app.application.agent_orchestrator import verification_transactions as ledger

        if capture == "sales" and step.action in ledger.SALES_ACTIONS:
            contract["authority_baseline"] = ledger.capture_sales_baseline(step, context)
        elif capture == "purchase" and step.action in ledger.PURCHASE_ACTIONS:
            contract["authority_baseline"] = ledger.capture_purchase_baseline(run, step, context)
    elif capture == "finance":
        from app.application.agent_orchestrator.verification_finance import (
            capture_finance_deletion_baseline,
        )

        contract["authority_baseline"] = capture_finance_deletion_baseline(step, context)
    elif capture == "delivery":
        from app.application.agent_orchestrator.verification_kellai import (
            delivery_verification_contract,
        )

        contract.update(delivery_verification_contract(run))
    from app.application.agent_orchestrator.verification_surface import (
        capture_surface_acceptance,
        supports_surface_verification,
    )

    if supports_surface_verification(step.tool_id, step.action):
        contract["surface_acceptance"] = capture_surface_acceptance(run, step, context)
    if capture == "employee":
        from app.application.employee_runtime.task_continuity import task_admission_origin
        from app.infrastructure.workspace import workspace_root

        contract["workspace_sha256"] = task_admission_origin({}, workspace_root())[
            "workspace_sha256"
        ]
        from app.application.agent_orchestrator.verification_workbook import (
            capture_template,
            is_workbook_write,
        )

        if is_workbook_write(step.params):
            contract["workbook_template"] = capture_template(step.params, context)
        from app.application.agent_orchestrator.verification_development import (
            capture_development,
            development_action,
        )

        if development_action(step.params)[1]:
            contract["development"] = capture_development(run, step, context)
    elif capture in {"document", "rollback", "rebuild"}:
        from app.application.dataset_rag.document_lifecycle import (
            agent_ingest_read_repository,
            capture_agent_rollback,
        )

        contract["dataset_store_sha256"] = canonical_hash(
            str(agent_ingest_read_repository().storage_path)
        )
        if capture == "rollback":
            contract["rollback_target"] = capture_agent_rollback(step, context)
        elif capture == "rebuild":
            from app.application.dataset_rag.rebuild_coordinator import capture_agent_rebuild

            contract["rebuild_baseline"] = capture_agent_rebuild(step, context)
    elif capture == "memory":
        from app.application.memory_v2_facade import capture_memory_baseline

        contract["memory_baseline"] = capture_memory_baseline(step, context)
    elif capture == "preview":
        from app.application.elt.preview_verification import capture_preview_inputs

        contract["elt_preview_inputs"] = capture_preview_inputs(step.params, context)
    # Registered aliases can require a second baseline after the declared one.
    _, resolved = readback_routes(declared, execution_tool_identity(*declared, step.params))
    if resolved == "import":
        from app.application.agent_orchestrator.task_background import task_execution_context
        from app.application.elt.preview_confirmation import capture_agent_execution

        contract["elt_execution_baseline"] = capture_agent_execution(
            run,
            step,
            {
                **context,
                "run_id": run.run_id,
                "step_id": step.step_id,
                **task_execution_context(run, step),
            },
        )
    if capture == "vector":
        from app.application.excel_vector_verification import capture_excel_vector

        contract["excel_vector_baseline"] = capture_excel_vector(step, context)
    contract["contract_sha256"] = canonical_hash(contract)
    call.metadata["verification_contract"] = contract
    _pending_report(call, "awaiting_execution_receipt")
    return clone_contract(contract)


def bind_execution_receipt(call: ToolCall) -> None:
    """Persist this digest with the raw receipt before making any verification I/O."""
    call.metadata["verification_output_sha256"] = canonical_hash(call.output)
    _pending_report(call, "awaiting_independent_readback")


def _pending_report(call: ToolCall, code: str) -> None:
    call.metadata["verification"] = {
        "protocol": PROTOCOL,
        "status": "pending",
        "accepted": False,
        "code": code,
        "call_id": call.call_id,
        "checks": [],
    }


def _binding_valid(run, step, call, context, contract) -> bool:
    return verification_binding(step, call, contract, (run, context), canonical_hash)


def observe_step_result(*, run, step, call, context):
    """Project the original immutable observation. A requested live recheck uses verify_step_result."""
    from xcagi_core import readback_routes

    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec

    contract = call.metadata.get("verification_contract") or {}
    report = call.metadata.get("verification") or {}
    action = step.tool_id, step.action
    spec = get_tool_action_spec(*action)
    if (
        spec and contract.get("read_only") is spec.is_read_only_call(call.params)
        and contract.get("schema_digest") == spec.schema_digest
        and contract.get("tool_version") == str(spec.version)
        and "_credential_authorization" not in context
        and not _declared_files(call.output)
        and _binding_valid(run, step, call, context, contract)
        and _accepted_report_valid(run, step, call)
        and actor_tool_denial(*action, context, call.params) is None
    ):
        _, route = readback_routes(action, execution_tool_identity(*action, call.params))
        if (
            contract.get("read_only") is True and contract.get("result_semantics") == "observation"
            and report.get("code") == "read_only_output_contract_checked"
        ):
            return clone_contract(report)
        checks = report.get("checks") or []
        if report.get("status") == "verified" and len(checks) == 1:
            from app.application.business_db_write_verification import unchanged_business_evidence

            try:
                if unchanged_business_evidence(replace(step, params=call.params), context, checks[0], route):
                    return clone_contract(report)
            except RECOVERABLE_ERRORS + BOUNDARY_ERRORS:
                # An unavailable version must go through the original live denial path.
                pass
    return verify_step_result(run=run, step=step, call=call, context=context)


def verify_step_result(
    *, run: AgentRun, step: AgentStep, call: ToolCall, context: dict[str, Any]
) -> dict[str, Any]:
    """Re-read facts without dispatching the business tool or touching its receipt."""
    previous = call.metadata.get("verification") or {}
    contract = call.metadata.get("verification_contract") or {}
    report: dict[str, Any] = {
        "protocol": PROTOCOL,
        "status": "inconclusive",
        "accepted": False,
        "code": "verification_binding_invalid",
        "scope": clone_contract(contract.get("scope") or {}),
        "step_id": step.step_id,
        "call_id": call.call_id,
        "contract_sha256": contract.get("contract_sha256", ""),
        "output_sha256": call.metadata.get("verification_output_sha256", ""),
        "observed_at": utc_now_iso(),
        "verification_attempt": int(previous.get("verification_attempt") or 0) + 1,
        "checks": [],
    }
    try:
        if _binding_valid(run, step, call, context, contract):
            report.update(_evaluate(run, step, call, context, contract))
    except (SchemaError, Unresolvable) + RECOVERABLE_ERRORS + BOUNDARY_ERRORS:
        # Unknown source state is never evidence of absence or permission to replay.
        report.update(status="inconclusive", code="verification_source_unavailable", checks=[])
    report["accepted"] = report["status"] in ACCEPTED_STATUSES
    report["evidence_sha256"] = canonical_hash(report["checks"])
    from app.application.agent_orchestrator.verification_integrity import (
        _catalog_observation_proof,
    )

    try:
        from app.application.super_employee.para_recovery import observation_signature

        if ack_proof := observation_signature(call, report):
            report["para_original_ack_proof"] = ack_proof
        observation_proof = _catalog_observation_proof(call, report)
        if observation_proof is not None:
            report["catalog_observation_proof"] = observation_proof
    except (TypeError, ValueError):
        report.update(
            status="inconclusive",
            accepted=False,
            code="verification_source_unavailable",
            checks=[],
            evidence_sha256=canonical_hash([]),
        )
    report["report_sha256"] = canonical_hash(report)
    call.metadata["verification"] = clone_contract(report)
    return report


def _evaluate(run, step, call, context, contract) -> dict[str, Any]:
    from xcagi_core import verification_verdict

    from app.application.agent_orchestrator.verification_cognition import plan_admission_receipt
    from app.application.agent_orchestrator.verification_kellai import can_observe_kellai_delivery
    from app.application.agent_orchestrator.verification_multitask import (
        verified_employee_admission,
    )

    def authorized():
        if "_credential_authorization" not in context:
            return True
        from app.application.aiopen.service import api_key_permits_execution

        return api_key_permits_execution(context, step.tool_id, step.action)

    def original():
        from app.application.super_employee.para_recovery import pending_original

        return pending_original(step, call)

    def schema_matches():
        schema = contract["output_schema"]
        Draft202012Validator.check_schema(schema)
        # Empty registry prevents retrieval of untrusted remote references.
        validator = Draft202012Validator(schema, registry=Registry())
        return next(validator.iter_errors(call.output), None) is None

    def read():
        from app.application.agent_orchestrator.verification_readback import (
            verify_independent_result,
        )

        return verify_independent_result(
            run=run,
            step=replace(step, params=clone_contract(call.params)),
            call=call,
            output=clone_contract(call.output),
            context=dict(context),
        )

    def permitted():
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial

        return actor_tool_denial(step.tool_id, step.action, context, call.params) is None

    def observation():
        from app.application.tools.platform_read import valid_observation

        return valid_observation(step.tool_id, step.action, call.params, call.output)

    verdict = verification_verdict(
        run.metadata,
        step.node_id,
        step.tool_id,
        step.action,
        call.output,
        contract,
        {
            "authorized": authorized,
            "delivery": lambda: can_observe_kellai_delivery(run, step, call),
            "employee": lambda: verified_employee_admission(step, call.output, context),
            "plan": lambda: plan_admission_receipt(call.output),
            "pending": lambda: pending_execution_receipt(call.output),
            "settled": lambda: (
                not execution_result_pending_state(call.output)
                and not any(
                    row.get("error") or row.get("error_code")
                    for row in execution_result_envelopes(call.output)
                )
            ),
            "original": original,
            "error": lambda: execution_result_error(call.output),
            "schema": schema_matches,
            "read": read,
            "files_match": _files_have_evidence,
            "files": lambda: _declared_files(call.output),
            "permitted": permitted,
            "observation": observation,
        },
    )
    if verdict is not None:
        return verdict
    return {
        "status": "not_required",
        "code": "read_only_output_contract_checked",
        "checks": [
            {
                "check_id": "output_schema",
                "status": "passed",
                "source": "host_tool_contract",
                "evidence": {
                    "schema_sha256": canonical_hash(contract["output_schema"]),
                    "business_fact_verified": False,
                },
            }
        ],
    }


def latest_step_call(run: AgentRun, step: AgentStep) -> ToolCall | None:
    return next((call for call in reversed(run.tool_calls) if call.step_id == step.step_id), None)


def pending_execution_receipt(output: dict[str, Any], *, include_blocked: bool = False) -> bool:
    """Recognize known unfinished receipts; a block alone is not admission evidence."""
    return receipt_retention_state(output, include_blocked=include_blocked)[0]


def receipt_retention_state(
    output: dict[str, Any], *, include_blocked: bool = False
) -> tuple[bool, str, bool]:
    """Resolve admission, wait and reconciliation from the same canonical envelopes."""
    return receipt_retention(output, include_blocked, StepOutputs)[:3]


def _accepted_report_valid(run: AgentRun, step: AgentStep, call: ToolCall) -> bool:
    try:
        return verification_binding(
            step,
            call,
            call.metadata.get("verification_contract"),
            (run, run.metadata.get("runtime_context") or {}),
            canonical_hash,
            files=_files_have_evidence,
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def preview_continuation_params(run: AgentRun, step: AgentStep, call: ToolCall) -> dict | None:
    """A verified, effect-free ELT pause may propose a separately approved preview."""
    if (call.tool_id, call.action) != ("elt_import", "preview") or call.output.get(
        "requires_user_decision"
    ) is not True:
        return None
    original = copy.deepcopy(step)
    original.params, original.output = clone_contract(call.params), clone_contract(call.output)
    if not _accepted_report_valid(run, original, call):
        return None
    if not preview_proof(call.metadata["verification"], call.output, PROTOCOL, True):
        return None
    proposed = {**call.params, **call.output["resume_params"]}
    return proposed if proposed != call.params else None


def verification_supports_preview_observation(report: Any, output: Any) -> bool:
    """Qualify a native ELT preview that must not count as a business effect."""
    return preview_proof(report, output, PROTOCOL, False)


def step_verification_blocked(run: AgentRun, step: AgentStep) -> bool:
    return _step_blocked(run, step, latest_step_call(run, step))


def _step_blocked(run: AgentRun, step: AgentStep, call: ToolCall | None) -> bool:
    if call is None or not call.metadata.get("verification_contract"):
        from app.application.agent_orchestrator.clarification import control_verification_report

        if control_verification_report(run, step) is not None:
            return False
        return bool(
            step.status == "completed"
            and any(item.metadata.get("verification_contract") for item in run.tool_calls)
        )
    if call.output.get("success") is not True and not pending_execution_receipt(call.output):
        return False
    if _accepted_report_valid(run, step, call):
        return False
    return not (
        step.status in {"waiting_user", "pending"}
        and step.output == call.output
        and step.params == preview_continuation_params(run, step, call)
    )


def verified_enterprise_admission(run: AgentRun, step: AgentStep) -> bool:
    """Read the bound verifier's admission verdict, not fields asserted by the tool."""
    from xcagi_core import verified_enterprise_plan

    return verified_enterprise_plan(run, step, latest_step_call, _accepted_report_valid)


def verified_step_output(run: AgentRun, step: AgentStep) -> dict[str, Any]:
    """Project current evidence without rewriting the original execution receipt."""
    return _verified_output_for_call(run, step, latest_step_call(run, step))


def _verified_output_for_call(
    run: AgentRun, step: AgentStep, call: ToolCall | None
) -> dict[str, Any]:
    from xcagi_core import verified_projection

    from app.application.agent_orchestrator.verification_cognition import plan_admission_receipt
    from app.application.super_employee.para_recovery import verified_original

    kind, proof = verified_projection(
        run,
        step,
        call,
        _step_blocked(run, step, call),
        _accepted_report_valid,
        StepOutputs,
        (verified_original, plan_admission_receipt),
    )
    if kind == "original":
        return clone_contract(step.output)
    if kind in {"pending", "unknown"}:
        output = clone_contract(step.output)
        output.update(
            success=False,
            retryable=False,
            verification=clone_contract(call.metadata.get("verification") or {}) if call else {},
        )
        if kind == "pending" and call is not None:
            output["execution_state"] = execution_result_pending_state(call.output)
        else:
            output.update(
                execution_state="unknown",
                outcome="unknown",
                reconciliation_required=True,
                error_code="result_verification_required",
            )
        return output
    if call is None:
        raise ValueError("核验结果缺少原执行回执")
    receipt = clone_contract(call.output)
    if kind == "running":
        return {
            **clone_contract(call.output),
            "running": True,
            "accessibility_trusted": proof,
            "message": "已核实应用正在运行",
            "execution_receipt": receipt,
        }
    details: dict[str, Any] = {}
    if kind == "delivery":
        message = "子任务交付已由原 SQL 与独立业务证据核验"
        details["data"] = clone_contract(proof)
    elif kind == "admission":
        message = "任务准入已核验；子任务仍须独立审批，业务尚未完成"
        details.update(data={"agent_run_id": proof["task_id"]}, admission=clone_contract(proof))
    elif kind == "completed":
        message = "原任务已由独立业务证据核验完成"
    elif kind == "receipt":
        message = "原执行回执已核验，业务目标仍待独立验收"
        details["business_effect_verified"] = False
    else:
        raise ValueError("无法识别的核验投影")
    return {
        "success": True,
        "execution_state": "completed",
        "message": message,
        **details,
        "verification": clone_contract(call.metadata["verification"]),
        "execution_receipt": receipt,
    }


def verified_effect_receipt(run: AgentRun, step: AgentStep) -> bool:
    """Settle an open effect only with its original independently verified receipt."""
    return _verified_effect_for_call(run, step, latest_step_call(run, step))


def _verified_effect_for_call(run: AgentRun, step: AgentStep, call: ToolCall | None) -> bool:
    from xcagi_core import verified_effect

    return verified_effect(
        run, step, call, _accepted_report_valid, StepOutputs, _verified_output_for_call
    )


def _active_step_calls(run: AgentRun) -> Iterator[tuple[AgentStep, ToolCall | None]]:
    steps = active_plan_steps(run, include_compensations=True)
    # Last attempt wins, including an unverified retry. Never cache across projections.
    try:
        latest = latest_by_step(run.tool_calls) if len(steps) > 1 else None
    except (AttributeError, TypeError):
        # Preserve the original lookup and its errors for malformed in-memory calls.
        latest = None
    for step in steps:
        yield step, latest.get(step.step_id) if latest is not None else latest_step_call(run, step)


def summarize_verification(run: AgentRun) -> dict[str, Any]:
    reports = []
    for step, call in _active_step_calls(run):
        if call is not None and call.metadata.get("verification_contract"):
            report = clone_contract(call.metadata.get("verification") or {})
            if report.get("status") in ACCEPTED_STATUSES and _step_blocked(run, step, call):
                report.update(
                    status="inconclusive", accepted=False, code="verification_binding_changed"
                )
        elif step.status == "completed":
            from app.application.agent_orchestrator.clarification import control_verification_report

            report = control_verification_report(run, step) or {
                "status": "not_verified",
                "accepted": False,
                "code": "historical_receipt_has_no_verification_contract",
                "checks": [],
            }
        else:
            continue
        reports.append({"step_id": step.step_id, "node_id": step.node_id, **report})
    status, accepted, verified, reads = verification_totals(reports)
    return {
        "protocol": PROTOCOL,
        "status": status,
        "accepted": accepted,
        "independently_verified_steps": verified,
        "contract_only_steps": reads,
        "steps": reports,
    }


def verification_blocked(run: AgentRun) -> bool:
    return any(_step_blocked(run, step, call) for step, call in _active_step_calls(run))


def project_verification(run: AgentRun) -> dict[str, Any]:
    """Keep task/UI projections current even if the next verification read crashes."""
    report = summarize_verification(run)
    run.metadata["verification"] = report
    run.final_output["verification"] = clone_contract(report)
    return report


def restore_verified_artifacts(
    run: AgentRun, step: AgentStep, call: ToolCall, attach_artifacts=None
) -> None:
    """Rebuild the download projection from the original accepted receipt, once."""
    if step_verification_blocked(run, step) or call.output.get("success") is not True:
        return
    restore_artifact_projection(run, step, call, attach_artifacts)


class VerificationEngine:
    """Host facade; all persistence remains on AgentRun/ToolCall and their existing CAS."""

    freeze = staticmethod(freeze_verification_contract)
    verify = staticmethod(verify_step_result)
    summarize = staticmethod(summarize_verification)
