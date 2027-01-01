"""Internal, fail-closed evidence gate for a reviewed public-guide skill.

No registration, permission grant or external action is performed here. Callers
must use the persisted run repository and live authorized registry (not model
arguments) and the ordinary lifecycle approval and dispatch paths.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class ReviewedGuideEvidence:
    source_run_id: str
    source_call_id: str
    source_step_id: str
    tenant_id: str
    actor_id: str
    evidence_sha256: str
    query_sha256: str
    tool_id: str = "support_public"
    action: str = "guide"


def verified_public_guide_evidence(
    run,
    *,
    call_id: str,
    actor_id: str,
    tenant_id: str,
    requery_public_guide,
    accepted_report_valid,
    validate_public_guide,
):
    """Project evidence identifiers only from a caller's authorized persisted run.

    This checks eligibility, not permission to publish or execute a skill.
    Absence of explicit successful verification is not success.
    """
    if not actor_id or not tenant_id or not call_id or run is None:
        return None
    if str(run.user_id) != actor_id or run.status != "completed" or not run.run_id:
        return None
    context = run.metadata.get("runtime_context") or {}
    if str(context.get("tenant_id") or "") != tenant_id:
        return None
    calls = [call for call in run.tool_calls if call.call_id == call_id]
    if len(calls) != 1:
        return None
    call = calls[0]
    if (call.tool_id, call.action) != ("support_public", "guide") or call.status != "completed":
        return None
    if call.error or not call.finished_at:
        return None
    steps = [step for step in run.steps if step.step_id == call.step_id]
    if len(steps) != 1:
        return None
    step = steps[0]
    if (step.tool_id, step.action) != (call.tool_id, call.action) or step.status != "completed":
        return None
    if not step.idempotent or step.risk != "low" or step.error:
        return None
    if not accepted_report_valid(run, step, call):
        return None
    result = call.output
    original = _public_guide_evidence(result)
    if original is None or not validate_public_guide(call.params, result["data"]):
        return None
    # The caller supplies the fixed trusted public-guide implementation,
    # not a model-provided callback. Query remains ephemeral to this check.
    try:
        current = _public_guide_evidence(requery_public_guide(call.params))
    except (ValueError, TypeError, OSError):
        return None
    if current is None or current != original:
        return None
    from app.application.support_employee_origin import _canonical

    return ReviewedGuideEvidence(
        run.run_id,
        call.call_id,
        step.step_id,
        tenant_id,
        actor_id,
        original,
        _canonical(call.params["query"]),
    )


def _public_guide_evidence(result):
    if not isinstance(result, dict) or result.get("success") is not True:
        return None
    if (
        result.get("reconciliation_required")
        or result.get("pending_approval")
        or result.get("status") == "unknown"
    ):
        return None
    data = result.get("data")
    if (
        not isinstance(data, dict)
        or data.get("scope") != "public_product_guide"
        or data.get("read_only") is not True
        or data.get("side_effects") != []
    ):
        return None
    rows = data.get("sources")
    if (
        not isinstance(rows, list)
        or not rows
        or any(
            not isinstance(row, dict)
            or set(row) != {"text", "source_url"}
            or not all(isinstance(v, str) and v for v in row.values())
            for row in rows
        )
    ):
        return None
    release = data.get("public_release")
    if (
        not isinstance(release, dict)
        or release.get("status") != "verified_public_download_manifest"
    ):
        return None
    digest = hashlib.sha256(
        json.dumps(
            {"sources": rows, "public_release": release},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return digest if digest == data.get("evidence_sha256") else None


def read_verified_public_guide_source(
    context, *, source_run_id: str, source_call_id: str, requery_public_guide
):
    """Host-only adapter: use actual current auth, SQL and static guide reader.

    The caller must already have authorized access to the specified source run.
    The requery callback must be supplied by the trusted registered executor;
    this adapter never contacts public services directly.
    No endpoint or model argument is introduced by this adapter.
    """
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid
    from app.application.agent_orchestrator.run_repository import (
        get_agent_run_repository,
        get_agent_run_repository_status,
    )
    from app.application.capability_catalog import authorized_tool_specs
    from app.application.support_public_guide import valid_public_guide
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    actor = _bound_actor(context)
    tenant = str(context.get("tenant_id") or "")
    if not tenant or not actor.id:
        return None
    if ("support_public", "guide") not in authorized_tool_specs(context):
        return None
    repository = get_agent_run_repository()
    if get_agent_run_repository_status().get("durable") is not True:
        return None
    result = verified_public_guide_evidence(
        repository.get(source_run_id),
        call_id=source_call_id,
        actor_id=str(actor.id),
        tenant_id=tenant,
        requery_public_guide=requery_public_guide,
        accepted_report_valid=_accepted_report_valid,
        validate_public_guide=valid_public_guide,
    )
    # Do not publish or return even the evidence pointer after a revoke.
    if result is None or str(_bound_actor(context).id) != str(actor.id):
        return None
    if ("support_public", "guide") not in authorized_tool_specs(context):
        return None
    return result


_BIND_EVENT = "reviewed_public_guide_binding"


def _contract_digest(spec):
    """Only the explicitly authorized fixed read capability is eligible."""
    if (
        (spec.tool_id, spec.action) != ("support_public", "guide")
        or spec.read_only is not True
        or spec.idempotent is not True
        or spec.risk != "low"
    ):
        return None
    from app.application.agent_tool_contracts import validate_input_schema

    schema = validate_input_schema(spec.input_schema)
    identity = {
        "tool_id": spec.tool_id,
        "action": spec.action,
        "version": spec.version,
        "permission": spec.permission,
        "input_schema": schema,
    }
    return hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _current_grant(conn, employee, tool_id, version_id, spec):
    """Check the recipient inside the same registry snapshot as the review event."""
    from app.application.agent_tool_contracts import ToolLifecycleError, validate_input_schema
    from app.application.agent_tool_lifecycle import _assert_invoke
    from app.application.agent_tool_registry_store import _tool_row, _version_row

    row = _tool_row(conn, employee, tool_id)
    version = _version_row(conn, tool_id, version_id)
    _assert_invoke(conn, employee, row, version)
    grants = conn.execute(
        """SELECT id FROM permissions WHERE tenant_id=? AND tool_id=?
           AND subject_type='employee' AND subject_id=? AND effect='grant'
           AND revoked_at IS NULL LIMIT 2""",
        (employee.tenant_id, tool_id, employee.employee_id),
    ).fetchall()
    if (
        len(grants) != 1
        or row["scope"] != "employee"
        or row["employee_id"] != employee.employee_id
        or row["current_version_id"] != version_id
        or version["tenant_id"] != employee.tenant_id
        or json.loads(version["schema_json"]) != validate_input_schema(spec.input_schema)
    ):
        raise ToolLifecycleError("review_contract_mismatch", "原岗位、版本或参数契约不匹配", 409)
    return grants[0]["id"]


def _record_approved_public_guide_binding(
    actor,
    *,
    tool_id: str,
    version_id: str,
    evidence: ReviewedGuideEvidence,
    spec,
    recipient_employee_id: str,
    verified_origin: dict,
):
    """PRIVATE persistence primitive, only after original explicit approval.

    Gets the already verified evidence and recipient from a trusted host, never request JSON. Does
    NOT create tools, grant permissions or publish versions. Those remain the
    original lifecycle operations. A new version requires a distinct review.
    """
    from app.application.agent_tool_contracts import Actor, ToolLifecycleError
    from app.application.agent_tool_registry_store import _audit, _connect, _tx

    if (
        actor.role != "admin"
        or str(actor.tenant_id) != evidence.tenant_id
        or str(actor.actor_id) != evidence.actor_id
    ):
        raise ToolLifecycleError("review_binding_denied", "未授权的只读技能绑定", 403)
    if (
        verified_origin.get("verified") is not True
        or not recipient_employee_id
        or verified_origin.get("recipient_employee_id") != recipient_employee_id
        or verified_origin.get("query_sha256") != evidence.query_sha256
        or not all(
            isinstance(verified_origin.get(k), str) and verified_origin[k]
            for k in ("origin_run_id", "correlation_id", "query_sha256")
        )
    ):
        raise ToolLifecycleError("review_origin_missing", "缺少原岗位求助证据", 409)
    digest = _contract_digest(spec)
    if digest is None:
        raise ToolLifecycleError("review_contract_mismatch", "原只读能力契约不匹配", 409)
    conn = _connect()
    try:
        with _tx(conn):
            recipient = Actor(actor.actor_id, "employee", recipient_employee_id, actor.tenant_id)
            grant_id = _current_grant(conn, recipient, tool_id, version_id, spec)
            detail = {
                "version_id": version_id,
                "employee_id": recipient_employee_id,
                "grant_id": grant_id,
                "source_run_id": evidence.source_run_id,
                "source_call_id": evidence.source_call_id,
                "source_step_id": evidence.source_step_id,
                "evidence_sha256": evidence.evidence_sha256,
                "contract_digest": digest,
                "origin_run_id": verified_origin["origin_run_id"],
                "correlation_id": verified_origin["correlation_id"],
                "query_sha256": verified_origin["query_sha256"],
            }
            prior = conn.execute(
                "SELECT detail_json FROM events WHERE tenant_id=? AND tool_id=? AND kind=? ORDER BY id DESC",
                (actor.tenant_id, tool_id, _BIND_EVENT),
            )
            for event in prior:
                saved = json.loads(event["detail_json"])
                if saved.get("version_id") == version_id and saved.get("grant_id") == grant_id:
                    if saved == detail:
                        return {"kind": _BIND_EVENT, "detail": detail, "already_recorded": True}
                    raise ToolLifecycleError(
                        "review_binding_conflict", "该版本已绑定其他审核证据", 409
                    )
            return _audit(conn, actor, _BIND_EVENT, tool_id, detail)
    finally:
        conn.close()


def resolve_approved_public_guide_binding(
    actor, *, tool_id: str, version_id: str, current_authorized_spec
):
    """Return an original action reference, never a fabricated invocation.

    Caller is the original authorized employee discovery/dispatch context. The
    real executor must check its current scope again at invocation. No stored
    arguments, customer data or direct dispatch are returned by this function.
    """
    from app.application.agent_tool_contracts import ToolLifecycleError
    from app.application.agent_tool_registry_store import _connect

    if actor.role != "employee" or not actor.employee_id or current_authorized_spec is None:
        return None
    digest = _contract_digest(current_authorized_spec)
    if digest is None:
        return None
    conn = _connect()
    try:
        conn.execute("BEGIN")
        grant_id = _current_grant(conn, actor, tool_id, version_id, current_authorized_spec)
        events = conn.execute(
            "SELECT id, detail_json FROM events WHERE tenant_id=? AND tool_id=? AND kind=? AND actor_role='admin' ORDER BY id DESC",
            (actor.tenant_id, tool_id, _BIND_EVENT),
        )
        for event in events:
            detail = json.loads(event["detail_json"])
            if (
                detail.get("version_id") == version_id
                and detail.get("grant_id") == grant_id
                and detail.get("employee_id") == actor.employee_id
                and detail.get("contract_digest") == digest
            ):
                return {
                    "tool_id": "support_public",
                    "action": "guide",
                    "reviewed_tool_id": tool_id,
                    "review_event_id": event["id"],
                    "version_id": version_id,
                    "contract_digest": digest,
                }
        return None
    except ToolLifecycleError:
        return None
    finally:
        conn.close()


def approve_public_guide_for_original_employee(
    context,
    *,
    actor,
    tool_id: str,
    version_id: str,
    parent_run_id: str,
    source_run_id: str,
    source_call_id: str,
    requery_public_guide,
):
    """Host-only continuation of an ordinary explicit administrator approval.

    Derive the original recipient by rereading D's durable handoff receipt,
    and link it to A's independently accepted guide child under the same host
    event. Never accept a recipient or completed receipt from request JSON.
    """
    from app.application.agent_orchestrator.run_repository import (
        get_agent_run_repository,
        get_agent_run_repository_status,
    )
    from app.application.capability_catalog import authorized_tool_specs
    from app.application.support_employee_origin import read_verified_support_origin
    from app.application.support_runtime_help import verified_public_guide_receipt
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    current = _bound_actor(context)
    if (
        current.role != "admin"
        or actor.role != "admin"
        or str(current.id) != str(actor.actor_id)
        or str(context.get("tenant_id") or "") != str(actor.tenant_id)
    ):
        return None
    evidence = read_verified_public_guide_source(
        context,
        source_run_id=source_run_id,
        source_call_id=source_call_id,
        requery_public_guide=requery_public_guide,
    )
    if evidence is None:
        return None
    repo = get_agent_run_repository()
    if get_agent_run_repository_status().get("durable") is not True:
        return None
    parent = repo.get(parent_run_id)
    if parent is None or parent.status != "completed" or str(parent.user_id) != evidence.actor_id:
        return None
    parent_context = parent.metadata.get("runtime_context") or {}
    inputs = parent.metadata.get("_xiaox_input_data") or {}
    origin_id, correlation_id, query = (
        inputs.get("origin_run_id"),
        inputs.get("correlation_id"),
        inputs.get("公开问题"),
    )
    if (
        not all(isinstance(value, str) and value for value in (origin_id, correlation_id, query))
        or parent_context.get("turn_id") != f"wechat-support-{correlation_id}"
    ):
        return None
    actual = verified_public_guide_receipt(
        parent,
        XiaoxBindingStore(repo).receipt_snapshot(parent_run_id),
        owner=evidence.actor_id,
        tenant=evidence.tenant_id,
        turn_id=parent_context["turn_id"],
    )
    if (
        not actual
        or actual.get("child_run_id") != evidence.source_run_id
        or actual.get("call_id") != evidence.source_call_id
        or actual["data"].get("evidence_sha256") != evidence.evidence_sha256
    ):
        return None
    origin = read_verified_support_origin(
        context, origin_run_id=origin_id, correlation_id=correlation_id, query=query
    )
    if (
        not isinstance(origin, dict)
        or origin.get("verified") is not True
        or (str(origin.get("owner") or ""), str(origin.get("tenant") or ""))
        != (evidence.actor_id, evidence.tenant_id)
        or origin.get("correlation_id") != correlation_id
        or origin.get("origin_run_id") != origin_id
        or not origin.get("recipient_employee_id")
    ):
        return None
    specs = authorized_tool_specs(context)
    spec = specs.get(("support_public", "guide"))
    if spec is None or str(_bound_actor(context).id) != str(current.id):
        return None
    return _record_approved_public_guide_binding(
        actor,
        tool_id=tool_id,
        version_id=version_id,
        evidence=evidence,
        spec=spec,
        recipient_employee_id=origin["recipient_employee_id"],
        verified_origin=origin,
    )


def execute_approved_public_guide(context, *, actor, tool_id: str, version_id: str):
    """Internal current-employee path: only one already admitted static read.

    The original run executor persists the returned raw tool result and runs
    its normal canonical verification. A reference does not mark a task done.
    """
    from app.application.agent_orchestrator.run_audit_scope import (
        bound_child_run_ids,
        contracted_child_identity,
    )
    from app.application.agent_orchestrator.run_repository import (
        get_agent_run_repository,
        get_agent_run_repository_status,
    )
    from app.application.capability_catalog import authorized_tool_specs
    from app.application.tools.registered_capabilities import execute_registered_capability
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    current = _bound_actor(context)
    if (
        str(current.id) != str(actor.actor_id)
        or actor.role != "employee"
        or str(context.get("tenant_id") or "") != str(actor.tenant_id)
    ):
        return None
    repo = get_agent_run_repository()
    if (
        get_agent_run_repository_status().get("durable") is not True
        or not context.get("run_id")
        or not context.get("parent_run_id")
    ):
        return None
    run = repo.get(context["run_id"])
    parent = repo.get(context["parent_run_id"])
    if (
        run is None
        or parent is None
        or run.status != "running"
        or run.run_id not in bound_child_run_ids(parent)
    ):
        return None
    persisted = run.metadata.get("runtime_context") or {}
    if persisted.get("_actor_authorization") != context.get("_actor_authorization"):
        return None
    try:
        contract = contracted_child_identity(parent, run)
    except (TypeError, ValueError, KeyError):
        return None
    if (str(contract.owner_id), str(contract.tenant_id), contract.employee_id) != (
        str(current.id),
        str(actor.tenant_id),
        actor.employee_id,
    ):
        return None
    steps = [step for step in run.steps if step.step_id == context.get("step_id")]
    calls = [call for call in run.tool_calls if call.call_id == context.get("call_id")]
    if len(steps) != 1 or len(calls) != 1:
        return None
    step, call = steps[0], calls[0]
    if (
        (step.tool_id, step.action, call.tool_id, call.action)
        != ("support_public", "guide", "support_public", "guide")
        or call.step_id != step.step_id
        or call.status != "running"
        or step.params != call.params
    ):
        return None
    spec = authorized_tool_specs(context).get(("support_public", "guide"))
    ref = resolve_approved_public_guide_binding(
        actor, tool_id=tool_id, version_id=version_id, current_authorized_spec=spec
    )
    if ref is None or call.metadata.get("reviewed_skill") != ref:
        # The version must already be recorded by the real dispatch admission;
        # this helper must not stamp a historical/other call retroactively.
        return None
    return execute_registered_capability(
        {"tool_id": "support_public", "action": "guide", "params": dict(call.params)},
        runtime_context=context,
    )


def discover_reviewed_public_guide_bindings(context, *, actor):
    """Project authorized reviewed references into the current employee view.

    The ordinary registry definition remains non-executable. This does not
    expose a second tool dispatcher, grant, or automatic invocation.
    """
    from app.application.agent_orchestrator.run_audit_scope import (
        bound_child_run_ids,
        contracted_child_identity,
    )
    from app.application.agent_orchestrator.run_repository import (
        get_agent_run_repository,
        get_agent_run_repository_status,
    )
    from app.application.agent_tool_lifecycle import discovery
    from app.application.capability_catalog import authorized_tool_specs
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    current = _bound_actor(context)
    if (
        actor.role != "employee"
        or str(current.id) != str(actor.actor_id)
        or str(context.get("tenant_id") or "") != str(actor.tenant_id)
        or str(context.get("employee_id") or "") != actor.employee_id
    ):
        return []
    if not context.get("run_id") or not context.get("parent_run_id"):
        return []
    repo = get_agent_run_repository()
    if get_agent_run_repository_status().get("durable") is not True:
        return []
    run = repo.get(context["run_id"])
    parent = repo.get(context["parent_run_id"])
    if (
        run is None
        or parent is None
        or run.status != "running"
        or run.run_id not in bound_child_run_ids(parent)
        or (run.metadata.get("runtime_context") or {}).get("_actor_authorization")
        != context.get("_actor_authorization")
    ):
        return []
    try:
        contract = contracted_child_identity(parent, run)
    except (TypeError, ValueError, KeyError):
        return []
    if (str(contract.owner_id), str(contract.tenant_id), contract.employee_id) != (
        str(current.id),
        str(actor.tenant_id),
        actor.employee_id,
    ):
        return []
    spec = authorized_tool_specs(context).get(("support_public", "guide"))
    if spec is None:
        return []
    refs = []
    for definition in discovery(actor).get("tools", []):
        if not definition.get("tool_id") or not definition.get("version_id"):
            continue
        ref = resolve_approved_public_guide_binding(
            actor,
            tool_id=definition["tool_id"],
            version_id=definition["version_id"],
            current_authorized_spec=spec,
        )
        if ref is not None:
            refs.append(ref)
    return refs


def _refs_for_verified_current_origin(origin, *, current_owner: str, current_tenant: str, spec):
    """Only project a role attested by D; do not create a principal or grant."""
    from app.application.agent_tool_contracts import Actor, ToolLifecycleError
    from app.application.agent_tool_lifecycle import discovery

    if (
        not isinstance(origin, dict)
        or origin.get("admitted") is not True
        or origin.get("state") != "running"
        or spec is None
        or (str(origin.get("owner") or ""), str(origin.get("tenant") or ""))
        != (current_owner, current_tenant)
        or not current_tenant.isdecimal()
        or int(current_tenant) <= 0
        or not isinstance(origin.get("recipient_employee_id"), str)
        or not origin["recipient_employee_id"]
    ):
        return None
    # Solely a read-only ACL projection, representing the server-attested role.
    # The normal static executor is still bound to current host auth and gate.
    principal = Actor(
        current_owner, "employee", origin["recipient_employee_id"], int(current_tenant)
    )
    refs = []
    try:
        for definition in discovery(principal).get("tools", []):
            if not definition.get("tool_id") or not definition.get("version_id"):
                continue
            ref = resolve_approved_public_guide_binding(
                principal,
                tool_id=definition["tool_id"],
                version_id=definition["version_id"],
                current_authorized_spec=spec,
            )
            if ref is not None:
                refs.append(ref)
                if len(refs) > 1:
                    return None
    except ToolLifecycleError:
        return None
    return refs[0] if len(refs) == 1 else None


def resolve_current_origin_reviewed_guide(
    context, *, origin_run_id: str, correlation_id: str, query: str
):
    """Read-only projection for a newly admitted real D callback, not a child.

    No model-supplied role, fake EmployeeRun, approval or execution. The caller
    must repeat this check in the original static public-guide action gate.
    """
    from app.application.capability_catalog import authorized_tool_specs
    from app.application.support_employee_origin import read_current_support_origin
    from app.infrastructure.auth.agent_mod_scope import _bound_actor

    current = _bound_actor(context)
    tenant = str(context.get("tenant_id") or "")
    origin = read_current_support_origin(
        context, origin_run_id=origin_run_id, correlation_id=correlation_id, query=query
    )
    if (
        not isinstance(origin, dict)
        or origin.get("origin_run_id") != origin_run_id
        or origin.get("correlation_id") != correlation_id
    ):
        return None
    # Only the original static registered action is eligible, subject to
    # current normal host authorization and the published employee scope.
    spec = authorized_tool_specs(context).get(("support_public", "guide"))
    ref = _refs_for_verified_current_origin(
        origin, current_owner=str(current.id), current_tenant=tenant, spec=spec
    )
    if ref is None or str(_bound_actor(context).id) != str(current.id):
        return None
    if (
        read_current_support_origin(
            context, origin_run_id=origin_run_id, correlation_id=correlation_id, query=query
        )
        != origin
    ):
        return None
    return ref
