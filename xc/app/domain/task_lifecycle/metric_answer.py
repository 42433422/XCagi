"""Host projection for native business metrics and source availability."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import xcagi_core as core
from xcagi_core import derived_metrics as derived_metrics

percentage = core.metric_percentage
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
        text = str(message or "").strip()
        for source_key, keywords in _UNSUPPORTED_SOURCE_HINTS:
            if not self.has_source(source_key) and any(kw in text for kw in keywords):
                return f"当前未接入「{keywords[0]}」数据源，无法查询相关记录。"
        return None


def requests_arithmetic(text: str) -> bool:
    return bool(core.requests_arithmetic(text or ""))


def compute_metric_answer(message: str, observations: dict[str, Any]) -> MetricAnswer | None:
    result = core.metric_answer("".join(str(message or "").split()), observations)
    if result is None:
        return None
    kind, answer, formulas = result
    return MetricAnswer(kind, answer, tuple(formulas))
