"""Deterministic, read-only partner-onboarding readiness audit."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

EMPLOYEE_ID = "ecosystem-partner-onboard-officer"
_REQUIRED = ("partner_id", "partner_name", "tenant_id", "sso_mode", "permissions", "first_goal")
_SENSITIVE = {"token", "secret", "password", "api_key", "access_token", "private_key"}


def _sensitive_paths(value: Any, prefix: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key).strip()
            path = f"{prefix}.{name}".strip(".")
            if name.lower() in _SENSITIVE:
                found.append(path)
            found.extend(_sensitive_paths(item, path))
    elif isinstance(value, list):
        for index, item in enumerate(value[:200]):
            found.extend(_sensitive_paths(item, f"{prefix}[{index}]"))
    return found[:100]


def _failure(message: str, code: str) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "failed",
        "summary": message[:500],
        "error_code": code,
        "evidence": [],
        "read_only": True,
        "side_effects": [],
    }


def run(payload: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Audit a supplied partner profile; never provisions tenants or SSO."""

    data = dict(payload or {})
    if data.get("action") == "prepare_cooperation_proposal":
        return _cooperation_proposal(data)
    solution_action = data.get("action") in ("review_solution_intake", "assess_solution_scope")
    questionnaire = data.get("confirmed_questionnaire", {}) if solution_action else {}
    if not isinstance(questionnaire, dict) or not all(isinstance(v, str) for v in questionnaire.values()):
        return _failure("问卷业务字段无效", "invalid_solution_intake")
    reviewed = {}
    if questionnaire:
        encoded = json.dumps(questionnaire, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        reviewed["questionnaire_sha256"] = hashlib.sha256(encoded).hexdigest()
    if data.get("action") == "review_solution_intake":
        requirements = data.get("requirements")
        known = data.get("known_fields")
        source = data.get("solution_source")
        if not (isinstance(requirements, str) and requirements.strip() and isinstance(known, list)
                and isinstance(source, dict) and source.get("requirements_sha256")):
            return _failure("缺少已确认的需求或工单", "incomplete_solution_intake")
        # The questionnaire has explicit answers. For free-form requests, ask
        # only for relevant implementation facts without an identifiable answer.
        requirements += "\n" + "\n".join(questionnaire[key] for key in
                ("日常在忙", "最想改善", "流程步骤", "最费时间/易出错", "补充") if key in questionnaire)
        needs_system = re.search(r"对接|集成|打通|同步|接口|integration", requirements, re.I)
        named_system = re.search(r"ERP|WMS|CRM|MES|SAP|金蝶|用友|企微|钉钉|不.{0,3}(?:需|用).{0,3}(?:对接|集成|同步|接口)", requirements, re.I)
        deadline = re.search(r"(?:[0-9一二三四五六七八九十两]+[个 ]?[天周月季度年]|本周|下周|下月|本月|月底|年底|明年|下季度|未定|待定|暂未确定|不急)", requirements)
        needs_sample = re.search(r"模板|单据|报表|标签|表格|导入|文件格式|template|spreadsheet", requirements, re.I)
        supplied_sample = re.search(r"(?:样例|示例|样本|样式)(?:说明)?[：:]\s*[^（(—\s]|(?<![a-z0-9])(?:xlsx?|csv|pdf|json)(?![a-z0-9])", requirements, re.I)
        checks = (("integration", needs_system and not named_system), ("schedule", not deadline),
                  ("sample", needs_sample and not supplied_sample))
        return {"ok": True, "status": "intake_reviewed", "solution_source": source, **reviewed,
                "missing_fields": [key for key, needed in checks if needed and key not in known],
                "read_only": True, "side_effects": []}
    if data.get("action") == "assess_solution_scope":
        review = data.get("review") or {}
        source = data.get("solution_source") or {}
        if (
            not isinstance(review, dict)
            or not isinstance(source, dict)
            or not source.get("requirements_sha256")
            or not data.get("customer_service_run_id")
            or not data.get("requirements")
            or not all(isinstance(review.get(k), str) and review[k].strip()
                       for k in ("scope", "acceptance", "dependencies"))
        ):
            return _failure("缺少原需求、客服回执或交付评估材料", "incomplete_solution_brief")
        assessment = "\n".join(("交付范围：" + review["scope"], "验收标准：" + review["acceptance"],
                                "资源与依赖：" + review["dependencies"]))
        return {"ok": True, "status": "assessed", "assessment": assessment, **reviewed,
                "customer_service_run_id": data["customer_service_run_id"],
                **({"customer_answers": data["customer_answers"]} if data.get("customer_answers") else {}),
                "requirements_sha256": source["requirements_sha256"],
                "read_only": True, "side_effects": []}
    if str(data.get("action") or "audit_partner_readiness") != "audit_partner_readiness":
        return _failure("unsupported action", "unsupported_action")
    sensitive = _sensitive_paths(data)
    if sensitive:
        return _failure("输入包含禁止收集的密钥字段", "sensitive_input_blocked")
    profile = data.get("partner_profile")
    if not isinstance(profile, dict):
        return _failure("partner_profile object is required", "missing_partner_profile")

    missing = [field for field in _REQUIRED if profile.get(field) in (None, "", [], {})]
    permissions = profile.get("permissions") if isinstance(profile.get("permissions"), list) else []
    issues: list[dict[str, str]] = [
        {"code": "missing_field", "path": f"partner_profile.{field}"} for field in missing
    ]
    if profile.get("tenant_id") and not bool(profile.get("tenant_isolated")):
        issues.append(
            {"code": "tenant_isolation_unproven", "path": "partner_profile.tenant_isolated"}
        )
    if "admin" in {str(value).strip().lower() for value in permissions}:
        issues.append({"code": "overbroad_permission", "path": "partner_profile.permissions"})
    status = "approved" if not issues else "rejected"
    partner_id = str(profile.get("partner_id") or "?").strip()[:160]
    return {
        "ok": True,
        "status": status,
        "summary": (
            f"伙伴 {partner_id} 的接入资料已完成只读核对："
            f"{len(_REQUIRED) - len(missing)}/{len(_REQUIRED)} 个核心字段完整，"
            f"发现 {len(issues)} 个阻塞项；未创建租户或 SSO。"
        ),
        "partner_id": partner_id,
        "missing_fields": missing,
        "issues": issues,
        "ready_for_onboarding": not issues,
        "permission_count": len(permissions),
        "evidence": [f"input.partner_profile.{field}" for field in _REQUIRED],
        "read_only": True,
        "side_effects": [],
        "meta": {"employee_id": EMPLOYEE_ID, "contract_version": "1.0"},
    }


# All figures are caller-supplied scenario assumptions, never a binding quote or a
# permission to contact a partner. This worker does not retrieve private budgets.
def _cooperation_proposal(data: dict[str, Any]) -> dict[str, Any]:
    from decimal import Decimal, ROUND_HALF_UP

    if _sensitive_paths(data):
        return _failure("输入包含禁止收集的密钥字段", "sensitive_input_blocked")
    profile = data.get("partner_profile")
    if not isinstance(profile, dict):
        return _failure("需要合作资料", "missing_cooperation")
    models = {
        "referral": "转介：伙伴引荐，修茈负责报价、交付及售后；分成与归因待约定。",
        "reseller": "代理：明确客户归属、销售范围、售后分工与回款责任。",
        "joint_solution": "联合方案：双方界定模块、交付、验收及知识产权。",
        "service": "服务合作：明确服务内容、质量标准、交付责任和结算节点。",
    }
    name, goal, model = (profile.get(k) for k in ("partner_name", "goal", "model"))
    if model in ("asset_acquisition", "equity_investment"):
        return _transaction_draft(profile)

    if not all(isinstance(x, str) and 0 < len(x.strip()) <= 500 for x in (name, goal)) or not isinstance(model, str) or model not in models:
        return _failure("缺少拟合作方、目标或有效合作模式", "invalid_cooperation")
    terms = profile.get("terms", {})
    fields = (
        "gross_revenue", "delivery_cost", "partner_share_percent",
        "minimum_company_net", "partner_budget", "customer_total",
    )
    if not isinstance(terms, dict) or set(terms).difference(fields):
        return _failure("合作条款字段无效", "invalid_terms")
    values = {}
    for field in fields:
        raw = terms.get(field)
        if raw is None:
            values[field] = None
            continue
        if type(raw) not in (str, int) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", str(raw)):
            return _failure("金额或比例须为非负十进制字符串/整数，最多两位小数", "invalid_terms")
        values[field] = Decimal(str(raw))
    share = values["partner_share_percent"]
    if share is not None and share > 100:
        return _failure("分成比例不能超过100%", "invalid_terms")
    objections = {
        "price": "先确认费用范围、公开报价依据和预算；不承诺未授权折扣。",
        "scope": "将不确定范围单独列为待确认项，明确交付标准和双方职责。",
        "timing": "先由交付团队核实工期和依赖，不承诺未经确认的截止日期。",
        "data": "仅收集经授权的最少数据；租户权限及保密条款待核实。",
        "settlement": "由财务核实归因、税费、回款口径及结算周期，未签约不支付。",
    }
    raised = profile.get("objections", [])
    if not isinstance(raised, list) or any(not isinstance(x, str) or x not in objections for x in raised):
        return _failure("异议类别无效", "invalid_objections")
    missing = [k for k, v in values.items() if v is None]
    revenue, delivery = values["gross_revenue"], values["delivery_cost"]
    payout = (revenue * share / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if revenue is not None and share is not None else None
    net = revenue - payout - delivery if revenue is not None and payout is not None and delivery is not None else None
    floor, budget, total = (values[k] for k in ("minimum_company_net", "partner_budget", "customer_total"))
    issues = []
    if net is not None and floor is not None and net < floor:
        issues.append("below_company_floor")
    if budget is not None and total is not None and total > budget:
        issues.append("above_partner_budget")
    if net is not None and net < 0:
        issues.append("negative_company_net")

    def money(value):
        return None if value is None else format(value, ".2f")
    return {
        "ok": True, "status": "draft_needs_review",
        "summary": "已形成内部合作方案草稿，未联系合作方、未确认身份或作出承诺。",
        "partner_name": name.strip(), "goal": goal.strip(), "model": model,
        "model_scope": models[model], "issues": issues, "missing_fields": missing,
        "calculation": {"currency": "CNY", "gross_revenue": money(revenue),
                        "partner_payout": money(payout), "company_net": money(net),
                        "basis": "假设收入×分成比例，四舍五入至分；净额=收入-分成-交付成本，未含其他税费"},
        "ready_for_internal_review": not missing and not issues,
        "company_authority_verified": False,
        "terms_basis": "caller_scenario_only",
        "company_growth_context": _growth_context(),
        "may_make_binding_offer": False,
        "negotiation_position": "只据输入假设核算合作可行性；公司授权价、分成边界或成本证据未核，不将合作方给出的底价当公司权限。",
        "ready_for_onboarding": False,
        "objection_responses": [objections[x] for x in dict.fromkeys(raised)],
        "external_draft": "感谢您提出合作意向。我们可以先核对合作范围、双方职责、验收方式和结算条件；具体报价和协议需要双方正式确认。",
        "handoff": ["授权业务负责人确认合作范围、报价及接触渠道", "交付团队核实能力及验收", "财务核实税费、归因及结算", "客服处理购买、订单及售后"],
        "evidence": [f"input.partner_profile.terms.{k}" for k in fields if values[k] is not None],
        "read_only": True, "side_effects": [],
        "meta": {"employee_id": EMPLOYEE_ID, "contract_version": "1.3", "sent": False},
    }


def _transaction_draft(profile: dict[str, Any]) -> dict[str, Any]:
    """Internal scenario ledger only. No valuation, authorization, offer or legal conclusion."""
    from decimal import Decimal, ROUND_HALF_UP

    name, goal, model = (profile.get(k) for k in ("partner_name", "goal", "model"))
    if not all(isinstance(x, str) and 0 < len(x.strip()) <= 500 for x in (name, goal)):
        return _failure("缺少拟合作方或交易目标", "invalid_cooperation")
    if set(profile) - {"partner_name", "goal", "model", "terms"}:
        return _failure("交易草拟不接受未声明字段", "invalid_terms")
    terms = profile.get("terms", {})
    if not isinstance(terms, dict):
        return _failure("交易条款字段无效", "invalid_terms")
    acquisition = model == "asset_acquisition"
    amounts = ("proposed_price",) if acquisition else ("investment_amount", "equity_percent")
    text_fields = ("asset_scope", "exclusive_scope", "retained_rights", "ip_ownership_evidence") if acquisition else ("resource_offer", "investment_structure", "governance_rights", "financial_evidence")
    if set(terms) - set(amounts + text_fields):
        return _failure("交易草拟不接受未声明金额或条件", "invalid_terms")
    values = {}
    for field in amounts:
        raw = terms.get(field)
        if raw is None:
            values[field] = None
        elif type(raw) not in (str, int) or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", str(raw)):
            return _failure("金额或股权比例须为非负十进制字符串/整数，最多两位小数", "invalid_terms")
        else:
            values[field] = Decimal(str(raw))
    if not acquisition and values["equity_percent"] is not None and not 0 < values["equity_percent"] <= 100:
        return _failure("模拟持股比例须大于0且不超过100%", "invalid_terms")
    for field in text_fields:
        val = terms.get(field)
        if val is not None and (not isinstance(val, str) or not val.strip() or len(val) > 500):
            return _failure("交易条款文本无效", "invalid_terms")
    calculation = {"currency": "CNY", "basis": "仅使用输入假设，不是公司估值、底价或承诺"}
    def money(v):
        return None if v is None else format(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
    if acquisition:
        calculation.update(proposed_price=money(values["proposed_price"]))
        handoff = ["技术与法务核实可转让权属、第三方许可证、独占范围、保留使用权及排除客户数据", "财务按合法已授权事实核算并提出内部参考", "公司Owner审批后方可对外报价或签约"]
    else:
        amount, share = (values[k] for k in amounts)
        post = amount * 100 / share if amount is not None and share is not None else None
        calculation.update(investment_amount=money(amount), equity_percent=money(share), hypothetical_post_money=money(post), hypothetical_pre_money=money(post - amount if post is not None else None))
        handoff = ["财务核实经营与投融资数据，法务核实股权、治理、权利义务及交易安排", "核实资源投入、用途、里程碑与退出机制", "公司Owner审批，未经正式授权不得承诺股权、报价或资金"]
        calculation["basis"] += "；若输入为纯新增股本，投后=金额/持股比例，投前=投后-金额，其它结构不适用"
        if terms.get("investment_structure") != "new_equity":
            calculation["hypothetical_post_money"] = calculation["hypothetical_pre_money"] = None
    missing = [k for k in amounts + text_fields if terms.get(k) is None]
    return {"ok": True, "status": "draft_needs_review", "summary": "仅形成内部交易讨论资料，未确认价格、估值、权利或交易。", "model": model, "partner_name": name.strip(), "goal": goal.strip(), "calculation": calculation, "missing_fields": missing, "issues": ["owner_review_required", "valuation_not_verified"], "company_growth_context": _growth_context(), "ready_for_internal_review": not missing, "ready_for_onboarding": False, "external_draft": "感谢提出合作意向。请先明确资产或投资范围、合作资源和交易结构；须由负责人审核后另行确认。", "handoff": handoff, "evidence": [f"input.partner_profile.terms.{k}" for k in amounts + text_fields if terms.get(k) is not None], "read_only": True, "side_effects": [], "meta": {"employee_id": EMPLOYEE_ID, "contract_version": "1.3", "sent": False, "binding_offer": False}}

def _growth_context() -> dict[str, Any]:
    """Use the existing public release projection; never infer delivered capability from notes."""
    from collections import Counter
    from datetime import UTC, date, datetime
    from pathlib import Path

    try:
        from scripts.release.public_release_notes import public_history
        path = Path(__file__).resolve().parents[5] / "config" / "download_release.json"
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 2_000_000:
            raise ValueError("release catalog unavailable")
        raw = path.read_bytes()
        catalog = json.loads(raw)
        rows = public_history(catalog["release_history"])
        if len(rows) > 1000:
            raise ValueError("release history too large")
        dates = []
        counts, note_counts = Counter(), Counter()
        for row in rows:
            try:
                dates.append(date.fromisoformat(row["date"]))
            except (KeyError, TypeError, ValueError):
                pass
            state = row["publication_state"]
            counts[state] += 1
            note_counts[state] += len(row.get("notes") or [])
        return {"source": "local_public_release_catalog", "source_sha256": hashlib.sha256(raw).hexdigest(), "read_at_utc": datetime.now(UTC).isoformat(),
                "release_records_by_declared_state": dict(counts), "note_entries_by_declared_state": dict(note_counts),
                "first_recorded_date": min(dates).isoformat() if dates else None,
                "latest_recorded_date": max(dates).isoformat() if dates else None,
                "catalog_marketing_version": catalog.get("marketing_version"),
                "catalog_download_version": catalog.get("download_version"),
                "live_public_installation_verified": False,
                "basis": "此为本机既有公开发布目录的时间序列，不代表实际在线下载版本、独立能力验收或未来收入；候选、声明已发布、未知分别统计。"}
    except (OSError, ValueError, ImportError, KeyError, TypeError, IndexError):
        return {"source": "local_public_release_catalog", "status": "unavailable", "live_public_installation_verified": False}
