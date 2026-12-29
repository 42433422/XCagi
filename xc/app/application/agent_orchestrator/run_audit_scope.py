"""Tenant checks for child results and run audit access."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from xcagi_core import (
    artifact_check_keys,
    artifact_conflict_owners,
    artifact_dependencies,
    artifact_proofs,
    audit_evidence,
    child_execution_state,
    manifest_outcome,
    project_children,
    registered_children,
)
from xcagi_core import clarification_wait as _clarification_wait  # noqa: F401
from xcagi_core import manual_reconciliation as _manual_reconciliation  # noqa: F401
from xcagi_core import result_scope as _result_scope

from app.application.agent_orchestrator.run_model_support import read_result_history
from app.domain.task_lifecycle.results import verification_supports_business_completion
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.domain.task_lifecycle.subtask_contract import SubtaskContract


def bound_child_run_ids(parent: Any) -> list[str]:
    """Read registered links, never infer children from an employee or task title."""
    return registered_children(parent.metadata)


def contracted_child_identity(
    parent: Any, child: Any, *, check_goal: bool = True
) -> SubtaskContract:
    """Validate the frozen host contract against both current SQL run identities."""
    from app.application.agent_orchestrator.subtask_contracts import validate_subtask_binding

    # The contract validator owns task, parent, root and goal identity. Audit
    # additionally rejects ambiguous Mod aliases and changes to a saved digest.
    contract = validate_subtask_binding(child, parent, current_goal=check_goal)
    if (contract.owner_id, contract.tenant_id, contract.mod_id) != _child_result_scope(parent, child):
        raise ValueError("subtask_contract_identity_changed")
    snapshots = parent.metadata.get("child_results") or {}
    snapshot = snapshots.get(child.run_id) if isinstance(snapshots, dict) else None
    if isinstance(snapshot, dict) and snapshot.get("contract_digest") not in (
        None,
        contract.digest,
    ):
        raise ValueError("subtask_contract_binding_changed")
    return contract


def _child_result_scope(parent: Any, child: Any) -> tuple[str, str, str] | None:
    scope = _result_scope(parent, require_tenant=False)
    if scope is None or scope != _result_scope(child, require_tenant=False):
        return None
    if not scope[1]:
        from app.application.agent_orchestrator.subtask_contracts import platform_management_child

        if not (child.metadata.get("subtask_contract") and platform_management_child(child, parent)):
            return None
    return scope


def attach_child_result(parent: Any, child: Any) -> bool:
    """Attach a snapshot only for the same authenticated owner, tenant and Mod."""
    scope = _child_result_scope(parent, child)
    child_context = child.metadata.get("runtime_context") or {}
    if (
        scope is None
        or child.run_id == parent.run_id
        or child_context.get("parent_run_id") != parent.run_id
    ):
        return False
    contract = None
    if "subtask_contract" in child.metadata:
        try:
            contract = contracted_child_identity(parent, child)
        except ValueError:
            return False
    parent.metadata.setdefault("child_results", {})[child.run_id] = {
        "status": child.status,
        "final_output": copy.deepcopy(child.final_output),
        "parent_task_id": child_context.get("parent_task_id"),
        "parent_run_id": child_context.get("parent_run_id"),
        "tenant_id": scope[1],
        "user_id": scope[0],
        "mod_id": scope[2],
        "source": "snapshot",
        "employee_id": child_context.get("employee_id"),
        **(
            {
                "task_id": contract.task_id,
                "contract_digest": contract.digest,
                "contract_revision": contract.revision,
            }
            if contract is not None
            else {}
        ),
    }
    return True


def _step_results(run, rows=None):
    """Give each host-bound node its own receipt budget, never an arbitrary tool list."""
    from app.domain.task_lifecycle.results import StepOutputs

    final = getattr(run, "final_output", None)
    projected = final.get("node_outputs") if isinstance(final, dict) else None
    outputs = StepOutputs()
    if isinstance(projected, dict) and projected.keys() <= {step.node_id for step in run.steps}:
        # Check the host's projected values as well as the original receipts.
        final = dict(final)
        outputs.extend(final.pop("node_outputs").values())
    elif rows is None:
        return final
    outputs.extend(rows or ())
    return {"final_output": final, "outputs": outputs}


def child_result_state(child: Any) -> str:
    """Classify the original child without confusing a known wait with an unknown effect."""
    from app.application.agent_orchestrator.plan_revision import replacement_effects_safe
    from app.application.agent_orchestrator.trace_payloads import _payload_status
    from app.domain.task_lifecycle.results import (
        execution_result_envelopes,
        execution_result_pending_state,
    )

    history = read_result_history(child)
    if history is None:
        return "unknown"
    superseded, _ = history
    outputs = _step_results(child, (
        step.output
        for step in child.steps
        if step.step_id not in superseded or not replacement_effects_safe(child, step)
    ))
    state = execution_result_pending_state(outputs) or _payload_status(
        {"agent_status": child.status, **outputs}
    )
    return child_execution_state(
        child, state, execution_result_envelopes(child.final_output, include_execution=True)
    )


def _native_child_run(run: Any) -> bool:
    """An empty repository bookkeeping map does not create a native run."""
    return run.metadata.get("runtime_type") == "xiaox" or bool(run.metadata.get("xiaox_runtime"))


def project_child_results(
    parent: Any,
    read_run: Callable[[str], Any],
    *,
    require_verified_completion: bool = False,
) -> dict[str, Any]:
    """Refresh only already bound children; missing or out-of-scope receipts stay unknown."""

    def resolve(child, contracted, children, run_id):
        contract = contracted_child_identity(parent, child) if contracted else None
        if contract is not None:
            snapshot = children.get(run_id)
            if not isinstance(snapshot, dict) or snapshot.get("contract_digest") != contract.digest:
                return None
        state = child_result_state(child)
        if state == "unknown" and read_result_history(child) is None:
            return None
        work = bool(child.steps or child.tool_calls or contracted)
        verified = False
        if state == "completed":
            if contracted:
                from app.application.agent_orchestrator.subtask_contracts import (
                    validate_run_contract_output,
                )

                validate_run_contract_output(child)
            if work and not _independently_verified_child(
                child, read_run, contracted=contracted, require_business_completion=False
            ):
                return None
            from app.application.agent_orchestrator.result_verification import (
                summarize_verification,
            )

            verified = (
                _native_child_run(child) and contracted
            ) or verification_supports_business_completion(summarize_verification(child))
        return state, contract, work, verified

    return project_children(
        parent, read_run, _child_result_scope, resolve, require_verified_completion, RECOVERABLE_ERRORS
    )


def _independently_verified_child(
    child: Any,
    read_run: Callable[[str], Any],
    *,
    contracted: bool,
    require_business_completion: bool = True,
    readback_failure: dict[str, Any] | None = None,
) -> bool:
    """Reject unverified children; optionally retain the fresh readback denial code."""
    if contracted and _native_child_run(child):
        from app.application.agent_orchestrator.subtask_contracts import (
            native_child_result_verified,
        )

        return bool(native_child_result_verified(child, read_run))
    from app.application.agent_orchestrator.clarification import control_verification_report
    from app.application.agent_orchestrator.plan_revision import effect_safe_completion_steps
    from app.application.agent_orchestrator.result_verification import (
        latest_step_call,
        summarize_verification,
        verified_effect_receipt,
        verified_step_output,
        verify_step_result,
    )
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial

    # Superseded failures stay on the ledger; unresolved effects still block completion.
    planned = effect_safe_completion_steps(child)
    if not planned or not summarize_verification(child)["accepted"]:
        return False
    revision = child.metadata.get("plan_revision") or {}
    replacement_writes = revision.get("business_operation_step_ids") or {}
    prior_reads = {
        dependency
        for step in planned
        if step.step_id in replacement_writes and verified_effect_receipt(child, step)
        for dependency in step.depends_on
    }
    outputs = {}
    for step in planned:
        if step.status == "skipped":
            continue
        if step.status != "completed":
            return False
        # Compare the original verified projection before a fresh readback adds
        # a new observation timestamp to the in-memory verification report.
        outputs[step.node_id] = verified_step_output(child, step)
        call = latest_step_call(child, step)
        if call is None:
            if not control_verification_report(child, step):
                return False
        else:
            observed = {
                **(child.metadata.get("runtime_context") or {}),
                **task_execution_context(child, step),
                "run_id": child.run_id,
                "step_id": step.step_id,
                "node_id": step.node_id,
            }
            # summarize_verification already checked the bound output digest,
            # call, scope and report. Reconfirm permission, not a volatile reading.
            contract = call.metadata.get("verification_contract") or {}
            snapshot = (
                contract.get("result_semantics") == "observation"
                and (call.metadata.get("verification") or {}).get("code")
                == "read_only_output_contract_checked"
                and "_credential_authorization" not in observed
            )
            if (
                contract.get("read_only") is True
                and (snapshot or (step.node_id in prior_reads and verified_effect_receipt(child, step)))
                and actor_tool_denial(step.tool_id, step.action, observed, step.params) is None
            ):
                continue
            checked = verify_step_result(run=child, step=step, call=call, context=observed)
            if not checked.get("accepted") and readback_failure is not None:
                readback_failure.update(checked)
            if not checked.get("accepted") or (
                require_business_completion
                and not verification_supports_business_completion(checked)
            ):
                return False
    if require_business_completion and not verification_supports_business_completion(
        summarize_verification(child)
    ):
        return False
    if not contracted:
        return True
    # A later summary cannot invent data or files outside those original calls.
    artifacts = [artifact.to_dict() for artifact in child.artifacts]
    if (
        child.final_output.get("node_outputs") != outputs
        or child.final_output.get("artifacts", []) != artifacts
    ):
        return False
    checked = artifact_check_keys(
        check for call in child.tool_calls
        for check in (call.metadata.get("verification") or {}).get("checks", [])
    )
    return all(
        (artifact["artifact_id"], (artifact.get("metadata") or {}).get("sha256")) in checked
        for artifact in artifacts if artifact.get("artifact_type") in {"file", "office_document"}
    )


def collect_result_manifest(root: Any, read_run: Callable[[str], Any]) -> dict[str, Any]:
    """Reduce original SQL descendants bottom-up, without executing or copying files.

    Child registration is the expected set; a missing, foreign, cyclic or changed
    source remains an explicit conflict. A successful parent never conceals it.
    The manifest is a derived index, not another result store or verifier.
    """
    return observe_result_manifest(root, read_run)(read_run)


def observe_result_manifest(
    root: Any, read_run: Callable[[str], Any]
) -> Callable[[Callable[[str], Any] | None], dict[str, Any]]:
    """Freeze observations before an independent current-source read."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
    from app.domain.task_lifecycle.results import ResultManifest

    # Native bindings also admit authorized personal runs with an empty tenant.
    # Compare that exact scope; business handoff helpers retain their tenant gate.
    scope = _result_scope(root, require_tenant=False)
    sources: dict[str, dict[str, Any]] = {}
    observed: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    parents: dict[str, str] = {root.run_id: ""}
    active: set[str] = set()
    stack = [(root, "", 0, False)]

    def conflict(code: str, *run_ids: str, **details: Any) -> None:
        conflicts.append({"code": code, "run_ids": sorted(set(run_ids)), **details})

    def registration(run):
        return (
            (run.metadata.get("runtime_context") or {}).get("parent_run_id"),
            run.metadata.get("child_results"),
            (run.metadata.get("xiaox_runtime") or {}).get("calls"),
        )

    while stack:
        run, parent_id, depth, exiting = stack.pop()
        identity = run.run_id
        if exiting:
            active.remove(identity)
            source = sources[identity]
            for call in (run.metadata.get("xiaox_runtime") or {}).get("calls", {}).values():
                child_id = str(call.get("child_run_id") or "")
                manifest = (call.get("receipt") or {}).get("result_manifest") or {}
                original = next(
                    (row for row in manifest.get("sources", []) if row.get("run_id") == child_id),
                    None,
                )
                if original is not None and original.get("subtree_sha256") != sources.get(
                    child_id, {}
                ).get("subtree_sha256"):
                    conflict("result_dependency_version_changed", identity, child_id)
            source["subtree_sha256"] = canonical_hash(
                {
                    **source,
                    "children": [
                        [child, sources.get(child, {}).get("subtree_sha256", "missing")]
                        for child in source["children"]
                    ],
                }
            )
            continue
        if identity in active or identity in sources:
            conflict("result_cycle_or_duplicate_parent", parent_id, identity)
            continue
        if depth > 128 or len(sources) >= 10000:
            conflict("result_collection_limit", parent_id, identity)
            continue
        context = run.metadata.get("runtime_context") or {}
        if (
            scope is None
            or _result_scope(run, require_tenant=False) != scope
            or (parent_id and context.get("parent_run_id") != parent_id)
        ):
            conflict("result_scope_mismatch", parent_id, identity)
            continue
        try:
            source = _result_source(run)
        except RECOVERABLE_ERRORS:
            conflict("result_source_unavailable", parent_id, identity)
            continue
        # Freeze just the facts compared on reread, before adding derived tree fields.
        observed[identity] = copy.deepcopy((source, registration(run)))
        source.update(children=[], subtree_sha256="")
        sources[identity] = source
        if (
            source["execution_status"] != "completed"
            or source["verification_status"] == "unverified"
        ):
            conflict(
                "result_not_settled",
                identity,
                execution_status=source["execution_status"],
                verification_status=source["verification_status"],
            )
        active.add(identity)
        stack.append((run, parent_id, depth, True))
        registrations = run.metadata.get("child_results") or {}
        native = run.metadata.get("xiaox_runtime") or {}
        native_calls = native.get("calls") or {} if isinstance(native, dict) else {}
        if not isinstance(registrations, dict) or not isinstance(native_calls, dict):
            conflict("result_registration_invalid", identity)
            continue
        expected = {str(key): None for key in registrations}
        versions: dict[str, str] = {}
        for call in native_calls.values():
            if not isinstance(call, dict) or not call.get("child_run_id"):
                conflict("result_child_unbound", identity)
                continue
            child_id = str(call["child_run_id"])
            if child_id in expected and expected[child_id] not in (None, call.get("child_task_id")):
                conflict("result_child_identity_conflict", identity, child_id)
            expected[child_id] = call.get("child_task_id")
            versions[child_id] = str((call.get("receipt") or {}).get("child_updated_at") or "")
        source["children"] = sorted(expected)
        for child_id in reversed(source["children"]):
            if child_id in parents and parents[child_id] != identity:
                conflict("result_cycle_or_duplicate_parent", identity, child_id)
                continue
            parents[child_id] = identity
            try:
                child = read_run(child_id)
            except RECOVERABLE_ERRORS:
                child = None
            if child is None or child.run_id != child_id:
                conflict("result_child_missing", identity, child_id)
                continue
            if (
                expected[child_id] is not None
                and (child.metadata.get("task_context") or {}).get("task_id") != expected[child_id]
            ):
                conflict("result_child_identity_conflict", identity, child_id)
                continue
            if child_id in versions and versions[child_id] != child.updated_at:
                conflict("result_dependency_version_changed", identity, child_id)
            stack.append((child, identity, depth + 1, False))

    def finish(read_current):
        # Re-read only original sources. Concurrent edits invalidate this observation;
        # an unchanged sibling keeps its own digest for later incremental review.
        for identity, previous in observed.items():
            if read_current is None:
                conflict("result_source_unavailable", identity)
                continue
            try:
                current = read_current(identity)
                if (
                    current is None
                    or _result_scope(current, require_tenant=False) != scope
                    or (_result_source(current), registration(current)) != previous
                ):
                    conflict("result_source_changed", identity)
            except RECOVERABLE_ERRORS:
                conflict("result_source_unavailable", identity)
        for uri, owners in artifact_conflict_owners(
            (identity, source["artifacts"]) for identity, source in sources.items()
        ).items():
            conflict("artifact_content_conflict", *owners, uri=uri)
        conflicts.sort(key=canonical_hash)
        complete, state, affected, preserved = manifest_outcome(sources, conflicts)
        body = {
            "protocol": "xcmax.result-manifest.v1",
            "root_run_id": root.run_id,
            "user_id": scope[0] if scope else "",
            "tenant_id": scope[1] if scope else "",
            "mod_id": scope[2] if scope else "",
            "state": state,
            "complete": complete,
            "sources": [sources[key] for key in sorted(sources)],
            "conflicts": conflicts,
            "affected_run_ids": affected,
            "preserved_run_ids": preserved,
        }
        return ResultManifest.model_validate({**body, "digest": canonical_hash(body)}).model_dump()

    return finish


