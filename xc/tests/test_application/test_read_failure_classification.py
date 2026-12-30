import unittest

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result,
    classify_runtime_result,
)


def read(state, *, owner=None, **evidence):
    receipt = {"status": state, "success": False}
    row = {"read_only": True, "state": state, "receipt": receipt}
    if owner:
        run, task = owner
        row.update(child_run_id=run, child_task_id=task)
        receipt.update(run_id=run, task_id=task)
    receipt.update(evidence)
    return row


def classify(rows, metadata=None, *, expected="failed", parent="failed", code=None):
    result = base_runtime_result("run")
    if code is not None:
        result["error_code"] = code
    assert classify_runtime_result(result, rows, metadata or {}, "auto", parent) == expected
    if expected == "blocked":
        assert result["reconciliation_required"] is True
    return result


def overview(tool, **data):
    request = {"tool_id": tool, "action": "overview", "params": {}}
    call = {"tool_id": tool, "action": "overview", "output": {"success": True, "data": data}}
    check = {"check_id": "output_schema", "status": "passed", "source": "host_tool_contract",
             "evidence": {"schema_sha256": "a" * 64}}
    proof = {"status": "not_required", "code": "read_only_output_contract_checked", "checks": [check]}
    row = read("completed", owner=("r", "t"), success=True, verified=True,
               tool_calls=[call], verification=proof)
    return {**row, **request, "fingerprint": canonical_digest(request)}


class ReadFailureClassification(unittest.TestCase):
    def test_verified_first_read_then_timeout(self):
        first = overview("market", source="market_admin_catalog", private="never-show",
                         counts={"total": 198, "listed": 140})
        result = classify([first, read("timed_out")])
        self.assertEqual(result["business_receipts"][0], first)
        self.assertNotIn("重复提交", result["output"])
        self.assertIn("市场商品 198，在架 140", result["output"])
        self.assertNotIn("never-show", result["output"])
        first["receipt"]["tool_calls"][0]["action"] = "catalog_query"
        self.assertNotIn("198", classify([first, read("unknown")])["output"])

        summary = {"purchased_accounts": 3, "completed": 2, "pending_install": 1}
        first = overview("delivery", enterprise_customers=42,
                         standard={"source": "standard_delivery_accounts", "summary": summary})
        result = classify([first, read("failed")])
        self.assertIn("买断交付 3，完成 2，待安装 1，企业客户 42", result["output"])
        first["receipt"]["tool_calls"][0]["output"]["data"]["enterprise_customers"] = False
        self.assertNotIn("企业客户", classify([first, read("failed")])["output"])

    def test_terminal_reads(self):
        for state in ("failed", "timed_out", "unknown"):
            result = classify([read("failed"), read(state)])
            self.assertEqual(result["error_code"], "business_read_failed")
            self.assertFalse(result["reconciliation_required"])
            self.assertFalse(result["business_completed"])
            self.assertEqual(len(result["business_receipts"]), 2)

    def test_uncertain_writes_and_incomplete_evidence(self):
        for other in ({**read("unknown"), "read_only": False}, {}, read("claimed"),
                      {**read("failed"), "state": "unknown"},
                      {"read_only": True, "state": "failed", "receipt": {}}):
            classify([read("unknown"), other], expected="blocked")

    def test_model_usage_still_requires_reconciliation(self):
        classify([read("unknown")], {"model_reconciliation_required": True}, expected="blocked")

    def test_uncertainty_or_conflicting_verification_cannot_release_failed_read(self):
        for evidence in (
            {"reconciliation_required": True},
            {"requires_reconciliation": True},
            {"verification": {"accepted": True}},
            {"execution": {"outcome": "unknown"}},
            {"needs_user_input": True},
            {"run_id": "other", "task_id": "task"},
            {"run_id": "run", "task_id": "other"},
        ):
            with self.subTest(evidence=evidence):
                row = read("unknown", owner=("run", "task"), **evidence)
                result = classify([row], expected="blocked")
                self.assertFalse(result["retryable"])
