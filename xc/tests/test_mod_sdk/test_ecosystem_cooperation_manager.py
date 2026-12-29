"""Synthetic direct worker entry and historical identity contracts."""
import importlib.util
import json
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2] / "mods_admin/_employees/ecosystem-partner-onboard-officer"
MODULE = PACK / "backend/employees/ecosystem_partner_onboard_officer.py"
spec = importlib.util.spec_from_file_location("partner_manager", MODULE)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def scenario(**terms):
    return {"action": "prepare_cooperation_proposal", "partner_profile": {
        "partner_name": "合成伙伴", "goal": "联合交付合成工作流",
        "model": "joint_solution",
        "terms": {"gross_revenue": "100.05", "delivery_cost": "20.00",
                  "partner_share_percent": "12.50", "minimum_company_net": "60.00",
                  "partner_budget": "120.00", "customer_total": "100.05", **terms},
        "objections": ["price", "settlement"],
    }}


def test_actual_entry_terms_and_no_commitment():
    result = worker.run(scenario(), {})
    assert result["ok"] is True
    assert result["calculation"]["partner_payout"] == "12.51"
    assert result["calculation"]["company_net"] == "67.54"
    assert result["ready_for_internal_review"] is True
    assert not result["ready_for_onboarding"]
    assert result["status"] == "draft_needs_review"
    assert result["side_effects"] == [] and result["read_only"] is True
    assert result["meta"]["sent"] is False
    assert len(result["objection_responses"]) == 2
    assert "60.00" not in result["external_draft"]
    assert "120.00" not in result["external_draft"]


def test_budget_and_floor_are_independent():
    result = worker.run(scenario(minimum_company_net="80", partner_budget="99"), {})
    assert set(result["issues"]) == {"below_company_floor", "above_partner_budget"}
    assert not result["ready_for_internal_review"]


def test_unknown_is_not_zero_and_zero_is_known():
    result = worker.run(scenario(gross_revenue=None, delivery_cost=0), {})
    assert result["calculation"]["company_net"] is None
    assert result["calculation"]["partner_payout"] is None
    assert result["missing_fields"] == ["gross_revenue"]
    assert result["ready_for_internal_review"] is False
    zero = worker.run(scenario(gross_revenue=0, delivery_cost=0, minimum_company_net=0), {})
    assert zero["calculation"]["company_net"] == "0.00"
    assert zero["calculation"]["partner_payout"] == "0.00"


@pytest.mark.parametrize("value", ["101", "-1", "1.001", "NaN", float("inf"), True, [], "1E2"])
def test_malformed_percent_rejected(value):
    result = worker.run(scenario(partner_share_percent=value), {})
    assert result["ok"] is False and result["error_code"] == "invalid_terms"


def test_secret_fields_rejected_and_no_echo():
    req = scenario()
    req["partner_profile"]["private_key"] = "synthetic-sensitive-placeholder"
    result = worker.run(req, {})
    assert result["error_code"] == "sensitive_input_blocked"
    assert "synthetic-sensitive-placeholder" not in json.dumps(result)


def test_original_audit_and_legacy_handoff():
    profile = {"partner_id": "test", "partner_name": "test", "tenant_id": "tenant-A",
               "tenant_isolated": True, "sso_mode": "oidc", "permissions": ["catalog.read"], "first_goal": "test"}
    assert worker.run({"partner_profile": profile}, {})["ready_for_onboarding"]
    profile["permissions"] = ["admin"]
    assert not worker.run({"partner_profile": profile}, {})["ready_for_onboarding"]
    source = {"requirements_sha256": "a"*64}
    result = worker.run({"action": "review_solution_intake", "requirements": "对接，下周",
                         "known_fields": [], "solution_source": source}, {})
    assert result["status"] == "intake_reviewed"
    result = worker.run({"action": "assess_solution_scope", "requirements": "test",
                         "customer_service_run_id": "synthetic",
                         "review": {"scope": "scope", "acceptance": "acceptance", "dependencies": "dependencies"},
                         "solution_source": source}, {})
    assert result["status"] == "assessed" and result["customer_service_run_id"] == "synthetic"


def test_manifest_preserves_identity_and_old_handler():
    doc = json.loads((PACK / "manifest.json").read_text())
    config = doc["employee_config_v2"]
    assert doc["id"] == config["identity"]["id"] == worker.EMPLOYEE_ID
    assert doc["version"] == config["identity"]["version"] == "1.2.0"
    assert doc["name"] == doc["employee"]["label"] == config["identity"]["name"] == "生态合作经理"
    assert config["identity"]["owner"] == "admin"
    assert config["identity"]["area"] == "partner-ecosystem"
    assert config["actions"]["handlers"] == ["direct_python"]
    direct = config["actions"]["direct_python"]
    assert direct["action"] == "audit_partner_readiness" and direct["read_only"]
    assert "prepare_cooperation_proposal" in direct["input_schema"]["properties"]["action"]["enum"]
    assert direct["input_schema"]["required"] == ["partner_profile"]
    assert worker.run(direct["burn_in_fixture"], {})["ready_for_onboarding"]
