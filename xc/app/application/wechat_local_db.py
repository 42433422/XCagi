"""本机微信 4.x 本地库只读兜底：截屏/OCR 失效时直接从 SQLCipher 数据库读取最新来信。"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import pwd
import shutil
import struct
import tempfile
import time
from concurrent.futures import Future
from pathlib import Path
from threading import Lock, Thread
from typing import Any

from app.utils.operational_errors import BOUNDARY_ERRORS


def _real_home() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # noqa: BLE001 - 仅路径推断兜底
        return os.path.expanduser("~")


def _candidate_roots() -> list[Path]:
    env = os.environ.get("XCAGI_WECHAT_DB_ROOT", "").strip()
    if env and os.path.isdir(env):
        return [Path(env)]
    base = Path(_real_home()) / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    try:
        roots = (p / "db_storage" for p in base.iterdir() if not p.name.startswith("."))
        return sorted((p for p in roots if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    except FileNotFoundError:
        return []


# As in experience_readback, a blocked macOS prompt keeps its slot without
# delaying shutdown. Paths and results belong exclusively to the caller.
_discovery_slot = Lock()


def _discover(budget: float) -> list[Path]:
    deadline = time.monotonic() + budget
    pending: Future[list[Path]] = Future()

    def scan():
        try:
            pending.set_result(_candidate_roots())
        except BOUNDARY_ERRORS as exc:
            pending.set_exception(exc)
        finally:
            _discovery_slot.release()

    if budget <= 0 or not _discovery_slot.acquire(timeout=budget):
        raise TimeoutError
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError
        Thread(target=scan, daemon=True, name="wechat-directory").start()
    except BOUNDARY_ERRORS:
        _discovery_slot.release()
        raise
    return pending.result(timeout=max(0, deadline - time.monotonic()))


def _directory_source():
    from app.application.tool_execution_deadline import remaining_invocation_seconds

    keys = _load_keys()
    root = None
    if keys:
        budget = remaining_invocation_seconds(10) / 2  # Leave time to settle the original receipt.
        try:
            roots = _discover(budget)
        except (PermissionError, TimeoutError) as exc:
            denied = isinstance(exc, PermissionError)
            detail = "访问被系统拒绝" if denied else "访问等待超时"
            return None, {}, {
                "ok": False, "items": [], "total": 0,
                "code": "WECHAT_DIRECTORY_DENIED" if denied else "WECHAT_DIRECTORY_TIMEOUT",
                "error": f"微信数据目录{detail}，未执行查询。请检查 macOS 的目录访问提示和应用授权。",
            }
        root = _resolve_root(keys, roots)
    if not root:
        return None, {}, {"ok": False, "error": "微信数据库或密钥未配置", "items": [], "total": 0}
    return root, keys, None


def _load_keys() -> dict[str, str]:
    candidates = [
        os.environ.get("XCAGI_WECHAT_DB_KEYS", "").strip(),
        os.path.join(_real_home(), ".xcagi", "wechat-db-keys.json"),
        os.path.join(_real_home(), "Library/Application Support/XCAGI/wechat-db-keys.json"),
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict) and isinstance(data.get("keys"), dict):
            data = data["keys"]
        if isinstance(data, dict):
            out = {
                str(k).replace("\\", "/").lstrip("/"): str(v).lower()
                for k, v in data.items()
                if isinstance(v, str) and len(v) == 64
            }
            if out:
                return out
    return {}


_snapshot_lock = Lock()
_snapshot_base: str | None = None
_snapshot_cache: dict[str, tuple[tuple[int, ...], str]] = {}
_snapshot_seq: dict[str, int] = {}


def _cleanup_snapshots() -> None:
    global _snapshot_base
    if _snapshot_base:
        shutil.rmtree(_snapshot_base, ignore_errors=True)
        _snapshot_base = None


atexit.register(_cleanup_snapshots)


def _snapshot_base_dir() -> Path:
    global _snapshot_base
    if _snapshot_base is None or not os.path.isdir(_snapshot_base):
        _snapshot_base = tempfile.mkdtemp(prefix="xcagi-wx-snap-")
    return Path(_snapshot_base)


def _rewrite_wal_checksums(wal: bytes, page_size: int) -> bytes:
    """把微信 WAL 帧校验和改写为标准「密文页字节」校验和。

    微信客户端写入的 WAL 帧校验和基于明文页，SQLCipher 打开副本时会判定帧校验失败并
    忽略整套 WAL；帧密文本身仍可由同一 dbkey 正常解密，只需在临时副本里重算校验和。
    """
    buf = bytearray(wal)
    magic = struct.unpack(">I", buf[:4])[0]
    # 校验计算按 magic 声明的字节序读取 32 位字，结果按 SQLite WAL 格式大端写回。
    fmt = "<II" if magic == 0x377F0682 else ">II"

    def cksum(data: bytes | bytearray, s0: int, s1: int) -> tuple[int, int]:
        for i in range(0, len(data), 8):
            x0, x1 = struct.unpack(fmt, bytes(data[i : i + 8]))
            s0 = (s0 + x0 + s1) & 0xFFFFFFFF
            s1 = (s1 + x1 + s0) & 0xFFFFFFFF
        return s0, s1

    s0, s1 = cksum(buf[:24], 0, 0)
    frame_size = 24 + page_size
    off = 32
    while off + frame_size <= len(buf):
        s0, s1 = cksum(buf[off : off + 8], s0, s1)
        s0, s1 = cksum(buf[off + 24 : off + frame_size], s0, s1)
        struct.pack_into(">II", buf, off + 16, s0, s1)
        off += frame_size
    return bytes(buf)


def _snapshot_for_wal(path: Path, signature: tuple[int, ...]) -> Path | None:
    """为带未合并 WAL 的加密库生成已修正校验和的临时副本；源库保持只读不动。"""
    cache_key = str(path)
    with _snapshot_lock:
        cached = _snapshot_cache.get(cache_key)
        if cached and cached[0] == signature and os.path.isfile(cached[1]):
            return Path(cached[1])
        try:
            db_bytes = path.read_bytes()
            wal_bytes = Path(str(path) + "-wal").read_bytes()
            db_st, wal_st = path.stat(), Path(str(path) + "-wal").stat()
        except OSError:
            return None
        if (db_st.st_size, db_st.st_mtime_ns, wal_st.st_size, wal_st.st_mtime_ns) != signature:
            return None
        if len(wal_bytes) < 32:
            return None
        page_size = struct.unpack(">I", wal_bytes[8:12])[0]
        if page_size < 512 or page_size > 65536 or len(wal_bytes) < 32 + 24 + page_size:
            return None
        fixed_wal = _rewrite_wal_checksums(wal_bytes, page_size)
        base = _snapshot_base_dir()
        seq = _snapshot_seq.get(cache_key, 0) + 1
        _snapshot_seq[cache_key] = seq
        snap_dir = base / f"{hashlib.sha1(cache_key.encode()).hexdigest()[:10]}-{seq}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_db = snap_dir / "snap.db"
        snap_db.write_bytes(db_bytes)
        Path(str(snap_db) + "-wal").write_bytes(fixed_wal)
        old = cached[1] if cached else None
        _snapshot_cache[cache_key] = (signature, str(snap_db))
        if old:
            shutil.rmtree(Path(old).parent, ignore_errors=True)
        return snap_db


def _connect(root: Path, rel: str, keys: dict[str, str]):
    key = keys.get(rel)
    path = root / rel
    if not key or not path.is_file():
        return None
    try:
        import sqlcipher3

        target: Path | None = None
        wal_path = Path(str(path) + "-wal")
        if wal_path.is_file():
            for _ in range(3):
                try:
                    db_st, wal_st = path.stat(), wal_path.stat()
                except OSError:
                    break
                if wal_st.st_size <= 32:
                    break
                sig = (db_st.st_size, db_st.st_mtime_ns, wal_st.st_size, wal_st.st_mtime_ns)
                target = _snapshot_for_wal(path, sig)
                if target is not None:
                    break
        conn = (
            sqlcipher3.connect(str(target), timeout=2)
            if target is not None
            else sqlcipher3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        )
        conn.execute(f"PRAGMA key = \"x'{key}'\"")
        conn.execute("PRAGMA cipher_compatibility=4")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=2000")
        return conn
    except Exception:  # noqa: BLE001 - 数据库被占用或依赖缺失时返回无数据
        return None


def _table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def _decode_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if raw[:4] == b"\x28\xb5\x2f\xfd":
            try:
                import zstandard

                raw = zstandard.ZstdDecompressor().decompress(raw, max_output_size=4 * 1024 * 1024)
            except Exception:  # noqa: BLE001
                return ""
        try:
            value = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ""
    return str(value or "").strip()


def _resolve_root(keys: dict[str, str], roots: list[Path]) -> Path | None:
    for root in roots:
        conn = _connect(root, "contact/contact.db", keys)
        if conn is None:
            continue
        try:
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            return root
        except Exception:  # noqa: BLE001 - 该账号库与本机密钥不匹配
            continue
        finally:
            conn.close()
    return None


def _match_contacts(contacts: list[str], root: Path, keys: dict[str, str]) -> list[dict[str, str]]:
    conn = _connect(root, "contact/contact.db", keys)
    if conn is None:
        return []
    try:
        rows = conn.execute("SELECT username, remark, nick_name FROM contact").fetchall()
    finally:
        conn.close()
    wanted = [c.strip().lower() for c in contacts if str(c or "").strip()]
    if not wanted:
        return []
    matched: list[dict[str, str]] = []
    seen: set[str] = set()
    for talker, remark, nick in rows:
        u = str(talker or "").strip()
        if not u or u in seen:
            continue
        names = {str(remark or "").strip().lower(), str(nick or "").strip().lower(), u.lower()}
        if not any(w in names for w in wanted):
            continue
        seen.add(u)
        matched.append({"talker": u, "name": str(remark or "").strip() or str(nick or "").strip() or u})
    return matched


_inbox_diagnostic_logger = logging.getLogger(__name__)
_inbox_diagnostic_lock = Lock()
_inbox_diagnostic_last: tuple[Any, ...] | None = None
_inbox_diagnostic_at = 0.0


def _inbox_diagnostic_emit(counts: dict[str, Any]) -> None:
    global _inbox_diagnostic_last, _inbox_diagnostic_at
    try:
        if not counts["requested"]:
            return
        fields = ("requested", "matched", "groups", "sources_available", "group_sources_available",
                  "rows_read", "group_rows_read", "nontext_filtered", "empty_filtered",
                  "self_filtered", "unknown_sender_seen", "incoming", "newest_group_age_bucket",
                  "source_failures", "reason")
        signature = tuple(counts[key] for key in fields)
        now = time.monotonic()
        with _inbox_diagnostic_lock:
            if _inbox_diagnostic_last is not None and (
                signature == _inbox_diagnostic_last or now - _inbox_diagnostic_at < 15
            ):
                return
            _inbox_diagnostic_last = signature
            _inbox_diagnostic_at = now
        _inbox_diagnostic_logger.info(
            "wechat_inbox_counts requested=%d matched=%d groups=%d sources=%d group_sources=%d rows=%d group_rows=%d nontext=%d empty=%d self=%d unknown_sender=%d incoming=%d group_age=%s source_failures=%d reason=%s",
            *signature,
        )
    except BOUNDARY_ERRORS:  # Diagnostic failure must not affect message delivery.
        return


def _inbox_age_bucket(seen: int, now: int) -> str:
    if seen <= 0:
        return "none"
    age = now - seen
    if age < -10:
        return "future"
    if age <= 60:
        return "under_1m"
    if age <= 300:
        return "under_5m"
    if age <= 3600:
        return "under_1h"
    return "over_1h"


def read_recent_incoming(contacts: list[str], limit: int = 30) -> dict[str, Any]:
    """返回指定联系人/群最近来信（含历史片段），供桌面端自动回复兜底轮询。"""
    counts = dict.fromkeys(("requested", "matched", "groups", "sources_available", "group_sources_available",
                           "rows_read", "group_rows_read", "nontext_filtered", "empty_filtered",
                           "self_filtered", "unknown_sender_seen", "incoming", "source_failures"), 0)
    counts.update(requested=len(contacts), newest_group_age_bucket="none", reason="no_source")
    root, keys, error = _directory_source()
    if error:
        counts["reason"] = error.get("code", "no_source")
        _inbox_diagnostic_emit(counts)
        return error
    matched = _match_contacts(contacts, root, keys)
    counts["matched"] = len(matched)
    counts["groups"] = sum("@chatroom" in row["talker"] for row in matched)
    counts["reason"] = "no_match"
    if not matched:
        _inbox_diagnostic_emit(counts)
        return {"ok": True, "items": []}
    self_wxid = root.parent.name.rsplit("_", 1)[0]
    shard_names = ["message/message_0.db", "message/message_1.db"]
    shards = [(rel, _connect(root, rel, keys)) for rel in shard_names]
    items: list[dict[str, Any]] = []
    counts["sources_available"] = sum(conn is not None for _, conn in shards)
    newest_group_ts = 0
    try:
        for contact in matched:
            talker = contact["talker"]
            # 微信表名固定为 Msg_<md5(会话标识)>，仅用于定位本地表，不作安全用途。
            table = "Msg_" + hashlib.md5(talker.encode("utf-8"), usedforsecurity=False).hexdigest()
            is_group = "@chatroom" in talker
            for rel, conn in shards:
                if conn is None or not _table_exists(conn, table):
                    continue
                if is_group:
                    counts["group_sources_available"] += 1
                try:
                    id_rows = conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall()
                    rowid_name = {int(r[0]): str(r[1] or "") for r in id_rows}
                    # 表名只可能是 32 位十六进制摘要，仍做一次标识符约束后再拼接。
                    if len(table) != 36 or any(ch not in "0123456789abcdef" for ch in table[4:]):
                        continue
                    rows = conn.execute(
                        "SELECT local_id, local_type, create_time, real_sender_id, message_content "
                        "FROM [" + table + "] ORDER BY create_time DESC, local_id DESC LIMIT ?",
                        (max(limit, 20),),
                    ).fetchall()
                except Exception:  # noqa: BLE001
                    counts["source_failures"] += 1
                    continue
                counts["rows_read"] += len(rows)
                if is_group:
                    counts["group_rows_read"] += len(rows)
                    for metadata_row in rows:
                        try:
                            newest_group_ts = max(newest_group_ts, int(metadata_row[2] or 0))
                        except BOUNDARY_ERRORS:
                            pass
                history: list[tuple[int, int, str]] = []
                parsed: list[dict[str, Any]] = []
                for row in reversed(rows):
                    local_id, local_type, create_time, sender_id, content = row
                    sender = rowid_name.get(int(sender_id or 0), "")
                    if not sender:
                        counts["unknown_sender_seen"] += 1
                    text = _decode_text(content)
                    if not text:
                        counts["empty_filtered"] += 1
                        continue
                    try:
                        if int(local_type or 0) != 1:
                            counts["nontext_filtered"] += 1
                            continue
                    except (TypeError, ValueError):
                        counts["nontext_filtered"] += 1
                        continue
                    hline = f"{'我' if sender == self_wxid else '对方'}：{text}"
                    history.append((int(create_time or 0), int(local_id or 0), hline))
                    if sender == self_wxid:
                        counts["self_filtered"] += 1
                        continue
                    parsed.append(
                        {
                            "contact": contact["name"],
                            "username": talker,
                            "verified_peer": sender if not is_group and sender == talker and len(text) <= 600 else "",
                            "receiving_account": self_wxid,
                            "text": text[:600],
                            "local_id": int(local_id or 0),
                            "create_time": int(create_time or 0),
                            "is_group": is_group,
                            "history": [h[2] for h in history[-8:]],
                            "shard": rel,
                        }
                    )
                items.extend(parsed[-limit:])
    finally:
        for _rel, conn in shards:
            if conn is not None:
                conn.close()
    items.sort(key=lambda x: (x["create_time"], x["local_id"]))
    try:
        counts.update(incoming=len(items), newest_group_age_bucket=_inbox_age_bucket(newest_group_ts, int(time.time())),
                      reason="incoming" if items else "no_source" if not counts["sources_available"] else "no_incoming")
        _inbox_diagnostic_emit(counts)
    except BOUNDARY_ERRORS:  # Do not block existing delivery on diagnostic processing.
        pass
    return {"ok": True, "items": items}


def _load_directory(root: Path, keys: dict[str, str]) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    contacts: dict[str, tuple[str, str]] = {}
    conn = _connect(root, "contact/contact.db", keys)
    if conn is not None:
        try:
            for username, remark, nick in conn.execute(
                "SELECT username, remark, nick_name FROM contact"
            ).fetchall():
                u = str(username or "").strip()
                if u:
                    contacts[u] = (str(remark or "").strip(), str(nick or "").strip())
        except Exception:  # noqa: BLE001
            pass
        finally:
            conn.close()
    titles: dict[str, str] = {}
    conn = _connect(root, "session/session.db", keys)
    if conn is not None:
        try:
            if _table_exists(conn, "SessionNoContactInfoTable"):
                for username, title in conn.execute(
                    "SELECT username, session_title FROM SessionNoContactInfoTable"
                ).fetchall():
                    u = str(username or "").strip()
                    if u:
                        titles[u] = str(title or "").strip()
        except Exception:  # noqa: BLE001
            pass
        finally:
            conn.close()
    return contacts, titles


def _display_name(
    username: str, contacts: dict[str, tuple[str, str]], titles: dict[str, str]
) -> tuple[str, str, str]:
    remark, nick = contacts.get(username, ("", ""))
    name = remark or nick or titles.get(username, "") or username
    return name, remark, nick


def list_chats(limit: int = 100, include_hidden: bool = True, query: str = "") -> dict[str, Any]:
    """列出本机微信会话列表（好友与群聊），按最近会话时间倒序。"""
    root, keys, error = _directory_source()
    if error:
        return error
    conn = _connect(root, "session/session.db", keys)
    if conn is None:
        return {"ok": False, "error": "无法打开微信会话库", "items": [], "total": 0}
    try:
        if not _table_exists(conn, "SessionTable"):
            return {"ok": False, "error": "微信会话表不存在", "items": [], "total": 0}
        rows = conn.execute(
            "SELECT username, unread_count, is_hidden, last_timestamp, sort_timestamp, summary "
            "FROM SessionTable ORDER BY sort_timestamp DESC, last_timestamp DESC"
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读取微信会话失败：{exc}", "items": [], "total": 0}
    finally:
        conn.close()
    contacts, titles = _load_directory(root, keys)
    needle = str(query or "").strip().lower()
    items: list[dict[str, Any]] = []
    for username, unread, hidden, last_ts, sort_ts, summary in rows:
        uname = str(username or "").strip()
        if not uname:
            continue
        if not include_hidden and int(hidden or 0):
            continue
        name, remark, nick = _display_name(uname, contacts, titles)
        if needle and not any(
            needle in value.lower() for value in (name, uname, remark, nick)
        ):
            continue
        items.append(
            {
                "username": uname,
                "name": name,
                "remark": remark,
                "nick_name": nick,
                "is_group": "@chatroom" in uname,
                "unread_count": int(unread or 0),
                "hidden": bool(hidden),
                "last_timestamp": int(last_ts or sort_ts or 0),
                "summary": _decode_text(summary)[:300],
            }
        )
    total = len(items)
    size = max(1, min(int(limit or 100), 500))
    return {"ok": True, "items": items[:size], "total": total}


def list_groups(limit: int = 100, query: str = "") -> dict[str, Any]:
    """列出本机微信全部群聊（含群名、成员数、未读数与最近会话时间）。"""
    root, keys, error = _directory_source()
    if error:
        return error
    conn = _connect(root, "contact/contact.db", keys)
    if conn is None:
        return {"ok": False, "error": "无法打开微信联系人库", "items": [], "total": 0}
    try:
        rows = conn.execute(
            "SELECT username, remark, nick_name FROM contact "
            "WHERE username LIKE '%@chatroom' AND COALESCE(delete_flag, 0) = 0"
        ).fetchall()
        member_counts: dict[str, int] = {}
        try:
            if _table_exists(conn, "chat_room") and _table_exists(conn, "chatroom_member"):
                for uname, cnt in conn.execute(
                    "SELECT cr.username, COUNT(cm.member_id) FROM chat_room cr "
                    "LEFT JOIN chatroom_member cm ON cm.room_id = cr.id GROUP BY cr.username"
                ).fetchall():
                    key = str(uname or "").strip()
                    if key:
                        member_counts[key] = int(cnt or 0)
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读取微信群聊失败：{exc}", "items": [], "total": 0}
    finally:
        conn.close()
    session_map: dict[str, tuple[int, int, str]] = {}
    sconn = _connect(root, "session/session.db", keys)
    if sconn is not None:
        try:
            if _table_exists(sconn, "SessionTable"):
                for username, unread, last_ts, summary in sconn.execute(
                    "SELECT username, unread_count, last_timestamp, summary FROM SessionTable"
                ).fetchall():
                    u = str(username or "").strip()
                    if u:
                        session_map[u] = (
                            int(unread or 0),
                            int(last_ts or 0),
                            _decode_text(summary)[:300],
                        )
        except Exception:  # noqa: BLE001
            pass
        finally:
            sconn.close()
    contacts, titles = _load_directory(root, keys)
    needle = str(query or "").strip().lower()
    items: list[dict[str, Any]] = []
    for username, remark, nick in rows:
        uname = str(username or "").strip()
        if not uname:
            continue
        name, rmk, nk = _display_name(uname, contacts, titles)
        if not rmk and remark:
            rmk = str(remark or "").strip()
        if not nk and nick:
            nk = str(nick or "").strip()
        if needle and not any(needle in value.lower() for value in (name, uname, rmk, nk)):
            continue
        unread, last_ts, summary = session_map.get(uname, (0, 0, ""))
        items.append(
            {
                "username": uname,
                "name": name,
                "remark": rmk,
                "nick_name": nk,
                "is_group": True,
                "member_count": member_counts.get(uname, 0),
                "unread_count": unread,
                "last_timestamp": last_ts,
                "summary": summary,
            }
        )
    items.sort(key=lambda x: (-int(x["last_timestamp"] or 0), x["name"]))
    total = len(items)
    size = max(1, min(int(limit or 100), 500))
    return {"ok": True, "items": items[:size], "total": total}
