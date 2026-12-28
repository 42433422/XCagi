"""SQLite 外发队列：原子领取、超时/未发出恢复、回执留痕（与桌面泵直连）。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from . import store

MAX_ATTEMPTS = 3
STALE_SENDING_SEC = 150.0
RETRY_COOLDOWN_SEC = 20.0


def _clean_files(files: list[str] | None) -> list[str]:
    out = []
    for f in files or []:
        s = str(f or "").strip()
        if s and Path(s).is_file():
            out.append(s)
    return out


def _recover(conn, uid: int) -> None:
    now = store.now()
    rows = conn.execute(
        "SELECT id, status, attempts, updated_at, error FROM outbox WHERE status IN ('sending','failed')"
    ).fetchall()
    for r in rows:
        age = now - float(r["updated_at"] or 0)
        if r["status"] == "sending":
            if age > STALE_SENDING_SEC:
                if int(r["attempts"] or 0) < MAX_ATTEMPTS and age <= 86400:
                    conn.execute(
                        "UPDATE outbox SET status='pending', next_try=0, updated_at=? WHERE id=?",
                        (now, r["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE outbox SET status='failed', done_at=?, error='超时未确认，已停自动重发', updated_at=? WHERE id=?",
                        (now, now, r["id"]),
                    )
        elif r["status"] == "failed":
            err = str(r["error"] or "")
            if (
                "未发出" in err
                and int(r["attempts"] or 0) < MAX_ATTEMPTS
                and age > RETRY_COOLDOWN_SEC
                and age <= 86400
            ):
                conn.execute(
                    "UPDATE outbox SET status='pending', next_try=0, updated_at=? WHERE id=?",
                    (now, r["id"]),
                )


def enqueue(
    user_id: int,
    target: str,
    text: str,
    files: list[str] | None = None,
    source: str = "wuxinghua",
) -> dict[str, Any]:
    t = str(target or "").strip()
    if not t:
        return {"ok": False, "error": "缺少外发目标联系人"}
    clean_files = _clean_files(files)
    item_id = uuid.uuid4().hex[:16]
    ts = store.now()
    with store.closing_connect(user_id) as conn:
        conn.execute(
            "INSERT INTO outbox(id,target,text,files_json,status,attempts,next_try,created_at,updated_at,source) "
            "VALUES(?,?,?,?, 'pending', 0, 0, ?, ?, ?)",
            (item_id, t, str(text or ""), json.dumps(clean_files, ensure_ascii=False), ts, ts, source),
        )
    return {"ok": True, "id": item_id, "files": clean_files}


def outbox_owns(user_id: int, item_id: str) -> bool:
    if not item_id:
        return False
    with store.closing_connect(user_id) as conn:
        row = conn.execute("SELECT 1 FROM outbox WHERE id=?", (str(item_id),)).fetchone()
        return row is not None


def outbox_claim(user_id: int) -> dict | None:
    with store._LOCK:
        conn = store.connect(user_id)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _recover(conn, user_id)
            row = conn.execute(
                "SELECT * FROM outbox WHERE status='pending' AND next_try<=? ORDER BY created_at ASC LIMIT 1",
                (store.now(),),
            ).fetchone()
            if not row:
                conn.commit()
                return None
            now = store.now()
            conn.execute(
                "UPDATE outbox SET status='sending', attempts=attempts+1, updated_at=? WHERE id=? AND status='pending'",
                (now, row["id"]),
            )
            conn.commit()
            return {
                "id": row["id"],
                "target": row["target"],
                "text": row["text"],
                "files": json.loads(row["files_json"] or "[]"),
                "status": "sending",
                "attempts": int(row["attempts"] or 0) + 1,
                "source": row["source"],
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def outbox_ack(user_id: int, item_id: str, ok: bool, detail: str = "", error: str = "") -> dict[str, Any]:
    now = store.now()
    with store._LOCK:
        conn = store.connect(user_id)
        try:
            row = conn.execute("SELECT * FROM outbox WHERE id=?", (str(item_id),)).fetchone()
            if not row:
                conn.commit()
                return {"ok": False, "error": "outbox item not found in pack", "not_found": True}
            status = "sent" if ok else "failed"
            next_try = 0.0 if ok else now + RETRY_COOLDOWN_SEC
            conn.execute(
                "UPDATE outbox SET status=?, done_at=?, updated_at=?, next_try=?, error=? WHERE id=?",
                (status, now if ok else 0.0, now, next_try, "" if ok else str(error or detail or "")[:300], item_id),
            )
            conn.execute(
                "INSERT INTO receipts(item_id,target,ok,detail,error,ts) VALUES(?,?,?,?,?,?)",
                (str(item_id), row["target"], 1 if ok else 0, str(detail or "")[:500], str(error or "")[:500], now),
            )
            conn.commit()
            return {"ok": True, "id": item_id, "status": status}
        finally:
            conn.close()


def outbox_status(user_id: int, limit: int = 20) -> dict[str, Any]:
    with store.closing_connect(user_id) as conn:
        rows = conn.execute(
            "SELECT id,target,status,attempts,created_at,done_at,error,files_json,source FROM outbox ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        counts = {}
        for r in conn.execute("SELECT status, COUNT(*) AS n FROM outbox GROUP BY status").fetchall():
            counts[r["status"]] = r["n"]
        receipts = conn.execute(
            "SELECT item_id,target,ok,detail,error,ts FROM receipts ORDER BY seq DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return {
        "ok": True,
        "counts": counts,
        "recent": [
            {
                "id": r["id"],
                "target": r["target"],
                "status": r["status"],
                "attempts": r["attempts"],
                "done_at": r["done_at"],
                "error": r["error"],
                "files": json.loads(r["files_json"] or "[]"),
            }
            for r in rows
        ],
        "receipts": [dict(r) for r in receipts],
    }


def retry_failed(user_id: int, item_ids: list[str] | None = None) -> dict[str, Any]:
    now = store.now()
    ids = []
    with store.closing_connect(user_id) as conn:
        rows = conn.execute(
            "SELECT id FROM outbox WHERE status IN ('failed','sending') ORDER BY created_at DESC LIMIT 10"
        ).fetchall()
        allow = set(item_ids) if item_ids else None
        for r in rows:
            if allow is not None and r["id"] not in allow:
                continue
            conn.execute(
                "UPDATE outbox SET status='pending', attempts=0, next_try=0, done_at=0, updated_at=? WHERE id=?",
                (now, r["id"]),
            )
            ids.append(r["id"])
    return {"ok": True, "queued_ids": ids}
