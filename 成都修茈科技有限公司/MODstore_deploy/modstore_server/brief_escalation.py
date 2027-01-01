"""Release alerts stay on the original brief. No remote action or approval here."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

_OWNER = "deploy-release-officer"
_REVIEWER = "top-architect"
_PRE_EXECUTION = {
    "duplicate employee_id in subtask graph",
    "subtask dependencies contain a cycle or missing employee",
}


def _source(row):
    if row.source_kind != "daily_brief" or row.owner_employee_id != _OWNER:
        return None
    try:
        payload = json.loads(row.payload_json)
        if not isinstance(payload, dict):
            return None
        if payload.get("state") == "desktop_ota_followup":
            ref = f"desktop-ota:{payload['published']['sha']}:{payload['desktop_ota']['state']}"
        else:
            ref = f"nightly:{payload['ref']}:{payload['state']}"
    except (KeyError, TypeError, ValueError):
        return None
    original = f"daily_brief|{_OWNER}|{ref}|{row.task_brief}"
    if (
        ref != row.source_ref
        or row.fingerprint != hashlib.sha256(original.encode()).hexdigest()
    ):
        return None
    return dict(kind="brief", brief_id=row.id, source_ref=ref,
                owner_employee_id=_OWNER, fingerprint=row.fingerprint)


def _handoff(source, reconcile):
    return dict(
        task_id=f"brief-{source['brief_id']}-{_REVIEWER}",
        employee_id=_REVIEWER, status="awaiting_host",
        management_endpoint="/api/agent/tasks", requires_approval=True,
        requires_reconciliation=reconcile, source_record=source,
    )


def read_handoff(row):
    """Return the canonical management request only for an unclaimed original."""
    if row is None or row.status != "awaiting_host" or row.dispatched_run_id:
        return None
    source = _source(row)
    if not source:
        return None
    try:
        result = json.loads(row.dispatched_result_json)
        handoff = result["management_handoff"]
        expected = _handoff(source, not _preflight(result))
        if result.get("ok") is False and json.dumps(
            handoff, sort_keys=True
        ) == json.dumps(expected, sort_keys=True):
            return expected
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return None


def _preflight(result):
    return (
        result.get("ok") is False
        and result.get("results") == []
        and result.get("handoff_chain") == []
        and result.get("phase") == "planning"
        and not result.get("run_id")
    )


def unchanged(db, model, row):
    """Bind both dispatch and host updates to the complete original snapshot."""
    fields = ("id", "status", "fingerprint", "dispatched_at", "dispatched_run_id",
              "owner_employee_id", "source_kind", "payload_json", "source_ref",
              "task_brief", "error", "completed_at", "dispatched_result_json")
    return db.query(model).filter_by(**{key: getattr(row, key) for key in fields})


def claim(db, model, row, now):
    if row.status != "pending" or row.dispatched_run_id or row.dispatched_at or row.dispatched_result_json:
        return False
    return unchanged(db, model, row).update(
        {"status": "running", "dispatched_at": now}, synchronize_session=False
    ) == 1


def finish(db, model, row, result, *, recovery=False):
    """CAS the pre-dispatch snapshot, never a freshly reloaded human takeover."""
    if row.status != ("failed" if recovery else "running") or row.dispatched_run_id:
        return False
    ok = result.get("ok") is True
    state = "done" if ok else "failed"
    error = str(result.get("error") or "")[:2000]
    if not ok and not error:
        error = "subtask execution failed"
    # A handler or model output must never supply a management request.
    stored = dict(result)
    stored.pop("management_handoff", None)
    encoded = json.dumps(stored, ensure_ascii=False)
    if len(encoded) > 116000:
        stored = {
            "ok": ok,
            "error": error,
            "result_truncated": True,
            "result_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
        }
    source = _source(row)
    if source and not ok:
        state = "awaiting_host"
        stored["management_handoff"] = _handoff(source, not _preflight(stored))
        stored["escalated_at"] = datetime.now(timezone.utc).isoformat()
        if recovery:
            stored["previous_completed_at"] = (
                row.completed_at.isoformat() if row.completed_at else None
            )
    values = dict(status=state, error=error, dispatched_result_json=json.dumps(stored, ensure_ascii=False),
                  completed_at=None if state == "awaiting_host" else datetime.now(timezone.utc))
    return unchanged(db, model, row).update(values, synchronize_session=False) == 1


def recover_rejected_brief(session, PendingBriefTask, task_id):
    """Explicitly reconcile one legacy preflight refusal. Caller owns commit."""
    row = session.get(PendingBriefTask, task_id)
    if not row or row.status != "failed" or row.error not in _PRE_EXECUTION or not _source(row):
        return False
    try:
        original = json.loads(row.dispatched_result_json)
    except (ValueError, TypeError):
        return False
    expected = dict(ok=False, error=row.error, results=[], handoff_chain=[])
    if original != expected or original["ok"] is not False:
        return False
    return finish(session, PendingBriefTask, row, dict(original, phase="planning"), recovery=True)
