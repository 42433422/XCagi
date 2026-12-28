"""Word 对账单解析与截止期识别（从 ingest 拆出以控制单文件体积门禁）。"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

_MONEY_RE = re.compile(r"^[\s￥¥]*[-+]?[\d,，]+(?:\.\d+)?[\s元]*$")


def num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s or not _MONEY_RE.match(s):
            return None
        try:
            return float(s.replace("￥", "").replace("¥", "").replace(",", "").replace("，", "").replace("元", "").strip())
        except ValueError:
            return None
    return None


def parse_docx_statement(path: str | Path) -> dict[str, Any]:
    import docx

    p = Path(path)
    doc = docx.Document(str(p))
    paras = [para.text.strip() for para in doc.paragraphs if para.text.strip()]
    title_note = paras[0] if paras and ("清零" in paras[0] or "尾" in paras[0] or "欠" not in paras[0][:3]) else ""
    cutoff_text = next((t for t in paras if "截止" in t and ("年" in t)), "")
    body_small = None
    body_big_text = ""
    body_big_blank = False
    for t in paras:
        if "小写" in t:
            m = re.search(r"小写[：:]\s*￥?\s*([-\d,，.]+)\s*元", t)
            if m:
                s = m.group(1).replace("，", "").replace(",", "")
                try:
                    body_small = float(s)
                except ValueError:
                    body_small = None
            else:
                m2 = re.search(r"[￥¥]\s*([\d,，]+\.?\d*)", t)
                if m2:
                    body_small = float(m2.group(1).replace("，", "").replace(",", ""))
        if "大写" in t and "元" in t:
            body_big_text = t
    joined_para = " ".join(paras)
    m_big = re.search(r"大写[：:]?\s*([^。]+?元[^。]*?)[。]", joined_para)
    if m_big:
        body_big_text = m_big.group(1).strip()
    if not body_big_text or not re.search(r"[壹贰叁肆伍陆柒捌玖拾佰仟万亿零]", body_big_text):
        body_big_blank = True

    rows_out: list[dict[str, Any]] = []
    header_cols = {"label": 0, "debit": 1, "credit": 2, "balance": 3}
    if doc.tables:
        tbl = doc.tables[0]
        hdr_cells = tbl.rows[0].cells
        for gi, cell in enumerate(hdr_cells):
            t = re.sub(r"\s+", "", cell.text)
            if "欠款金额" in t and "end_debit" not in header_cols:
                header_cols["debit"] = gi
                header_cols["end_debit"] = True  # type: ignore
            elif "收款金额" in t and "end_credit" not in header_cols:
                header_cols["credit"] = gi
                header_cols["end_credit"] = True  # type: ignore
            elif "期末" in t and "balance_set" not in header_cols:
                header_cols["balance"] = gi
                header_cols["balance_set"] = True  # type: ignore
        for ri, row in enumerate(tbl.rows):
            if ri == 0:
                continue
            gc = header_cols
            cells = row.cells
            if len(cells) <= max(gc["label"], gc["debit"]):
                continue
            label = re.sub(r"\s+", " ", cells[gc["label"]].text.strip())
            if not label:
                continue
            debit = num(cells[gc["debit"]].text) if gc["debit"] < len(cells) else None
            credit = num(cells[gc["credit"]].text) if gc["credit"] < len(cells) else None
            bal_txt = cells[gc["balance"]].text.strip() if gc["balance"] < len(cells) else ""
            balance = num(bal_txt)
            is_total = ("合计" in label) or ("合计金额" in label)
            is_receipt = (credit is not None and credit != 0 and debit is None) or (
                debit is None and bool(re.search(r"微转|对公|收款|转账", label)) and not is_total
            )
            is_tail = ("尾" in label and debit is not None) or ("2-12月" in label and debit is not None)
            is_extra = label.startswith("另加") or "往来账" in label[:8]
            rows_out.append({
                "ri": ri, "label": label, "debit": debit, "credit": credit, "balance": balance,
                "is_total": is_total, "is_receipt": is_receipt, "is_tail": is_tail, "is_extra": is_extra,
            })
    p_stat = parse_period_cutoff(cutoff_text)
    return {
        "path": str(p),
        "filename": p.name,
        "stem": p.stem,
        "is_copy": "副本" in p.name,
        "title_note": title_note,
        "cutoff_text": cutoff_text,
        "cutoff_date": p_stat.isoformat() if p_stat else "",
        "body_small": body_small,
        "body_big_text": body_big_text,
        "body_big_blank": body_big_blank,
        "rows": rows_out,
    }


def parse_period_cutoff(text: str) -> dt.date | None:
    m = re.search(r"截止\s*(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?", text or "")
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


