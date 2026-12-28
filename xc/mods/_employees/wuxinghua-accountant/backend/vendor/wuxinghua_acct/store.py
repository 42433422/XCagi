"""账号隔离 SQLite 存储与确定性金额工具（不修改用户原始文件）。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_D2 = Decimal("0.01")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    row_hash TEXT PRIMARY KEY,
    unit TEXT NOT NULL,
    model_number TEXT NOT NULL DEFAULT '',
    norm_model TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    specification REAL,
    price REAL NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    basis TEXT NOT NULL,
    source_file TEXT NOT NULL DEFAULT '',
    source_sheet TEXT NOT NULL DEFAULT '',
    source_row INTEGER NOT NULL DEFAULT 0,
    source_date TEXT NOT NULL DEFAULT '',
    price_label TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_unit_model ON products(unit, norm_model);
CREATE INDEX IF NOT EXISTS idx_products_unit_name ON products(unit, name);
CREATE TABLE IF NOT EXISTS shipment_items (
    row_hash TEXT PRIMARY KEY,
    unit TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    biz_date TEXT,
    order_no TEXT NOT NULL DEFAULT '',
    qty REAL,
    spec REAL,
    kg REAL,
    price REAL,
    amount REAL,
    note TEXT NOT NULL DEFAULT '',
    is_return INTEGER NOT NULL DEFAULT 0,
    sheet TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    source_row INTEGER NOT NULL DEFAULT 0,
    anomaly TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ship_unit ON shipment_items(unit, biz_date);
CREATE TABLE IF NOT EXISTS statements (
    file_hash TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    filename TEXT NOT NULL,
    mtime REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    order_no TEXT PRIMARY KEY,
    request_id TEXT UNIQUE NOT NULL,
    unit TEXT NOT NULL,
    contact_person TEXT NOT NULL DEFAULT '',
    order_date TEXT NOT NULL,
    items_json TEXT NOT NULL,
    total_qty REAL NOT NULL,
    total_kg REAL NOT NULL,
    total_amount REAL NOT NULL,
    status TEXT NOT NULL,
    dn_file TEXT NOT NULL DEFAULT '',
    ledger_file TEXT NOT NULL DEFAULT '',
    ledger_sheet TEXT NOT NULL DEFAULT '',
    ledger_rows TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    confirmed_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS entries (
    entry_key TEXT PRIMARY KEY,
    unit TEXT NOT NULL,
    kind TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    order_no TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    qty REAL,
    spec REAL,
    kg REAL,
    price REAL,
    amount REAL NOT NULL,
    method TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    target_sheet TEXT NOT NULL DEFAULT '',
    target_row INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_unit ON entries(unit, biz_date);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    text TEXT NOT NULL,
    files_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    done_at REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'wuxinghua',
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS receipts (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    target TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL
);
"""


def data_root(user_id: int | str) -> Path:
    base = os.environ.get("XCAGI_DATA_DIR") or os.path.join(str(Path.home()), ".xcagi", "data")
    p = Path(base) / "wuxinghua-accountant" / f"u_{int(user_id)}"
    p.mkdir(parents=True, exist_ok=True)
    return p


def desktop_output_dir() -> Path:
    """员工处理微信文件后的产物目录（默认桌面「五星花会计输出」，测试用 WUXINGHUA_DESKTOP_OUT_DIR 覆盖）。"""
    override = os.environ.get("WUXINGHUA_DESKTOP_OUT_DIR")
    base = Path(override).expanduser() if override else Path.home() / "Desktop" / "五星花会计输出"
    base.mkdir(parents=True, exist_ok=True)
    return base


def copy_to_desktop(src: str | Path, prefix: str = "") -> Path:
    src_p = Path(src)
    out_dir = desktop_output_dir()
    dst = out_dir / f"{prefix}{src_p.name}"
    if dst.resolve() != src_p.resolve():
        shutil.copy2(src_p, dst)
    return dst


def append_desktop_receipt(user_id: int, title: str, text: str = "") -> Path:
    """微信发送封锁期间，把来件处理结果追加写入桌面回执文本，便于本机查看。"""
    p = desktop_output_dir() / f"微信来件处理回执_u{int(user_id)}.txt"
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with p.open("a", encoding="utf-8") as f:
        f.write(f"[{stamp}] {title}\n")
        if text:
            f.write(str(text) + "\n")
        f.write("\n")
    return p


def connect(user_id: int | str) -> sqlite3.Connection:
    d = data_root(user_id)
    path = d / "acct.db"
    with _LOCK:
        conn = sqlite3.connect(str(path), timeout=20.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.executescript(_SCHEMA)
        return conn


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def row_hash(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:28]


def dec(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0.00")
    try:
        return Decimal(str(value)).quantize(_D2, rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal("0.00")


def d2(value: Any) -> float:
    return float(dec(value))


def fmt_money(value: Any) -> str:
    return f"{dec(value):,.2f}"


def get_kv(user_id: int | str, key: str, default: Any = None) -> Any:
    with _LOCK, closing_connect(user_id) as conn:
        row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except (ValueError, TypeError):
            return default


def set_kv(user_id: int | str, key: str, value: Any) -> None:
    raw = json.dumps(value, ensure_ascii=False)
    with _LOCK:
        conn = connect(user_id)
        try:
            conn.execute(
                "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, raw),
            )
            conn.commit()
        finally:
            conn.close()


class closing_connect:
    def __init__(self, user_id: int | str):
        self.uid = user_id
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        self.conn = connect(self.uid)
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if self.conn is not None:
            if exc_type is None:
                try:
                    self.conn.commit()
                except sqlite3.Error:
                    pass
            self.conn.close()
        return False


_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_UNITS_SMALL = ["", "拾", "佰", "仟"]
_UNITS_BIG = ["", "万", "亿", "万亿"]


def _four_to_cn(n: int) -> str:
    if n == 0:
        return ""
    s = str(n)
    out = []
    zero_pending = False
    for i, ch in enumerate(s):
        d = int(ch)
        pos = len(s) - 1 - i
        if d == 0:
            zero_pending = True
        else:
            if zero_pending and out:
                out.append("零")
            out.append(_DIGITS[d] + _UNITS_SMALL[pos])
            zero_pending = False
    return "".join(out)


def rmb_upper(value: Any) -> str:
    """人民币金额大写（精确到分）。"""
    val = dec(value)
    if val < 0:
        return "负" + rmb_upper(-val)
    if val == 0:
        return "零元整"
    cents = int((val * 100).to_integral_value())
    yuan = cents // 100
    jiao = (cents % 100) // 10
    fen = cents % 10
    parts = []
    if yuan > 0:
        groups = []
        g = yuan
        while g > 0:
            groups.append(g % 10000)
            g //= 10000
        big = []
        zero_between = False
        for idx in range(len(groups) - 1, -1, -1):
            gv = groups[idx]
            if gv == 0:
                zero_between = True
                continue
            if big and (zero_between or gv < 1000):
                if big[-1] != "零":
                    big.append("零")
            big.append(_four_to_cn(gv) + _UNITS_BIG[idx])
            zero_between = False
        parts.append("".join(big) + "元")
    if jiao == 0 and fen == 0:
        parts.append("整")
    else:
        if jiao:
            parts.append(_DIGITS[jiao] + "角")
        elif yuan > 0 and fen:
            parts.append("零")
        if fen:
            parts.append(_DIGITS[fen] + "分")
    return "".join(parts)


def now() -> float:
    return time.time()
