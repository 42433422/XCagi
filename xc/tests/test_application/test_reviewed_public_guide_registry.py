import time
from types import SimpleNamespace

from app.application.agent_tool_contracts import ToolLifecycleError
from app.application.agent_tool_lifecycle import (
    Actor,
    create_tool,
    invoke_tool,
    publish_tool,
    register_principal,
    reset_for_tests,
    revoke_permission,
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
        "run-synth", "call-synth", "step-synth", "10", "alice", "a" * 64
    )
    start = time.perf_counter()
    module._record_approved_public_guide_binding(
        a,
        tool_id=tool_id,
        version_id=version,
        evidence=evidence,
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
    assert module._record_approved_public_guide_binding(
        a,
        tool_id=tool_id,
        version_id=version,
        evidence=evidence,
        spec=spec,
        recipient_employee_id="support-role",
        verified_origin={
            "verified": True,
            "recipient_employee_id": "support-role",
            "origin_run_id": "origin-test",
            "correlation_id": "c" * 64,
            "query_sha256": "d" * 64,
        },
    )["already_recorded"]
    assert resolve()["action"] == "guide"
    print(
        "exact published owner/employee binding PASS; record+resolve ms",
        round((time.perf_counter() - start) * 1000, 3),
    )
    assert (
        resolve(peer) is None
        and resolve(other) is None
        and resolve(spec_=None) is None
        and resolve(version_="wrong") is None
    )
    print("peer tenant missing current spec and wrong version blocked PASS")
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
    print("D-origin role ACL reference projection/no fake child PASS")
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
    module._record_approved_public_guide_binding(
        a,
        tool_id=other_tool["id"],
        version_id=other_tool["current_version_id"],
        evidence=evidence,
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
    assert origin_ref() is None
    unpublish_tool(a, other_tool["id"])
    assert origin_ref() == resolve()
    print("two approved versions ambiguous -> no reference PASS")
    try:
        module._record_approved_public_guide_binding(
            emp,
            tool_id=tool_id,
            version_id=version,
            evidence=evidence,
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
        raise AssertionError("unauthorized admin accepted")
    except ToolLifecycleError:
        pass
    try:
        altered = module.ReviewedGuideEvidence(
            "other-run", "call-synth", "step-synth", "10", "alice", "b" * 64
        )
        module._record_approved_public_guide_binding(
            a,
            tool_id=tool_id,
            version_id=version,
            evidence=altered,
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
        raise AssertionError("conflicting evidence accepted")
    except ToolLifecycleError:
        pass
    print("nonadmin and conflicting repeat denied PASS")
    assert (
        invoke_tool(emp, tool_id, {"version_id": version, "arguments": {"query": "new fixture"}})[
            "error_code"
        ]
        == "tool_execution_unbound"
    )
    print("legacy unbound unchanged PASS")
    revoke_permission(a, published["grant_id"])
    assert resolve() is None and origin_ref() is None
    print("actual registry grant revoked -> no reference PASS")
    reset_for_tests()
