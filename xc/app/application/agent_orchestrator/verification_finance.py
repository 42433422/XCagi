"""Verify original finance transaction mutations in the tenant ledger."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from app.application.agent_orchestrator.run_models import AgentStep, ToolCall
from app.application.agent_orchestrator.verification_readback import _report
from app.db.models import FinancialTransaction
from app.utils.operational_errors import RECOVERABLE_ERRORS

FINANCE_ACTIONS = frozenset({"create_transaction", "update_transaction", "delete_transaction"})
_SOURCE = "finance_sql"


@contextmanager
def _finance_record(context, txn_id):
    from app.application.agent_orchestrator.verification_transactions import (
        _order,
        _transaction_read_scope,
    )

    with _transaction_read_scope(context, {"tool.finance.ledger_query"}, _SOURCE) as (db, tenant):
        yield _order(db, tenant, txn_id, FinancialTransaction), tenant


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdecimal():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def capture_finance_deletion_baseline(step: AgentStep, context: dict[str, Any]) -> dict[str, Any]:
    """Freeze original tenant visibility before the host dispatches a deletion."""
    txn_id = _positive_int(step.params.get("transaction_id"))
    if txn_id is None:
        return {"status": "unavailable", "code": "result_finance_identity_missing"}
    try:
        with _finance_record(context, txn_id) as (row, tenant):
            if row is None:
                return {"status": "unavailable", "code": "result_finance_record_unavailable"}
            return {
                "status": "observed",
                "source": _SOURCE,
                "tenant_id": str(tenant),
                "transaction_id": row.id,
            }
    except (KeyError, ValueError, TypeError, PermissionError) + RECOVERABLE_ERRORS:
        return {"status": "unavailable", "code": "result_finance_baseline_unavailable"}


def _verify_posting(
    step: AgentStep,
    call: ToolCall,
    output: dict[str, Any],
    context: dict[str, Any],
    *,
    creating: bool,
) -> dict[str, Any]:
    """Compare the approved input and the returned receipt with one live tenant snapshot."""
    from app.application.finance_app_service import (
        _FINANCE_UPDATABLE_FIELDS,
        _parse_dt,
        _valid_finance_amount,
    )

    txn_id = None if creating else _positive_int(step.params.get("transaction_id"))
    data = output.get("data")
    if (
        (not creating and txn_id is None)
        or not isinstance(data, dict)
        or type(data.get("id")) is not int
        or data["id"] <= 0
    ):
        return _report("inconclusive", "result_finance_identity_missing", _SOURCE)
    if creating:
        txn_id = data["id"]
        expected = {"currency": "CNY", **step.params}
        amount = _valid_finance_amount(expected.pop("amount", None))
    else:
        if data["id"] != txn_id:
            return _report("failed", "result_finance_effect_mismatch", _SOURCE)
        expected = {
            key: value
            for key, value in step.params.items()
            if key in _FINANCE_UPDATABLE_FIELDS and value is not None
        }
        amount = _valid_finance_amount(expected.pop("amount")) if "amount" in expected else None
    for field in ("transaction_date", "due_date"):
        if field in expected:
            parsed = _parse_dt(expected[field])
            if parsed is None:
                return _report("failed", "result_finance_effect_mismatch", _SOURCE)
            expected[field] = parsed.replace(tzinfo=None).isoformat()
    reference = str(
        (expected.get("reference_id") or "") if creating else expected.get("reference_id", "")
    )
    if reference.isdecimal():
        expected["reference_id"] = int(reference)

    with _finance_record(context, txn_id) as (row, _):
        if row is None:
            return _report("inconclusive", "result_finance_record_unavailable", _SOURCE)
        started = datetime.fromisoformat(call.started_at).astimezone(UTC).replace(tzinfo=None)
        if creating:
            historical = row.created_at < started
            if historical and not (expected.get("reference_type") and reference):
                return _report("failed", "result_finance_effect_mismatch", _SOURCE)
            if not historical:
                expected.setdefault("status", "pending")
            evidence: dict[str, Any] = {"historical": historical}
        else:
            if row.updated_at is None or row.updated_at < started:
                return _report("failed", "result_finance_effect_mismatch", _SOURCE)
            evidence = {"action": "update_transaction"}
        snapshot = row.to_dict()
        if (
            (amount is not None and row.amount != amount)
            or data != snapshot
            or any(snapshot.get(key) != value for key, value in expected.items())
        ):
            return _report("failed", "result_finance_effect_mismatch", _SOURCE)
        return _report("verified", "result_verified", _SOURCE, transaction_id=row.id, **evidence)


def verify_finance_creation(
    step: AgentStep, call: ToolCall, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    return _verify_posting(step, call, output, context, creating=True)


def verify_finance_update(
    step: AgentStep, call: ToolCall, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    return _verify_posting(step, call, output, context, creating=False)


def verify_finance_deletion(
    step: AgentStep, call: ToolCall, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Confirm the deleted transaction no longer exists in the original tenant."""
    txn_id = _positive_int(step.params.get("transaction_id"))
    if txn_id is None:
        return _report("inconclusive", "result_finance_identity_missing", _SOURCE)
    if output.get("success") is not True:
        return _report("failed", "result_finance_effect_mismatch", _SOURCE)

    with _finance_record(context, txn_id) as (row, tenant):
        if row is not None:
            return _report("failed", "result_finance_effect_mismatch", _SOURCE)
        before = (call.metadata.get("verification_contract") or {}).get("authority_baseline")
        if not isinstance(before, dict) or before.get("status") != "observed":
            return _report("inconclusive", "result_finance_baseline_unavailable", _SOURCE)
        if (
            before.get("source") != _SOURCE
            or before.get("tenant_id") != str(tenant)
            or type(before.get("transaction_id")) is not int
            or before["transaction_id"] != txn_id
        ):
            return _report("failed", "result_finance_effect_mismatch", _SOURCE)
        return _report(
            "verified",
            "result_verified",
            _SOURCE,
            tenant_id=str(tenant),
            transaction_id=txn_id,
            deleted=True,
        )


def verify_finance_result(
    step: AgentStep, call: ToolCall, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Dispatch finance write verification across create, update, and delete."""
    if step.action == "create_transaction":
        return verify_finance_creation(step, call, output, context)
    if step.action == "update_transaction":
        return verify_finance_update(step, call, output, context)
    if step.action == "delete_transaction":
        return verify_finance_deletion(step, call, output, context)
    return _report("inconclusive", "result_verifier_unavailable", _SOURCE)
