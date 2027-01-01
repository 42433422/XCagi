"""Read-only CNY order review. Costs are order totals, never portfolio budget shares."""

import re
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from typing import Any

from sqlalchemy import select

from modstore_server.customer_value_classification import amount_cents, parse_datetime
from modstore_server.customer_value_lifecycle import _receipt_evidence
from modstore_server.db.customer_value import CustomerValueReceipt as Receipt
from modstore_server.strategic_portfolio import digest


def _cents(value):
    return type(value) is int and value >= 0


def validate_order_cost(data, payment, number, customer):
    """Trusted internal settlement imports only. No customer-facing write endpoint."""
    body = data.get("evidence")
    if not (
        data.get("verification_status") == "verified"
        and data.get("environment") in ("prod", "production")
        and payment
        and number
        and number == (payment.get("out_trade_no") or payment.get("order_no"))
        and customer == f"paid-user:{payment.get('user_id')}"
        and re.fullmatch(r"paid-user:[1-9][0-9]*", customer)
        and data.get("currency", "CNY") == (payment.get("currency") or "CNY") == "CNY"
        and isinstance(body, dict)
        and set(body) == {"component", "basis", "amount_cents", "source_line_sha256"}
        and body.get("component") in ("acquisition", "delivery")
        and body.get("basis") == "settled_order_total_excluding_model"
        and _cents(data.get("amount_cents"))
        and _cents(body.get("amount_cents"))
        and data["amount_cents"] == body["amount_cents"]
        and isinstance(body.get("source_line_sha256"), str)
        and re.fullmatch("[0-9a-f]{64}", body["source_line_sha256"])
        and data.get("source_event_id") == "order-cost:" + body["source_line_sha256"]
    ):
        raise ValueError("verified order cost requires a matching payment and settled CNY line")


def _settlements(payments, end):
    from modstore_server.db.db_base import get_session_factory

    result = defaultdict(list)
    with get_session_factory()() as session:
        for row in session.scalars(
            select(Receipt).where(
                Receipt.receipt_kind == "order_cost",
                Receipt.verification_status == "verified",
                Receipt.order_no.in_(payments),
                Receipt.occurred_at <= end,
                Receipt.currency == "CNY",
                Receipt.environment.in_(("production", "prod")),
            )
        ):
            body = _receipt_evidence(row)
            if row.customer_ref != f"paid-user:{payments[row.order_no].get('user_id')}":
                continue
            component = body.get("component")
            if component in ("acquisition", "delivery"):
                result[row.order_no, component].append(
                    (row.customer_goal_id, row.amount_cents, row.receipt_id)
                )
    return result


def _model_cost(tasks, end):
    if not tasks:
        return None
    total = 0
    for task in tasks:
        if task.get("status") != "completed" or not task.get("calls"):
            return None
        subtotal = 0
        for call in task["calls"].values():
            completed = parse_datetime(call.get("completed_at"))
            if (
                call.get("status") != "settled"
                or not completed
                or completed > end
                or call.get("cost_basis") != "approved_tariff_accrual"
                or not _cents(call.get("accrued_cost_cents"))
            ):
                return None
            subtotal += call["accrued_cost_cents"]
        if not _cents(task.get("accrued_cost_cents")) or task["accrued_cost_cents"] != subtotal:
            return None
        total += subtotal
    return total


def order_accounting(
    status: dict[str, Any], payments: dict, proofs: dict, end: datetime
) -> list[dict]:
    """Only compare distinct accepted purchases inside this review. No causal inference."""
    if not payments:
        return []
    settlements = _settlements(payments, end)
    tasks: dict[tuple, dict] = defaultdict(dict)
    for item in status["opportunities"]:
        key = item["opportunity_id"]
        task = status.get("tasks", {}).get(key)
        if not task:
            continue
        owners = {
            (r["customer_ref"], r["order_no"]) for r in item.get("customer_goal_bindings", [])
        }
        for owner in owners:
            tasks[owner][key] = task if len(owners) == 1 else {}
    by_order: dict[tuple, dict] = defaultdict(dict)
    for proof_key, items in proofs.items():
        by_order[proof_key[1:3]][proof_key] = items
    history: dict[str, list] = defaultdict(list)
    rows = []
    for number, payment in sorted(payments.items()):
        customer = f"paid-user:{payment['user_id']}"
        matched = by_order[customer, number]
        goals = {proof_key[0] for proof_key in matched}
        sources = {}
        costs: dict[str, Any] = {}
        for component in ("acquisition", "delivery"):
            entries = settlements[number, component]
            row = entries[0] if len(entries) == 1 else None
            costs[component] = None
            if row and row[0] in goals:
                _, costs[component], sources[component] = row
        assigned = tasks[customer, number]
        costs["model"] = _model_cost(assigned.values(), end)
        if assigned:
            sources["model"] = digest(
                [(key, task.get("calls")) for key, task in sorted(assigned.items())]
            )
        missing = [key for key, value in costs.items() if value is None]
        revenue = amount_cents(payment)
        gross = None if missing else revenue - costs["model"] - costs["delivery"]
        net = None if missing else gross - costs["acquisition"]
        entry: dict[str, Any] = {
            "order_ref": digest([customer, number]),
            "payment_ref": digest(
                [
                    payment.get("payment_provider") or payment.get("provider"),
                    payment.get("provider_trade_no") or payment.get("trade_no"),
                ]
            ),
            "outcome_and_acceptance_refs": sorted(
                rid for group in matched.values() for rid, _ in group
            ),
            "cost_refs": sources,
            "currency": "CNY",
            "revenue_cents": revenue,
            **{name + "_cost_cents": value for name, value in costs.items()},
            "model_cost_basis": "approved_tariff_accrual",
            "missing_costs": missing,
            "gross_profit_cents": gross,
            "contribution_cents": net,
            "repurchase_order_ref": None,
            "repurchase_contribution_delta_cents": None,
            "improvement": (
                "complete_cost_evidence"
                if missing
                else (
                    "review_" + max(costs, key=costs.__getitem__) + "_cost"
                    if net is not None and net < 0
                    else "observe_repurchase"
                )
            ),
        }
        rows.append(entry)
        accepted_at = max(at for group in matched.values() for _, at in group)
        history[customer].append((parse_datetime(payment["paid_at"]), accepted_at, entry))
    for purchases in history.values():
        purchases.sort(key=lambda x: x[0])
        for (_, accepted, previous), (paid, _, next_order) in pairwise(purchases):
            if paid <= accepted:
                continue
            previous["repurchase_order_ref"] = next_order["order_ref"]
            if not previous["missing_costs"] and not next_order["missing_costs"]:
                previous["repurchase_contribution_delta_cents"] = (
                    next_order["contribution_cents"] - previous["contribution_cents"]
                )
                if previous["improvement"] == "observe_repurchase":
                    previous["improvement"] = "compare_repeat_order_costs"
    return rows
