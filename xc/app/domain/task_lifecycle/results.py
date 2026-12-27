"""Pure result-envelope classification shared by task execution adapters."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from xcagi_core import UNFINISHED_STATES as _UNFINISHED_STATES
from xcagi_core import execution_outcome, execution_result_states, surface_policy
from xcagi_core import (
    verification_supports_business_completion as verification_supports_business_completion,
)

STATE_DIMENSION_PROTOCOL = "xcmax.task-state-dimensions.v1"
STATE_DIMENSION_FIELDS = (
    "execution_status",
    "approval_status",
    "verification_status",
    "delivery_status",
)


def navigation_read(row, peers, verified):
    """An observed screen is a prerequisite only for its own verified navigation."""
    if row.get("read_only") is not True or row.get("tool_id") != "desktop_automation":
        return False
    receipt = row["receipt"]
    calls = receipt.get("tool_calls")
    if not (
        row.get("action") in ("computer_observe", "computer_status")
        and receipt.get("execution_receipt_verified") is True and receipt.get("contract_checked") is True
        and receipt.get("business_effect_verified") is False
        and isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict)
        and calls[0].get("status") == "completed" and calls[0].get("action") == row["action"]
        and isinstance(calls[0].get("output"), dict) and calls[0]["output"].get("success") is True
    ):
        return False
    return any(
        isinstance(other, dict) and other.get("action") == "computer_execute" and other.get("generation") == row.get("generation")
        and other.get("state") == "completed" and verified(other) and verified_document_navigation(other)
        and (row["action"] == "computer_status" or (
            calls[0]["output"].get("snapshot_id")
            and calls[0]["output"]["snapshot_id"] == other["params"].get("snapshot_id")
        ))
        for other in peers
    )


def verified_document_navigation(row: dict) -> bool:
    """Only the original, bound computer call can finish a navigation request."""
    from app.domain.autonomy.computer_use_policy import navigation_assertion
    from app.domain.browser_receipt import evidence_hash

    receipt = row.get("receipt")
    if not isinstance(receipt, dict):
        return False
    params = row.get("params")
    calls = receipt.get("tool_calls")
    if (
        (row.get("tool_id"), row.get("action")) != ("desktop_automation", "computer_execute")
        or receipt.get("verification_scope") != "visible_page_assertion"
        or receipt.get("execution_receipt_verified") is not True
        or receipt.get("business_effect_verified") is not False
        or not isinstance(params, dict) or params.get("target") != "desktop"
        or not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict)
    ):
        return False
    call = calls[0]
    meta = call.get("metadata")
    if not isinstance(meta, dict):
        return False
    contract = meta.get("verification_contract")
    if not isinstance(contract, dict) or not isinstance(contract.get("surface_acceptance"), dict):
        return False
    acceptance = contract["surface_acceptance"]
    return (
        acceptance.get("scope") == "recorded_document_origin"
        and acceptance.get("assertion") == navigation_assertion(params.get("steps"))
        and contract.get("input_sha256") == evidence_hash(params)
        and call.get("call_id") == contract.get("call_id")
        and call.get("status") == "completed"
        and verification_supports_surface_completion(meta.get("verification"), contract, call.get("output"))
    )


def verification_supports_surface_completion(report: Any, contract: Any, output: Any) -> bool:
    """An original browser or desktop postcondition cannot attest an external write."""
    return _surface_completion(report, contract, output, owned=False)


def verification_supports_owned_screen_completion(report: Any, contract: Any, output: Any) -> bool:
    """Check the owned DOM observation bound to the original call."""
    return _surface_completion(report, contract, output, owned=True)


def _surface_completion(report, contract, output, *, owned):
    """After host readback, bind the original digests to the native scope decision."""
    from app.domain.autonomy.browser_policy import BROWSER_ACTIONS, BROWSER_OBSERVATIONS
    from app.domain.browser_receipt import evidence_hash

    if not all(isinstance(value, dict) for value in (report, contract, output)):
        return False
    checks = report.get("checks")
    if not isinstance(checks, list) or len(checks) != 1 or not isinstance(checks[0], dict):
        return False
    check = checks[0]
    if not surface_policy(report, contract, output, check, owned, BROWSER_ACTIONS - BROWSER_OBSERVATIONS):
        return False
    acceptance = contract["surface_acceptance"]
    assertion = acceptance["assertion"]
    evidence = check["evidence"]
    try:
        if not (
            all(report.get(key) == contract.get(key) for key in ("scope", "step_id", "call_id"))
            and report.get("contract_sha256") == contract.get("contract_sha256")
            == evidence.get("contract_sha256")
            and report.get("report_sha256") == evidence_hash({k: v for k, v in report.items() if k != "report_sha256"})
            and report.get("evidence_sha256") == evidence_hash(checks)
            and report.get("output_sha256") == evidence_hash(output)
        ):
            return False
        if owned:
            return evidence["assertion_sha256"] == evidence_hash(assertion)
        if (
            contract.get("contract_sha256") != evidence_hash({k: v for k, v in contract.items() if k != "contract_sha256"})
            or execution_result_error(output) or execution_result_requires_reconciliation(output)
        ):
            return False
        if acceptance["scope"] == "recorded_document_origin":
            observed = output["verification"]
            return bool(
                evidence.get("params_sha256") == contract.get("input_sha256") and contract.get("input_sha256")
                and acceptance["effect_request_id"] == output.get("request_id") == evidence.get("request_id")
                and observed.get("assertion_sha256") == evidence_hash(assertion)
                and observed.get("expected_sha256") == observed.get("observed_sha256") == evidence_hash(assertion["expected"])
            )
        return evidence["assertion_sha256"] == evidence_hash(assertion)
    except (TypeError, ValueError):
        return False


class ResultArtifactReference(BaseModel):
    """An authorized reference to original bytes, never a copied business file."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    artifact_id: str
    uri: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResultSource(BaseModel):
    """Versioned projection of the existing SQL Run and its original calls."""

    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    parent_run_id: str
    task_id: str
    generation: int = Field(ge=0)
    version: str
    execution_status: str
    verification_status: Literal["verified", "contract_checked", "unverified"]
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    call_ids: list[str]
    step_ids: list[str]
    children: list[str]
    dependencies: list[str]
    evidence: list[dict[str, Any]]
    artifacts: list[ResultArtifactReference]
    subtree_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResultManifest(BaseModel):
    """A reproducible index over SQL evidence, with no execution or success authority."""

    model_config = ConfigDict(extra="forbid", strict=True)
    protocol: Literal["xcmax.result-manifest.v1"] = "xcmax.result-manifest.v1"
    root_run_id: str
    user_id: str
    tenant_id: str
    mod_id: str
    complete: bool
    state: str
    sources: list[ResultSource] = Field(max_length=10000)
    conflicts: list[dict[str, Any]]
    affected_run_ids: list[str]
    preserved_run_ids: list[str]
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def goal_receipt_evidence(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Copy business facts without binding the mutable phase display to their digest."""
    operation = {key: copy.deepcopy(row.get(key)) for key in ("tool_id", "action", "params")}
    raw = row.get("receipt")
    receipt = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    receipt.pop("state_dimensions", None)
    # Omit only a derived view matching the already bound execution facts.
    # Contradictory flags and every original execution fact stay in the digest.
    no_effect_failure = receipt.get("status") == "failed" and (
        execution_result_proven_not_executed(receipt)
    )
    if receipt.get("definitive_failure") is no_effect_failure:
        receipt.pop("definitive_failure", None)
    return operation, receipt, isinstance(raw, dict)


_EXECUTION_ENVELOPE_KEYS = frozenset(
    {
        "success",
        "ok",
        "error",
        "outcome",
        "execution_state",
        "execution_status",
        "execution_outcome",
        "exit_status",
        "outcome_unknown",
        "reconciliation_required",
        "requires_reconciliation",
        "requires_token",
        "pending_approval",
        "needs_user_input",
        "task_id",
        "execution_id",
    }
)

_EMPLOYEE_RECEIPT_KEYS = (_EXECUTION_ENVELOPE_KEYS - {"ok", "success", "error"}) | {
    "agent_run_id",
    "run_id",
    "agent_status",
    "run_status",
    "execution",
    "effect",
    "committed",
    "unknown",
    "in_flight",
    "approval_request_id",
}


class StepOutputs(list[dict[str, Any]]):
    """Host-assembled step receipts. A serialized tool response cannot opt in."""


def execution_result_envelopes(
    data: dict[str, Any], *, include_execution: bool = False
) -> Iterator[dict[str, Any]]:
    """Walk result envelopes; authoritative receipt readers include execution summaries.

    Ordinary control replies may embed a separate unfinished workflow summary.
    Business rows in items/sheets are never interpreted as run states.
    """
    pending: list[tuple[dict[str, Any], dict[str, Any] | None, str]] = [(data, None, "")]
    seen: set[int] = set()
    read_only_verdict = False
    start = 0
    while pending:
        current, parent, location = pending.pop()
        if location == "host_step":
            start = len(seen)  # Keep cycle detection across host steps.
        if id(current) in seen:
            continue
        if len(seen) - start >= 256:
            yield {"error": "任务结果层级超限，需核对原结果", "requires_reconciliation": True}
            return
        seen.add(id(current))
        # A tool can return an order/customer row in data. Its generic status
        # describes that entity, not whether the tool ran (e.g. cancelled order).
        # Keep business evidence visible, but classify only explicit execution
        # envelopes. Nested output/result wrappers retain their ordinary meaning.
        # Trace adapters copy their own run ID onto business data; only an
        # independent child-run identity denotes an execution envelope.
        if (
            parent is not None
            and location == "native_output"
            and parent.get("handler") == "direct_python"
            and parent.get("read_only") is True
            and parent.get("ok") is True
            and current.get("ok") is True
            and current.get("read_only") is True
            and current.get("side_effects") == []
            and current.get("status") in ("rejected", "blocked")
        ):
            # A completed read-only assessment may reject its subject. Only
            # this native business verdict is omitted from lifecycle projection.
            read_only_verdict = True
            if _EMPLOYEE_RECEIPT_KEYS.intersection(current):
                yield current
            else:
                yield {key: value for key, value in current.items() if key != "status"}
        elif (
            parent is not None
            and location == "data"
            and not (
                _EXECUTION_ENVELOPE_KEYS.intersection(current)
                or any(
                    current.get(key)
                    and current[key] not in (parent.get("run_id"), parent.get("agent_run_id"))
                    for key in ("run_id", "agent_run_id")
                )
            )
        ):
            yield {key: value for key, value in current.items() if key not in {"state", "status"}}
        else:
            yield current
        children = [
            (
                current.get(key),
                current,
                "native_output" if key == "output" and location == "handler" else key,
            )
            for key in (
                "result",
                "output",
                "data",
                "payload",
                "final_output",
                "business_result",
                "chat_payload",
            )
        ]
        if include_execution:
            children.append((current.get("execution"), None, ""))
        for key in ("outputs", "node_outputs"):
            outputs = current.get(key)
            if isinstance(outputs, dict):
                children.extend((value, None, "") for value in outputs.values())
            elif isinstance(outputs, list):
                handler = key == "outputs" and current.get("handlers") == ["direct_python"]
                kind = "handler" if handler else ""
                if current is data and isinstance(outputs, StepOutputs):
                    kind = "host_step"
                children.extend((value, None, kind) for value in outputs)
        for key in ("tool_records", "legacy_tool_records", "_tool_records"):
            records = current.get(key)
            if isinstance(records, list):
                children.extend(
                    (record.get("output"), None, "")
                    for record in records
                    if isinstance(record, dict)
                )
        pending.extend(entry for entry in reversed(children) if isinstance(entry[0], dict))
    if read_only_verdict and not include_execution:
        # A parent's or child's explicit execution summary still owns any
        # uncertain effects, even when the report itself claims a safe verdict.
        if execution_result_outcome_unknown(data, include_execution=True):
            yield {"requires_reconciliation": True}


def execution_result_facts(
    data: dict[str, Any], *, include_execution: bool = False
) -> tuple[str, str, bool, bool]:
    """Return wait reason, pending state, unknown outcome and reconciliation in one pass."""
    return execution_outcome(execution_result_envelopes(data, include_execution=include_execution))


def execution_result_wait_reason(data: dict[str, Any]) -> str:
    return execution_result_facts(data)[0]


def execution_result_error(data: dict[str, Any]) -> str:
    """Inspect canonical result envelopes, never infer success from HTTP delivery."""
    failure = None
    for result in execution_result_envelopes(data):
        if result.get("error"):
            return str(result["error"])
        for key in ("verification", "artifact_postcondition"):
            report = result.get(key)
            if report is False:
                return "任务结果未通过核验"
            if not isinstance(report, dict):
                continue
            states = execution_result_states(report, include_verdict=True)
            # This only rejects explicit negative receipts. A claimed pass is
            # not independent evidence; its collection belongs to the verifier.
            if (
                report.get("error")
                or states & (_UNFINISHED_STATES | {"unverified", "not_verified", "inconclusive"})
                or any(
                    report.get(flag) is False for flag in ("success", "ok", "passed", "accepted")
                )
                or (report.get("verified") is False and "not_required" not in states)
            ):
                return str(
                    report.get("error")
                    or report.get("reason")
                    or report.get("message")
                    or "任务结果未通过核验"
                )
        states = execution_result_states(result)
        if (
            states & _UNFINISHED_STATES
            or result.get("reconciliation_required")
            or result.get("requires_reconciliation")
            or result.get("outcome_unknown") is True
            or result.get("pending_approval")
            or result.get("requires_token")
            or result.get("needs_user_input")
            or (
                (result.get("execution_accepted") is True or result.get("accepted") is True)
                and "completed" not in states
            )
        ):
            return str(result.get("message") or "任务尚未完成")
        outputs = result.get("outputs")
        if outputs is not None:
            if isinstance(outputs, dict):
                outputs = list(outputs.values())
            if not isinstance(outputs, list) or any(not isinstance(item, dict) for item in outputs):
                return "任务结果无效"
        if failure is None and (result.get("success") is False or result.get("ok") is False):
            failure = result
    if failure is not None:
        return str(failure.get("message") or failure.get("summary") or "任务执行失败")
    return ""


def execution_result_outcome_unknown(
    data: dict[str, Any], *, include_execution: bool = False
) -> bool:
    """Distinguish uncertain effects from ordinary pending or approval states."""
    rows = execution_result_envelopes(data, include_execution=include_execution)
    return execution_outcome(rows, stop_on_unknown=True)[2]


def execution_result_proven_not_executed(data: dict[str, Any]) -> bool:
    """An explicit failed receipt must consistently attest that no effect occurred."""
    execution = data.get("execution")
    if not (
        data.get("success") is False
        and isinstance(execution, dict)
        and execution.get("outcome") == "not_executed"
        and execution.get("committed") is False
    ):
        return False
    return not execution_result_outcome_unknown(data, include_execution=True) and all(
        not execution_result_states(row)
        - {"failed", "cancelled", "rejected", "expired", "not_started", "not_executed"}
        and not any(
            row.get(flag)
            for flag in (
                "success",
                "ok",
                "verified",
                "execution_accepted",
                "accepted",
                "pending_approval",
                "requires_token",
                "needs_user_input",
                "requires_user_decision",
            )
        )
        and ("committed" not in row or row["committed"] is False)
        and row.get("effect") in (None, "none")
        and (
            "execution" not in row
            or (
                isinstance(row["execution"], dict)
                and row["execution"].get("outcome") == "not_executed"
                and row["execution"].get("committed") is False
            )
        )
        and row.get("in_flight", 0) == 0
        and row.get("unknown", 0) == 0
        for row in execution_result_envelopes(data, include_execution=True)
    )


def execution_result_pending_state(data: dict[str, Any]) -> str:
    rows = execution_result_envelopes(data)
    return execution_outcome(rows, check_pending=True, stop_on_unknown=True)[1]


def execution_result_requires_reconciliation(data: dict[str, Any]) -> bool:
    return execution_result_facts(data)[3]


def normalize_execution_result(data: dict[str, Any]) -> dict[str, Any]:
    """Keep the first receipt and durable replay on the same result contract.

    A transport success cannot override an unfinished or failed child execution.
    Retain its original identity/evidence while making the outer status usable
    by execution, billing and graph consumers. Business status is not run state.
    """
    error = execution_result_error(data)
    requires_reconciliation = execution_result_requires_reconciliation(data)
    if not (error or requires_reconciliation):
        return data
    result = dict(data)
    if error:
        result.update(success=False, message=error)
    if requires_reconciliation:
        # Known waits require reconciliation only with independent uncertain evidence.
        result.update(success=False, retryable=False, outcome="unknown", reconciliation_required=True)
    return result


def execution_result_awaits_approval(data: dict[str, Any]) -> bool:
    """Keep known approval/credential waits distinct from successful execution."""
    return execution_result_wait_reason(data) in {"approval", "authorization"}
