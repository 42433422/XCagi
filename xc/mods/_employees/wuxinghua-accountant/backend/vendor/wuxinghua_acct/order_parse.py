"""自然语言送货单明细解析（正则优先 + LLM JSON 辅助提取，绝不猜价）。"""

from __future__ import annotations

import json
import re
from typing import Any, Callable


def _parse_items_regex(msg: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    # split on explicit item separators only when followed by a new model-like token or Chinese product name + qty
    segs = re.split(r"[；;\n]+|另外|再加|以及", msg)
    for seg in segs:
        if "件" not in seg and "桶" not in seg and "KG" not in seg.upper():
            continue
        if "多少" in seg and "件" in seg and "单价" not in seg:
            continue
        m_qty = re.search(r"(\d+(?:\.\d+)?)\s*(?:件|桶)", seg)
        if not m_qty:
            continue
        qty = float(m_qty.group(1))
        m_spec = re.search(r"[×xX*]\s*(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)|规格\s*[:：]?\s*(\d+(?:\.\d+)?)", seg)
        spec = None
        if m_spec:
            spec = float(m_spec.group(1) or m_spec.group(2))
        m_kg = re.search(r"(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)", seg)
        kg = None
        if not m_spec and m_kg and "件" not in seg:
            kg = float(m_kg.group(1))
        m_p = re.search(r"单价\s*[:：]?\s*(\d+(?:\.\d+)?)|@\s*(\d+(?:\.\d+)?)|(?:单价|价格)\s*(\d+(?:\.\d+)?)", seg)
        price = None
        if m_p:
            price = float(next(g for g in m_p.groups() if g is not None))
        # model candidates: ASCII-like model codes in segment
        mdl = ""
        models_found = re.findall(r"(?<![A-Za-z0-9])[A-Za-z]{0,3}\d{3,}[A-Za-z0-9#*\-]*(?:\([A-Za-z0-9]+\))?", seg)
        for cand in models_found:
            cu = cand.upper()
            if cu in ("KG",) or re.fullmatch(r"20\d{2}", cu):
                continue
            mdl = cand
            break
        if not mdl:
            mm2 = re.search(r"型号\s*[:：]?\s*([A-Za-z0-9#*\-（）()]{2,20})", seg)
            if mm2:
                mdl = mm2.group(1)
        # name: Chinese token right before qty or after model (excluding 送货单/开/做 etc.)
        name = ""
        before_qty = seg[: m_qty.start()]
        after_model = before_qty.split(mdl, 1)[1] if mdl and mdl in before_qty else before_qty
        clean_nm = re.sub(r"[给帮按按着送做开一张台的~要买卖货发下单编号单]+", " ", after_model)
        cn_runs = re.findall(r"[一-龥]{2,10}", clean_nm)
        for r in reversed(cn_runs):
            if r in ("送货", "送货车", "对账", "客户", "购货", "今天", "明天", "指定", "报价", "成交"):
                continue
            name = r
            break
        items.append({"model": mdl, "name": name, "qty": qty, "spec": spec, "kg": kg, "price": price, "note": ""})
    return items


def _parse_items_llm(llm_call: Callable, msg: str) -> dict[str, Any] | None:
    if not llm_call:
        return None
    try:
        prompt = (
            "从下面的客户开单/销售需求中提取 JSON（只输出 JSON，不要 markdown 代码块）："
            '{"unit":"客户简称或null","order_date":"YYYY-MM-DD或null","items":[{"model":"型号或空串","name":"品名或空串","qty":数量数字,"spec":每件规格KG数字或null,"kg":总KG数字或null,"price":用户明确给的单价数字或null}]}。'
            "注意：用户没写单价时 price 必须为 null，绝不猜价；5吨换5000KG。\n需求原文：\n" + msg[:1200]
        )
        r = llm_call(prompt)
        txt = (r.get("content") if isinstance(r, dict) else str(r)) or ""
        m = re.search(r"\{[\s\S]*\}", txt)
        if m:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                return obj
    except Exception:
        return None
    return None


