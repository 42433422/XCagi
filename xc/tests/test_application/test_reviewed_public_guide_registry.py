from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.application.agent_tool_contracts import ToolLifecycleError
from app.application.agent_tool_lifecycle import (
    Actor,
    create_tool,
    invoke_tool,
    publish_tool,
    register_principal,
    reset_for_tests,
    revoke_permission,
    set_permission,
    unpublish_tool,
)
from app.application.employee_runtime import reviewed_public_guide as module

schema = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}
a = Actor("alice", "admin", None, 10)
emp = Actor("member", "employee", "support-role", 10)
peer = Actor("peer", "employee", "peer-role", 10)
other = Actor("other", "employee", "support-role", 20)
spec = SimpleNamespace(
    tool_id="support_public",
    action="guide",
    read_only=True,
    idempotent=True,
    risk="low",
    version="2",
    permission="synthetic.read",
    input_schema=schema,
)


def test_existing_registry_authority(tmp_path):
    d = str(tmp_path)
    reset_for_tests(f"{d}/test.sqlite3")
    register_principal(a, {"principal_id": "support-role", "role": "employee"})
    register_principal(a, {"principal_id": "peer-role", "role": "employee"})
    tool = create_tool(
        a,
        {
            "tool_key": "test_public_guide",
            "name": "test",
            "description": "synthetic read",
            "input_schema": schema,
        },
    )
    tool_id = tool["id"]
    version = tool["current_version_id"]
    published = publish_tool(a, tool_id, {"scope": "employee", "employee_id": "support-role"})

    def resolve(actor=emp, spec_=spec, version_=version):
        return module.resolve_approved_public_guide_binding(
            actor, tool_id=tool_id, version_id=version_, current_authorized_spec=spec_
        )

    assert resolve() is None
    # These synthetic identifiers stand for the upstream verified SQL evidence;
    # the pure source verification tests separately exercise its fail-closed gate.
    evidence = module.ReviewedGuideEvidence(
        "run-synth", "call-synth", "step-synth", "10", "alice", "a" * 64, "d" * 64
    )

    def approve(target=tool, reviewer=a, source=evidence):
        return module._record_approved_public_guide_binding(
            reviewer,
            tool_id=target["id"],
            version_id=target["current_version_id"],
            evidence=source,
            spec=spec,
            recipient_employee_id="support-role",
            verified_origin={
                "verified": True,
                "recipient_employee_id": "support-role",
                "origin_run_id": "origin-test",
                "correlation_id": "c" * 64,
                "query_sha256": "d" * 64,
            },
        )

    with pytest.raises(ToolLifecycleError) as mismatch:
        approve(source=replace(evidence, query_sha256="f" * 64))
    assert mismatch.value.code == "review_origin_missing"
    assert resolve() is None
    approve()
    assert approve()["already_recorded"]
    first = resolve()
    assert first["action"] == "guide"
    assert (
        resolve(peer) is None
        and resolve(other) is None
        and resolve(spec_=None) is None
        and resolve(version_="wrong") is None
    )
    origin = {
        "admitted": True,
        "state": "running",
        "owner": "alice",
        "tenant": "10",
        "recipient_employee_id": "support-role",
    }

    def origin_ref(row=origin, spec_=spec):
        return module._refs_for_verified_current_origin(
            row, current_owner="alice", current_tenant="10", spec=spec_
        )

    assert origin_ref() == resolve()
    assert origin_ref({**origin, "recipient_employee_id": "peer-role"}) is None
    assert origin_ref({**origin, "tenant": "20"}) is None
    assert origin_ref({**origin, "owner": "other"}) is None
    assert origin_ref({**origin, "admitted": False}) is None
    assert origin_ref({**origin, "state": "completed"}) is None
    assert origin_ref(spec_=None) is None
    other_tool = create_tool(
        a,
        {
            "tool_key": "test_second_guide",
            "name": "second",
            "description": "synthetic read",
            "input_schema": schema,
        },
    )
    publish_tool(a, other_tool["id"], {"scope": "employee", "employee_id": "support-role"})
    deny = set_permission(
        a,
        {
            "tool_id": other_tool["id"],
            "subject_type": "role",
            "subject_id": "employee",
            "effect": "deny",
        },
    )
    with pytest.raises(ToolLifecycleError) as denied:
        approve(other_tool)
    assert denied.value.code == "invoke_denied"
    revoke_permission(a, deny["permission_id"])
    approve(other_tool)
    assert origin_ref() is None
    unpublish_tool(a, other_tool["id"])
    assert origin_ref() == resolve()
    with pytest.raises(ToolLifecycleError):
        approve(reviewer=emp)
    with pytest.raises(ToolLifecycleError):
        approve(source=replace(evidence, source_run_id="other-run"))
    assert (
        invoke_tool(emp, tool_id, {"version_id": version, "arguments": {"query": "new fixture"}})[
            "error_code"
        ]
        == "tool_execution_unbound"
    )
    revoke_permission(a, published["grant_id"])
    assert resolve() is None and origin_ref() is None
    with pytest.raises(ToolLifecycleError) as revoked:
        approve()
    assert revoked.value.code == "invoke_forbidden"
    grant = set_permission(
        a,
        {
            "tool_id": tool_id,
            "subject_type": "employee",
            "subject_id": emp.employee_id,
            "effect": "grant",
        },
    )
    assert resolve() is None and origin_ref() is None
    approve()
    assert approve()["detail"]["grant_id"] == grant["permission_id"]
    assert resolve() == origin_ref() and resolve() != first
    unpublish_tool(a, tool_id)
    publish_tool(a, tool_id, {"scope": "employee", "employee_id": emp.employee_id})
    assert resolve() is None
    reset_for_tests()
