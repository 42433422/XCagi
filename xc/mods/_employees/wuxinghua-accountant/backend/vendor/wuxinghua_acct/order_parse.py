"""自然语言送货单明细解析（正则优先 + LLM JSON 辅助提取，绝不猜价）。"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_NAME_STOP = ("送货", "送货车", "对账", "客户", "购货", "今天", "明天", "指定", "报价", "成交", "单价", "规格", "金额", "数量", "订单", "日期", "备注", "标签", "净重", "配比", "比例", "检验", "生产")
_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9#*+\-/])(?:"
    r"[A-Za-z]{1,5}-?\d[A-Za-z0-9#*\-+]*(?:[（(][^\s（）()]{1,10}[）)])?(?:[:：][一-龥]{1,5})?"
    r"|\d{2,4}(?:-\d{1,4})+(?:[（(][^\s（）()]{1,10}[）)])?(?:[:：][一-龥]{1,5})?"
    r"|\d{3,4}[A-Za-z][A-Za-z0-9#*\-]*(?:[（(][^\s（）()]{1,10}[）)])?"
    r")"
)


def _blank_spans(text: str, spans: list[tuple[int, int]]) -> str:
    chars = list(text)
    for a, b in spans:
        for i in range(max(0, a), min(len(chars), b)):
            chars[i] = " "
    return "".join(chars)


def _clean_segment(seg: str) -> str:
    s = seg.strip()
    s = re.sub(r"^(?:第\s*[0-9一二三四五六七八九十]+\s*[行条个]?|[-•*·])\s*[:：]?\s*", "", s)
    # remove explicit date / order-no meta phrases so years don't become models
    s = re.sub(r"(?:日期|单号|订单编号)\s*[:：]?\s*\S+", " ", s)
    s = re.sub(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日?", " ", s)
    s = re.sub(r"(?<!\d)\d{1,2}\s*月\s*\d{1,2}\s*日", " ", s)
    return s.strip()


def _parse_segment(seg: str) -> dict[str, Any] | None:
    s = _clean_segment(seg)
    if not s:
        return None
    if ("多少" in s and "单价" not in s) or any(w in s for w in ("为什么", "怎么开", "模板是否")):
        return None

    spans: list[tuple[int, int]] = []
    m_p = re.search(
        r"单价\s*[:：]?\s*(\d+(?:\.\d+)?)|价格\s*[:：]?\s*(\d+(?:\.\d+)?)|@\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:元|块)\s*(?:/|每)?\s*(?:KG|kg|公斤|桶|件)?",
        s,
    )
    price = None
    if m_p:
        price = float(next(g for g in m_p.groups() if g is not None))
        spans.append(m_p.span())

    m_spec = re.search(
        r"规格\s*[:：]?\s*(\d+(?:\.\d+)?)|每桶\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)\s*/\s*桶|[×xX*]\s*(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)?",
        s,
    )
    spec = None
    if m_spec:
        spec = float(next(g for g in m_spec.groups() if g is not None))
        spans.append(m_spec.span())

    m_q = re.search(r"(\d+(?:\.\d+)?)\s*(桶|件)", s)
    qty = None
    unit_name = "件"
    kg = None
    if m_q:
        qty = float(m_q.group(1))
        unit_name = m_q.group(2)
        spans.append(m_q.span())
        # adjacent spec right after 桶/件, e.g. 1桶22KG or 1桶22
        tail_after_q = s[m_q.end():]
        m_adj = re.match(r"\s*(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)(?![\d.])", tail_after_q)
        if m_adj and spec is None:
            spec = float(m_adj.group(1))
            spans.append((m_q.end(), m_q.end() + m_adj.end()))
    else:
        m_kg = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)(?![\d.])", s)
        if m_kg:
            kg = float(m_kg.group(1))
            spans.append(m_kg.span())
        else:
            return None

    if m_q and spec is None:
        # total KG given alongside pieces/buckets, e.g. 2桶 50KG (not 规格)
        rest_for_kg = _blank_spans(s, spans)
        m_tot = re.search(r"(?:共|总)?\s*(\d+(?:\.\d+)?)\s*(?:KG|kg|公斤)", rest_for_kg)
        if m_tot and float(m_tot.group(1)) != qty:
            kg = float(m_tot.group(1))

    rest = _blank_spans(s, spans)
    if price is None and (m_q or kg is not None):
        # trailing bare price like "260-2 1桶×22KG 17"
        m_tail = re.search(r"\s(\d{1,3}(?:\.\d+)?)\s*(?:元)?\s*$", rest)
        if m_tail and float(m_tail.group(1)) not in (qty, spec):
            price = float(m_tail.group(1))
            a, b = m_tail.span(1)
            rest = rest[:a] + " " * (b - a) + rest[b:]

    mdl = ""
    m_mdl_explicit = re.search(r"型号\s*[:：]?\s*([A-Za-z0-9#*+\-（）()：:]{2,24})", s)
    if m_mdl_explicit:
        mdl = m_mdl_explicit.group(1).strip()
        spans.append(m_mdl_explicit.span())
        rest = _blank_spans(s, spans)
    else:
        for mm in _MODEL_RE.finditer(rest):
            cand = mm.group(0)
            cu = cand.upper()
            if cu in ("KG",) or re.fullmatch(r"20\d{2}", cu):
                continue
            mdl = cand.strip()
            spans.append(mm.span())
            rest = _blank_spans(s, spans)
            break
        if not mdl:
            # pure numeric model like 9804 followed by qty or Chinese name
            mm_num = re.search(r"(?<![\d.])(\d{3,4})(?=\s*$|\s*[一-龥])", rest)
            if mm_num and int(mm_num.group(1)) < 2020 and (m_q is None or mm_num.start(1) < m_q.start()):
                mdl = mm_num.group(1)
                a, b = mm_num.span(1)
                rest = rest[:a] + " " * (b - a) + rest[b:]

    if not mdl and qty is None and kg is None:
        return None
    # if a segment only had a date or qty without any model/name/spec hint and no 桶/件, ignore
    name = ""
    search_zone = rest
    if mdl:
        idx = rest.find(mdl)
        if idx >= 0:
            after = rest[idx + len(mdl):]
            before = rest[:idx]
            for zone in (after, before):
                cand_name = _extract_name(zone)
                if cand_name:
                    name = cand_name
                    break
    if not name:
        name = _extract_name(rest)

    if qty is None and kg is not None:
        qty_out = None
    else:
        qty_out = qty
    if not mdl and not name and qty_out is None:
        return None
    return {"model": mdl, "name": name, "qty": qty_out, "spec": spec, "kg": kg, "price": price, "unit_name": unit_name, "note": ""}


def _extract_name(zone: str) -> str:
    z = re.sub(r"规格\s*[:：]?\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:KG|kg|公斤|桶|件)", " ", zone)
    z = re.sub(r"[给帮按着送做开一张台的~要卖发货来出新再批拿用按和与跟把及或在为的]+", " ", z)
    for tok in re.findall(r"[A-Za-z0-9]*[一-龥][一-龥A-Za-z0-9]{1,18}", z):
        if any(stop in tok for stop in _NAME_STOP) or tok.endswith(("家私", "电视墙", "家具", "有限公司")):
            continue
        tok = tok.strip("的了")
        if len(tok) >= 2:
            return tok
    return ""


def _parse_items_regex(msg: str) -> list[dict[str, Any]]:
    s = str(msg or "").strip()
    g_price = None
    mp = re.search(r"单价\s*[:：]?\s*(\d+(?:\.\d+)?)", s)
    if mp:
        g_price = float(mp.group(1))
    s = re.sub(r"^.*?(?:送货单|开单|明细|订单|发货|出货)\s*[:：]\s*", "", s, count=1)
    items: list[dict[str, Any]] = []
    segs = re.split(r"[,，、;；\n]+|另外|再加|以及|还有", s)
    for seg in segs:
        it = _parse_segment(seg)
        if it and (it.get("model") or it.get("name")):
            if it.get("price") is None and g_price is not None:
                it["price"] = g_price
            items.append(it)
    return items


def parse_line_edits(msg: str) -> list[tuple[int, str, Any]]:
    """解析「第1行规格22，第2行规格24；第2行单价18」→ [(idx_1based, field, value), ...]"""
    edits: list[tuple[int, str, Any]] = []
    field_map = {"规格": "spec", "单价": "price", "数量": "qty", "桶数": "qty", "件数": "qty", "品名": "name", "型号": "model", "名称": "name"}
    pat = re.compile(r"第?\s*([0-9]+|[一二三四五六七八九十两])\s*(?:行|条|个|笔)?\s*(规格|单价|数量|桶数|件数|品名|型号|名称)\s*(?:改|调|换)?\s*(?:为|成|是|到|[:：=])?\s*([^\s，,。;；]+)")
    for m in pat.finditer(msg):
        idx_raw = m.group(1)
        idx = int(idx_raw) if idx_raw.isdigit() else _CN_NUM.get(idx_raw, 0)
        fld = field_map.get(m.group(2))
        val_raw = m.group(3).rstrip("。，,;；")
        if not idx or not fld:
            continue
        if fld in ("spec", "price", "qty"):
            vm = re.match(r"(\d+(?:\.\d+)?)", val_raw)
            if not vm:
                continue
            val = float(vm.group(1))
        else:
            val = val_raw
        edits.append((idx, fld, val))
    return edits


def parse_contact(msg: str) -> str | None:
    m = re.search(r"联系人\s*[:：]?\s*(?:改为|改成|是|为)?\s*([^\s，,。;；:：]+)", msg)
    if m and m.group(1) not in ("自动", "默认"):
        return m.group(1)
    return None


def parse_explicit_order_no(msg: str) -> str | None:
    m = re.search(r"订单编号\s*[:：]\s*([0-9A-Za-z\-]+)|单号\s*[:：]\s*(\d{2}-\d+[A-Z]?)", msg)
    if m:
        return (m.group(1) or m.group(2) or "").strip()
    m2 = re.search(r"(?<!\d)(\d{2}-\d{8,9}A)(?![A-Za-z0-9])", msg)
    return m2.group(1) if m2 else None


def _parse_items_llm(llm_call: Callable, msg: str) -> dict[str, Any] | None:
    if not llm_call:
        return None
    try:
        prompt = (
            "从下面的客户开单/销售需求中提取 JSON（只输出 JSON，不要 markdown 代码块）："
            '{"unit":"客户简称或null","order_date":"YYYY-MM-DD或null","items":[{"model":"型号或空串","name":"品名或空串","qty":数量数字,"spec":每件规格KG数字或null,"kg":总KG数字或null,"price":用户明确给的单价数字或null,"unit_name":"桶或件"}]}。'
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
