"""Pure capability-manifest triage and deterministic comparison/ratio answers.

Zero I/O and zero LLM calls: arithmetic answers (more/less/diff/ratio) are
computed exactly from verified observations so the user never receives raw
numbers without the final conclusion.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import xcagi_core as core

MARKET_CATEGORIES, DELIVERY_CATEGORIES = (
    tuple((key, label, tuple(aliases)) for key, label, aliases in group)
    for group in (core.MARKET_CATEGORIES, core.DELIVERY_CATEGORIES)
)
_UNSUPPORTED_SOURCE_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("complaint", ("投诉", "客诉", "差评记录")),
    ("refund_ticket", ("退款申诉", "售后工单", "维权记录")),
    ("payroll", ("工资条", "薪资明细", "发薪记录")),
)


@dataclass(frozen=True, slots=True)
class MetricAnswer:
    kind: str  # "compare" | "ratio" | "combined"
    answer: str
    formulas: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CapabilityManifest:
    sources: frozenset[str]

    def has_source(self, source: str) -> bool:
        return source in self.sources

    def detect_unsupported_source(self, message: str) -> str | None:
        """Return a clear refusal when a read question targets a source absent from the manifest."""
        text = str(message or "").strip()
        if not text:
            return None
        for source_key, keywords in _UNSUPPORTED_SOURCE_HINTS:
            if not self.has_source(source_key) and any(kw in text for kw in keywords):
                label = keywords[0]
                return f"当前未接入「{label}」数据源，无法查询相关记录。"
        return None


def requests_arithmetic(text: str) -> bool:
    return bool(core.requests_arithmetic(text or ""))


def percentage(part: int, whole: int) -> str | None:
    return f"{_percent_value(part, whole)}%" if whole > 0 else None


def _percent_value(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.2f}".rstrip("0").rstrip(".")


def _pair_comparison(
    less: bool, first: tuple[str, int], second: tuple[str, int], *, unit: str = "个"
) -> tuple[str, str]:
    (a_label, a_val), (b_label, b_val) = first, second
    if a_val == b_val:
        return (
            f"{a_label}与{b_label}一样多，均为 {a_val} {unit}（差值 0）。",
            f"{a_val} - {b_val} = 0",
        )
    (hi_label, hi_val), (lo_label, lo_val) = (first, second) if a_val > b_val else (second, first)
    diff = hi_val - lo_val
    formula = f"{hi_val} - {lo_val} = {diff}"
    if less:
        return f"{lo_label}更少，比{hi_label}少 {diff} {unit}（{formula}）。", formula
    return f"{hi_label}更多，比{lo_label}多 {diff} {unit}（{formula}）。", formula


def _counts(rows: dict, source: str) -> dict:
    data = rows.get(source)
    if not isinstance(data, dict):
        return {}
    if source == "market":
        counts = data.get("counts")
        return counts if isinstance(counts, dict) else {}
    return {k: v.get("total") for k, v in data.items() if isinstance(v, dict)}


def _ratio(op: str, operands: list[tuple[str, str]], observations: dict) -> MetricAnswer | None:
    """Render with arbitrary precision integer counts in the requested order."""
    relative = op == "relative"
    complement = op == "complement"
    combined = op == "sum"
    counts: dict[str, Any]
    task_rate = operands[0][0] in {"verified", "failed"}
    if task_rate:
        tasks = observations.get("tasks")
        if not isinstance(tasks, dict) or not isinstance(tasks.get("failed"), list):
            return None
        failed, verified = len(tasks["failed"]), tasks.get("verified")
        whole, name = tasks.get("checked"), "最近任务总数"
        if type(whole) is not int or failed > whole:
            return None
        if any(k == "verified" for k, _ in operands) and not (type(verified) is int and 0 <= verified <= whole - failed):
            if len(operands) != 1 or complement:
                return None
            if not whole:
                return MetricAnswer("ratio", "最近任务总数为 0，无法计算比例。")
            other = whole - failed
            return MetricAnswer("ratio", f"缺少核验结果，成功率未知。非失败 {other} 个，占比 {percentage(other, whole)}。")
        counts = {"verified": verified, "failed": failed}
    else:
        counts = _counts(observations, "market")
        whole, name = counts.get("total"), "商品总数"
    if any(type(counts.get(k)) is not int or counts[k] < 0 for k, _ in operands):
        return None
    values = [(label, counts[k]) for k, label in operands]
    total = sum(v for _, v in values)
    if not (relative and whole is None) and (type(whole) is not int or total > whole):
        return None
    if relative:
        name, whole = values.pop()
        if task_rate:
            name += "任务"
    if not whole:
        return MetricAnswer("ratio", f"{name}为 0，无法计算占比。")
    if op == "points":
        (a, x), (b, y) = values
        gap = _percent_value(abs(x - y), whole)
        formula = f"|{x} - {y}| / {whole} × 100 = {gap}"
        return MetricAnswer("ratio", f"{a}与{b}占比相差 {gap} 个百分点（{formula}）。", (formula,))
    if complement:
        label, v = values[0]
        values = [(f"非{label}", whole - v)]
    if combined:
        values = [("和".join(label for label, _ in values) + "合计", total)]
    clauses, formulas = [], []
    for label, value in values:
        pct = percentage(value, whole)
        if task_rate and not (relative or complement or combined):
            rate = f"失败 {value} 个，失败率" if label == "失败" else f"{label}率"
            prefix = f"最近 {whole} 个任务中{rate}"
        else:
            prefix = f"{label} {value} 个，占{name} {whole} 的"
        clauses.append(f"{prefix} {pct}（{value} / {whole}）")
        formulas.append(f"{value} / {whole} = {pct}")
    return MetricAnswer("ratio", "；".join(clauses) + "。", tuple(formulas))


def compute_metric_answer(message: str, observations: dict[str, Any]) -> MetricAnswer | None:
    """Answer only when the complete requested calculation is supported."""
    text = "".join(str(message or "").split())
    request = core.metric_request(text)
    if request is None:
        return None
    op, operands, less, pairs = request
    ratio = _ratio(op, operands, observations) if op else None
    if not pairs or (op and not ratio):
        return ratio
    comparisons = []
    for source, selected in pairs:
        counts = _counts(observations, source)
        if all(type(counts.get(k)) is int and counts[k] >= 0 for k, _ in selected):
            unit = "个" if source == "market" else "单"
            comparisons.append(_pair_comparison(less, *((label, counts[k]) for k, label in selected), unit=unit))
    if not comparisons:
        return None
    sentences, formulas = zip(*comparisons)
    if ratio:
        return MetricAnswer("combined", "\n".join((*sentences, ratio.answer)), (*formulas, *ratio.formulas))
    return MetricAnswer("compare", "\n".join(sentences), formulas)


def derived_metrics(rows: dict[str, Any]) -> dict[str, Any]:
    """Project the same categories for model analysis and exact answers."""
    derived: dict[str, Any] = {}
    for source, categories in (("market", MARKET_CATEGORIES), ("delivery", DELIVERY_CATEGORIES)):
        counts = _counts(rows, source)
        values = {label: counts[k] for k, label, _ in categories if type(counts.get(k)) is int}
        market = source == "market"
        total = counts.get("total") if market else sum(values.values())
        if type(total) is not int or (market and total < 0) or (not market and not values):
            continue
        summary = derived[source] = {} if market else {"sum_total": total}
        summary["ratios_of_total" if market else "ratios_of_sum"] = {
            label: percentage(n, total) for label, n in values.items()
        }
        if values:
            summary["ranking_desc"] = [
                {"name": label, "count": values[label]}
                for label in sorted(values, key=values.__getitem__, reverse=True)
            ]
        if market and "在架" in values and "下架" in values:
            listed, delisted = values["在架"], values["下架"]
            summary["listed_vs_delisted"] = {
                "listed": listed, "delisted": delisted, "diff": abs(listed - delisted),
                "more": "在架" if listed > delisted else "下架" if delisted > listed else "一样多",
            }
    tasks = rows.get("tasks")
    if (
        isinstance(tasks, dict)
        and type(tasks.get("checked")) is int
        and isinstance(tasks.get("failed"), list)
    ):
        checked = tasks["checked"]
        failed = len(tasks["failed"])
        derived["tasks"] = {
            "checked": checked,
            "failed": failed,
            "verified": tasks.get("verified"),
            "failed_ratio": percentage(failed, checked),
        }
    return derived
