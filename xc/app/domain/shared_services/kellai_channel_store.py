"""客来来模块与小X共用的渠道凭据库：元数据落私有 JSON，密钥入系统钥匙串。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xcagi_core import write_private

from app.desktop_runtime.desktop_runtime_paths import ensure_desktop_dirs
from app.domain.shared_services import kellai_binding_store as wallet
from app.domain.shared_services.kellai_credentials import KellaiCredentialError
from app.utils.path_io.json_records import canonical_digest as evidence_hash
from app.utils.process_lock import exclusive_file_lock

DOUYIN_URL = "https://www.douyin.com"
_ACCOUNT_RE = re.compile(r"[a-zA-Z0-9_.-]{3,64}")
_SLUG_RE = re.compile(r"[a-zA-Z0-9_-]{16,128}")
_PARTITION_RE = re.compile(r"persist:douyin-[a-f0-9]{16,64}")
_ENTRY_RE = re.compile(r"[a-z0-9_]{3,64}")

PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "douyin", "name": "抖音", "method": "qr",
        "description": "扫码登录抖音接待号，自动保存登录凭据并用于全自动接待",
        "fields": [],
    },
    {
        "id": "wechat", "name": "微信", "method": "local",
        "description": "接入本机已登录微信，复用小X微信自动回复名单",
        "fields": [],
    },
    {
        "id": "wechat_mp", "name": "微信公众号", "method": "form",
        "description": "保存公众号开发凭据，供后续消息接入复用",
        "fields": [
            {"key": "app_id", "label": "AppID", "secret": False},
            {"key": "app_secret", "label": "AppSecret", "secret": True},
        ],
    },
    {
        "id": "wecom", "name": "企业微信", "method": "form",
        "description": "保存企业微信自建应用凭据",
        "fields": [
            {"key": "corp_id", "label": "企业 ID", "secret": False},
            {"key": "agent_id", "label": "AgentID", "secret": False},
            {"key": "secret", "label": "应用 Secret", "secret": True},
        ],
    },
    {
        "id": "douyin_open", "name": "抖音开放平台", "method": "form",
        "description": "保存抖音开放平台应用凭据",
        "fields": [
            {"key": "client_key", "label": "ClientKey", "secret": False},
            {"key": "client_secret", "label": "ClientSecret", "secret": True},
        ],
    },
    {
        "id": "webhook", "name": "通用 Webhook", "method": "form",
        "description": "保存回调地址与验证令牌",
        "fields": [
            {"key": "url", "label": "回调地址 URL", "secret": False},
            {"key": "token", "label": "验证 Token", "secret": True},
        ],
    },
)
_PRESET_MAP = {item["id"]: item for item in PRESETS}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _scope_hash(scope: tuple[str, str, str]) -> str:
    return evidence_hash(list(scope))


def _store_path() -> Path:
    root = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))["root"]
    path = root / "config" / "kellai-channels.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _locked():
    with exclusive_file_lock(str(_store_path()) + ".lock", blocking=True, reject_symlink=True):
        yield


def _read() -> dict[str, Any]:
    path = _store_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "accounts": {}}
    except (OSError, ValueError):
        raise KellaiCredentialError("渠道凭据记录不可读") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), dict):
        raise KellaiCredentialError("渠道凭据记录格式无效")
    return raw


def _write(state: dict[str, Any]) -> None:
    write_private(_store_path(), json.dumps(state, ensure_ascii=False))


def _public_record(entry_id: str, record: dict[str, Any]) -> dict[str, Any]:
    source = record.get("source") if record.get("source") in ("kellai", "xiaox") else "kellai"
    public = record.get("public") if isinstance(record.get("public"), dict) else {}
    return {
        "entry_id": entry_id,
        "type": record.get("type", ""),
        "name": record.get("name", ""),
        "source": source,
        "used_by_xiaox": bool(record.get("used_by_xiaox")),
        "account_label": record.get("account_label", ""),
        "public": public,
        "self_only": bool(record.get("self_only")),
        "connected": bool(record.get("connected", True)),
        "running": bool(record.get("running")),
        "has_credential": bool(record.get("credential_ref")),
        "updated_at": record.get("updated_at", ""),
        "created_at": record.get("created_at", ""),
    }


def list_channels(scope: tuple[str, str, str]) -> list[dict[str, Any]]:
    with _locked():
        bucket = _read()["accounts"].get(_scope_hash(scope), {})
    items = [
        _public_record(entry_id, rec)
        for entry_id, rec in bucket.items()
        if isinstance(rec, dict) and _ENTRY_RE.fullmatch(entry_id)
    ]
    items.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return items


def overview(scope: tuple[str, str, str]) -> dict[str, Any]:
    return {"presets": list(PRESETS), "channels": list_channels(scope)}


def _upsert(scope: tuple[str, str, str], entry_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    with _locked():
        state = _read()
        bucket = state["accounts"].setdefault(_scope_hash(scope), {})
        old = bucket.get(entry_id) or {}
        now = _now()
        rec = {
            **old,
            **patch,
            "source": old.get("source") or patch.get("source") or "kellai",
            "created_at": old.get("created_at") or now,
            "updated_at": now,
        }
        bucket[entry_id] = rec
        _write(state)
        return _public_record(entry_id, rec)


def _secret_ref(scope: tuple[str, str, str], entry_id: str) -> str:
    return hashlib.sha256(f"channel-secret:{_scope_hash(scope)}:{entry_id}".encode()).hexdigest()


def save_form(
    scope: tuple[str, str, str],
    channel_type: str,
    fields: dict[str, Any],
    *,
    source: str = "kellai",
) -> dict[str, Any]:
    preset = _PRESET_MAP.get(channel_type)
    if not preset or preset["method"] != "form":
        raise ValueError("该渠道不支持表单凭据接入")
    if not isinstance(fields, dict):
        raise ValueError("渠道凭据格式无效")
    public: dict[str, str] = {}
    for spec in preset["fields"]:
        value = fields.get(spec["key"])
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 512:
            raise ValueError(f"请填写完整的{spec['label']}")
        if not spec["secret"]:
            public[spec["key"]] = value.strip()
    identity = next(iter(public.values()), "")
    entry_id = f"{channel_type}_{evidence_hash([channel_type, identity])[:12]}"
    ref = _secret_ref(scope, entry_id)
    label = public.get("app_id") or public.get("corp_id") or public.get("client_key") or public.get("url") or ""
    return _upsert(scope, entry_id, {
        "type": channel_type,
        "name": preset["name"],
        "source": source,
        "account_label": label,
        "public": public,
        "credential_ref": ref,
        "connected": True,
        "running": False,
    })


def save_douyin(
    scope: tuple[str, str, str],
    *,
    account_number: str,
    profile: str,
    nickname: str,
    partition: str,
    cookie_backup: bool = False,
) -> dict[str, Any]:
    if not _ACCOUNT_RE.fullmatch(account_number or "") or not _SLUG_RE.fullmatch(profile or ""):
        raise ValueError("抖音接待号或主页标识无效，请重新扫码登录")
    if not _PARTITION_RE.fullmatch(partition or ""):
        raise ValueError("抖音登录分区无效")
    ref = _secret_ref(scope, "douyin") if cookie_backup else ""
    wallet.save_browser_account(
        scope, DOUYIN_URL, account_number,
        owner_profile=profile, owner_number=account_number,
        self_only=True, partition=partition,
    )
    return _upsert(scope, "douyin", {
        "type": "douyin",
        "name": "抖音接待号",
        "source": "kellai",
        "used_by_xiaox": True,
        "account_label": nickname or account_number,
        "public": {"account_number": account_number, "nickname": nickname},
        "profile": profile,
        "partition": partition,
        "self_only": True,
        "credential_ref": ref,
        "connected": True,
    })


def record_xiaox_douyin(
    scope: tuple[str, str, str],
    *,
    account_number: str,
    profile: str,
    owner_number: str,
    alias: str = "",
) -> None:
    if not _ACCOUNT_RE.fullmatch(account_number or "") or not _SLUG_RE.fullmatch(profile or ""):
        return
    entry_id = "douyin"
    with _locked():
        existing = dict(_read()["accounts"].get(_scope_hash(scope), {}).get(entry_id) or {})
    patch: dict[str, Any] = {
        "type": "douyin",
        "name": "抖音接待号",
        "source": existing.get("source") or "xiaox",
        "used_by_xiaox": True,
        "profile": existing.get("profile") or profile,
        "self_only": bool(existing.get("self_only", owner_number == account_number)),
        "connected": True,
    }
    if not existing:
        patch.update(
            account_label=alias or account_number,
            public={"account_number": account_number, "nickname": alias},
        )
    _upsert(scope, entry_id, patch)


def wechat_sync(
    scope: tuple[str, str, str],
    *,
    source: str,
    allowlist_count: int,
    running: bool,
) -> dict[str, Any]:
    count = max(0, min(int(allowlist_count or 0), 10000))
    return _upsert(scope, "wechat", {
        "type": "wechat",
        "name": "微信",
        "source": source if source in ("kellai", "xiaox") else "kellai",
        "used_by_xiaox": True if running else source == "xiaox",
        "account_label": f"本机微信 · 接待名单 {count} 个",
        "public": {"allowlist_count": count},
        "connected": True,
        "running": bool(running),
    })


def remove(scope: tuple[str, str, str], entry_id: str) -> None:
    if not _ENTRY_RE.fullmatch(entry_id or ""):
        raise ValueError("渠道记录标识无效")
    with _locked():
        state = _read()
        bucket = state["accounts"].get(_scope_hash(scope), {})
        bucket.pop(entry_id, None)
        _write(state)
    if entry_id == "douyin":
        wallet.save_browser_account(scope, DOUYIN_URL, None)