def _result_source(run: Any) -> dict[str, Any]:
    """Bind every result version to original step/call/report/byte identities."""
    from app.application.agent_orchestrator.clarification import control_verification_report
    from app.application.agent_orchestrator.result_verification import (
        _active_step_calls,
        _verified_effect_for_call,
        _verified_output_for_call,
        summarize_verification,
    )
    from app.application.agent_orchestrator.tool_permission import redact
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    history = read_result_history(run)
    if history is None or (run.metadata.get("runtime_type") == "xiaox" and "xiaox_runtime" not in run.metadata):
        raise ValueError("invalid result history")
    _, calls = history
    steps = [(step, call) for step, call in _active_step_calls(run) if step.status != "skipped"]
    execution_steps = [(step, call) for step, call in steps if not control_verification_report(run, step)]
    summary = summarize_verification(run)
    # Share checks within this observation only. The manifest reread validates
    # fresh evidence again, even for a child with an unchanged timestamp.
    verified = {id(step) for step, call in steps if _verified_effect_for_call(run, step, call)}
    settled = (
        bool(steps)
        and summary["accepted"]
        and all(
            step.status == "completed"
            and call is not None
            and call.status == "completed"
            and (call.node_id, call.tool_id, call.action, call.params, call.output)
            == (step.node_id, step.tool_id, step.action, step.params, step.output)
            and (id(step) in verified or _verified_output_for_call(run, step, call).get("success") is True)
            for step, call in execution_steps
        )
    )
    execution_verified = settled and bool(execution_steps) and all(
        id(step) in verified for step, _ in execution_steps
    )
    independent = execution_verified and verification_supports_business_completion(summary)
    native = run.metadata.get("runtime_type") == "xiaox"
    native_calls = calls if native else {}
    if native:
        from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal
        from app.domain.task_lifecycle.agent_runtime_results import (
            classification_metadata,
            classify_runtime_result,
        )

        metadata = run.metadata["xiaox_runtime"]
        result = copy.deepcopy(run.final_output.get("xiaox_result") or {})
        settled = independent = bool(
            validate_runtime_goal(run) == metadata.get("goal_digest")
            and run.status == "completed"
            and classify_runtime_result(
                result,
                [{"call_id": identity, **call} for identity, call in native_calls.items()],
                classification_metadata(run),
                str(run.metadata.get("runtime_completion_mode") or "auto"),
                str(metadata.get("runtime_status") or result.get("runtime_status") or ""),
            )
            == "completed"
            and result.get("ok") is True
        )
    checked = artifact_proofs(summary.get("steps", []), run.run_id)
    references = []
    for artifact in run.artifacts:
        if artifact.artifact_type not in {"file", "office_document"}:
            continue
        digest = (artifact.metadata or {}).get("sha256")
        if (
            (artifact.artifact_id, digest) not in checked
            or artifact.uri != f"/api/agent/runs/{run.run_id}/artifacts/{artifact.artifact_id}"
        ):
            settled = independent = False
            continue
        references.append(
            {
                "run_id": run.run_id,
                "artifact_id": artifact.artifact_id,
                "uri": artifact.uri,
                "sha256": digest,
            }
        )
    generation = (run.metadata.get("xiaox_runtime") or {}).get(
        "generation", (run.metadata.get("task_context") or {}).get("attempt", 1)
    )
    if type(generation) is not int or generation < 0:
        raise ValueError("result generation is invalid")
    dependencies = artifact_dependencies(step.params for step, _ in steps)

    def encode(output):
        payload = redact(copy.deepcopy(output))
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        return payload, canonical_hash(output), canonical_hash(payload), len(encoded)

    # Bind only the first active step's last attempt, including a failed retry.
    active = {step.step_id: (call, id(step) in verified) for step, call in reversed(steps)}
    evidence = audit_evidence(run, active, settled, encode)
    execution_state = child_result_state(run)
    if (
        not native
        and run.status == "completed"
        and execution_verified
        and execution_state in {"pending", "accepted", "queued", "running", "processing"}
    ):
        from app.application.agent_orchestrator.trace_payloads import _payload_status

        # A pending execution receipt remains immutable after its original
        # readback settles the effect. Reuse that verifier's completion view;
        # the raw receipt and its hash above remain the source evidence.
        execution_state = _payload_status(
            {
                "agent_status": run.status,
                **_step_results(run, (
                    _verified_output_for_call(run, step, call) for step, call in steps
                )),
            }
        )
    if execution_state == "completed" and not settled:
        execution_state = (
            "blocked"
            if all(
                (call.metadata.get("verification_contract") or {}).get("read_only") is True
                for call in run.tool_calls
            )
            else "unknown"
        )
    return {
        "run_id": run.run_id,
        "parent_run_id": str(
            (run.metadata.get("runtime_context") or {}).get("parent_run_id") or ""
        ),
        "task_id": str((run.metadata.get("task_context") or {}).get("task_id") or run.run_id),
        "generation": generation,
        "version": run.updated_at,
        "execution_status": execution_state,
        "verification_status": "verified"
        if independent
        else "contract_checked"
        if settled
        else "unverified",
        "output_sha256": canonical_hash(run.final_output),
        "receipt_sha256": canonical_hash(
            {
                "steps": [step.to_dict() for step in run.steps],
                "calls": [call.to_dict() for call in run.tool_calls],
                "artifacts": [artifact.to_dict() for artifact in run.artifacts],
                **(
                    {
                        "native_calls": native_calls,
                        "goal": run.metadata.get("runtime_goal_contract"),
                        "review": run.metadata.get("runtime_goal_verification"),
                    }
                    if native
                    else {}
                ),
            }
        ),
        "call_ids": sorted({call.call_id for call in run.tool_calls} | set(native_calls)),
        "step_ids": sorted(step.step_id for step in run.steps),
        "dependencies": dependencies,
        "evidence": sorted(evidence, key=lambda row: row["call_id"]),
        "artifacts": sorted(references, key=lambda row: (row["uri"], row["artifact_id"])),
    }


def read_run_audit(run: Any, *, reader_tenant: str) -> dict[str, Any] | None:
    """Ordinary users cannot read another tenant's tool audit."""
    owner = str((run.metadata.get("runtime_context") or {}).get("tenant_id") or "")
    if not owner or str(reader_tenant) != owner:
        return None
    return {
        "run_id": run.run_id,
        "tenant_id": owner,
        "events": [event.to_dict() for event in run.events],
    }


def mutate_run_audit(run: Any, *, reader_tenant: str, message: str) -> bool:
    """Refuse writes to another tenant's audit log."""
    if read_run_audit(run, reader_tenant=reader_tenant) is None:
        return False
    run.add_event("audit.note", message, {"tenant_id": str(reader_tenant)})
    return True
