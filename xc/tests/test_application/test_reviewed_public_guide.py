import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace as Row

from app.application.employee_runtime.reviewed_public_guide import verified_public_guide_evidence


def result():
    rows = [{"text": "public synthetic text", "source_url": "https://example.invalid/manual"}]
    release = {"status": "verified_public_download_manifest", "version": "test"}
    digest = hashlib.sha256(
        json.dumps(
            {"sources": rows, "public_release": release},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return {
        "success": True,
        "data": {
            "scope": "public_product_guide",
            "sources": rows,
            "public_release": release,
            "evidence_sha256": digest,
            "read_only": True,
            "side_effects": [],
        },
    }


def make_run():
    call = Row(
        call_id="call-test",
        step_id="step-test",
        tool_id="support_public",
        action="guide",
        status="completed",
        error="",
        finished_at="synthetic-finish",
        params={"query": "synthetic"},
        output=result(),
    )
    step = Row(
        step_id="step-test",
        tool_id="support_public",
        action="guide",
        status="completed",
        idempotent=True,
        risk="low",
        error="",
    )
    return Row(
        run_id="run-test",
        user_id="alice",
        status="completed",
        metadata={"runtime_context": {"tenant_id": "tenant-a"}},
        tool_calls=[call],
        steps=[step],
    )


def verify(run, **kwargs):
    return verified_public_guide_evidence(
        run,
        **(
            {
                "call_id": "call-test",
                "actor_id": "alice",
                "tenant_id": "tenant-a",
                "requery_public_guide": lambda _: result(),
                "accepted_report_valid": lambda *args: True,
                "validate_public_guide": lambda *args: True,
            }
            | kwargs
        ),
    )


def test_projects_ids_not_guide_contents():
    result = verify(make_run())
    assert result and result.source_run_id == "run-test" and result.source_call_id == "call-test"
    assert "public synthetic text" not in repr(result)


def test_fail_closed_for_scope_and_unknown_evidence():
    original = make_run()
    assert verify(original, actor_id="bob") is None
    assert verify(original, tenant_id="tenant-b") is None
    assert verify(original, call_id="invented") is None
    for field, value in [
        ("status", "running"),
        ("error", "failure"),
        ("finished_at", ""),
        ("action", "other"),
    ]:
        run = deepcopy(original)
        setattr(run.tool_calls[0], field, value)
        assert verify(run) is None
    for field, value in [
        ("success", False),
        ("status", "unknown"),
        ("pending_approval", True),
        ("reconciliation_required", True),
    ]:
        run = deepcopy(original)
        run.tool_calls[0].output[field] = value
        assert verify(run) is None
    for field, value in [
        ("status", "failed"),
        ("risk", "high"),
        ("idempotent", False),
        ("error", "failure"),
    ]:
        run = deepcopy(original)
        setattr(run.steps[0], field, value)
        assert verify(run) is None
    run = deepcopy(original)
    run.status = "running"
    assert verify(run) is None
    run = deepcopy(original)
    run.steps = []
    assert verify(run) is None
    run = deepcopy(original)
    run.tool_calls *= 2
    assert verify(run) is None


def test_reopens_public_authority_and_rejects_result_mismatch():
    run = make_run()
    assert verify(run, requery_public_guide=lambda _: {"success": False}) is None
    assert verify(run, accepted_report_valid=lambda *args: False) is None
    assert verify(run, validate_public_guide=lambda *args: False) is None
    run.tool_calls[0].output["data"]["sources"][0]["text"] = "altered"
    assert verify(run) is None
    run = make_run()
    run.tool_calls[0].output["data"]["side_effects"] = ["write"]
    assert verify(run) is None
