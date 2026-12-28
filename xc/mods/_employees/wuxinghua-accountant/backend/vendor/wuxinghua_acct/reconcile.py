"""客户对账单（Word）解析、滚动勾稽校验、多版本口径对比与追问。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import ingest, store

_CUR_MONTH_RE = re.compile(r"^(?:20)?26年(?:\d{1,2}月|元月)$")


def load_statements(user_id: int, source_dir: str | None = None) -> list[dict[str, Any]]:
    base = source_dir or store.get_kv(user_id, "source_dir", "")
    paths: list[Path] = []
    if base and Path(base).is_dir():
        b = Path(base)
        sdir = b / "26已打印对账单" if (b / "26已打印对账单").is_dir() else b
        paths = sorted(p for p in sdir.glob("*.docx") if not p.name.startswith("~$"))
    out = []
    with store.closing_connect(user_id) as conn:
        for p in paths:
            try:
                fh = store.sha256_file(p)
                row = conn.execute("SELECT payload FROM statements WHERE file_hash=?", (fh,)).fetchone()
                if row:
                    out.append(json.loads(row["payload"]))
                else:
                    parsed = ingest.parse_docx_statement(p)
                    conn.execute(
                        "INSERT OR REPLACE INTO statements(file_hash,path,filename,mtime,payload) VALUES(?,?,?,?,?)",
                        (fh, str(p), p.name, p.stat().st_mtime, json.dumps(parsed, ensure_ascii=False)),
                    )
                    out.append(parsed)
            except Exception:
                continue
    return out


def match_statements(stmts: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    q = re.sub(r"\s+", "", str(query or ""))
    q_short = q.replace("李总", "").replace("家私", "").replace("电视柜", "")
    scored = []
    for s in stmts:
        fn = s["filename"]
        score = 0
        if q and q in fn:
            score = 100
        elif q_short and len(q_short) >= 2 and q_short in fn:
            score = 90
        else:
            bigrams = {q_short[i : i + 2] for i in range(max(0, len(q_short) - 1))}
            hits = sum(1 for bg in bigrams if bg in fn)
            if hits >= 1 and len(q_short) >= 2:
                score = hits * 20
        if score:
            scored.append((score, s))
    scored.sort(key=lambda x: (-x[0], x[1]["is_copy"], x[1]["filename"]))
    return [s for _, s in scored]


def pick_period_statement(stmts: list[dict[str, Any]], prefer_latest_cutoff: bool = True) -> dict[str, Any] | None:
    if not stmts:
        return None
    prim = [s for s in stmts if not s["is_copy"]]
    pool = prim or stmts
    # prefer ones with body/total balance present and latest cutoff date
    pool.sort(key=lambda s: (s.get("cutoff_date") or "", len(s["rows"])), reverse=True)
    if prefer_latest_cutoff:
        return pool[0]
    return prim[0] if prim else pool[0]


def facts(st: dict[str, Any]) -> dict[str, Any]:
    rows = st["rows"]
    non_total = [r for r in rows if not r["is_total"]]
    total_rows = [r for r in rows if r["is_total"]]
    total_row = total_rows[-1] if total_rows else None

    monthly_cur = [r for r in non_total if _CUR_MONTH_RE.match(r["label"]) and r["debit"] is not None]
    cur_sum = store.d2(sum(r["debit"] or 0 for r in monthly_cur))

    receipt_rows = [r for r in non_total if r["is_receipt"] and (r["credit"] or 0) != 0]
    receipt_sum = store.d2(sum(r["credit"] or 0 for r in receipt_rows))

    extra_rows = [r for r in non_total if r["debit"] is not None and r["is_extra"]]
    tail_rows = [r for r in non_total if r["debit"] is not None and r["is_tail"]]
    tail_only = [r for r in tail_rows if not r["is_extra"] or "2-12" in r["label"]]

    # all non-total debit sum and cross-check vs total_row
    all_debit_sum = store.d2(sum(r["debit"] or 0 for r in non_total if r["debit"] is not None))

    # rolling balance audit on numeric balance cells
    running = None
    roll_issues = []
    for r in non_total:
        if r["balance"] is None:
            continue
        exp = (r["debit"] or 0) - (r["credit"] or 0) if running is None else running + (r["debit"] or 0) - (r["credit"] or 0)
        if abs(round(exp, 2) - round(r["balance"], 2)) > 0.02:
            roll_issues.append({"label": r["label"], "expected": store.d2(exp), "cell": store.d2(r["balance"]), "ri": r["ri"]})
        running = r["balance"]

    # last monthly balance cell (滚动期末 at last current-year month)
    last_m_bal = monthly_cur[-1]["balance"] if monthly_cur else None

    total_debit = total_row["debit"] if total_row else None
    total_credit = total_row["credit"] if total_row else None
    total_bal = total_row["balance"] if total_row else None
    recomputed_bal = store.d2((total_debit or all_debit_sum) - (total_credit if total_credit is not None else receipt_sum))

    return {
        "filename": st["filename"], "path": st["path"], "is_copy": st["is_copy"],
        "title_note": st["title_note"], "cutoff_text": st["cutoff_text"], "cutoff_date": st["cutoff_date"],
        "body_small": st["body_small"], "body_small_blank": st["body_small"] is None,
        "body_big_blank": st["body_big_blank"], "body_big_text": st["body_big_text"],
        "monthly_cur": monthly_cur, "cur_sum": cur_sum, "cur_count": len(monthly_cur), "last_m_bal": last_m_bal,
        "receipt_rows": receipt_rows, "receipt_sum": receipt_sum, "receipt_count": len(receipt_rows),
        "extra_rows": extra_rows, "tail_rows": tail_rows, "tail_only": tail_only,
        "all_debit_sum": all_debit_sum,
        "total_row": total_row, "total_debit": total_debit, "total_credit": total_credit, "total_bal": total_bal,
        "credit_total_blank": total_row is not None and total_credit is None and receipt_sum != 0,
        "recomputed_bal": recomputed_bal,
        "recomputed_matches_total": total_bal is not None and abs(recomputed_bal - total_bal) < 0.05,
        "roll_issues": roll_issues,
    }
