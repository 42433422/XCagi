"""小X发图、生图与表情包本地收藏。"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.utils.operational_errors import BOUNDARY_ERRORS
from app.utils.path_io.path_utils import get_app_data_dir

_IMAGE_DATA = re.compile(r"^data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$", re.S)
_VIDEO_DATA = re.compile(r"^data:video/(mp4|webm|quicktime);base64,(.+)$", re.S)
_IMAGE_SAVE = re.compile(r"(?:存|保存|收藏|收下|留着).{0,10}(?:表情包?|表情|图片?|图|照片)")
_VIDEO_SAVE = re.compile(
    r"(?:请|麻烦|帮我|给我|你){0,3}(?:存|保存|收藏|收下|留着)(?:一下|这|个|段|条|发来的|我的|我发的){0,3}"
    r"(?:视频|短片|影片)(?:吧|呀|啊|呗|[。！？!?\s])*"
)
_IMAGE_GENERATE = re.compile(
    r"(?:帮我|请|麻烦)?(?:生成|画|绘制|制作|做(?:一|1)?[张幅个份]?|来(?:一|1)?[张幅个]|整(?:一|1)?[张幅个])"
    r"[^。！？?!]{0,60}(?:图片|图|插画|头像|海报|表情包|表情)"
    r"|(?:帮我|请|麻烦)?(?:画|绘制)(?:一|个|张|幅|副|只|位)?[^。！？?!]{1,30}$"
)
_VIDEO_GENERATE = re.compile(
    r"(?:帮我|请|麻烦)?(?:生成|制作|做(?:一|1)?(?:个|段|条)?)"
    r"[^。！？?!]{0,60}(?:视频|短片|影片)"
)
_IMAGE_SEND = re.compile(r"(?:发|来|丢|整|给|要).{0,6}(?:表情包?|表情|图片?|图|照片)")
_VIDEO_SEND = re.compile(
    r"^(?:麻烦|请|帮我|给我|你|我想|我要){0,3}(?:发|来|丢|整|给|要|播放|放)(?:我|给我|一下|一个|一段|一条|个|段|条|保存的|收藏的|之前的|这|一){0,5}"
    r"(?:视频|短片|影片)(?:给我|吧|呀|啊|呗|看看|看一下|[。！？!?\s])*$"
)
_MAX_STICKER_BYTES = 8 * 1024 * 1024
_MAX_STICKERS = 200
_MAX_VIDEO_BYTES = 12 * 1024 * 1024
_MAX_VIDEOS = 50
_LOCK = threading.Lock()


def media_owner(context: dict[str, Any]) -> str:
    """The host supplies the sealed owner, never a caller-provided directory."""
    from app.infrastructure.auth.agent_mod_scope import primary_admin

    if not primary_admin(context):
        raise PermissionError("本机媒体需要当前管理员本人授权")
    market = context["_actor_authorization"]["market_authorization"]
    scope = [str(context["tenant_id"]), str(context["user_id"]), market["session_owner_id"]]
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _directory(video: bool, owner: str = "") -> Path:
    root = Path(get_app_data_dir())
    if owner:
        if not re.fullmatch(r"[0-9a-f]{64}", owner):
            raise PermissionError("无效的媒体归属")
        root = root / "chat-media" / owner
    return root / ("videos" if video else "stickers")


def _load_index(directory: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads((directory / "index.json").read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def detect_media_intent(
    message: str, *, has_image: bool = False, has_video: bool = False
) -> str | None:
    text = str(message or "").strip()
    if not text:
        return None
    # A video question can contain “我发的视频” or “画面”. Never turn it into an outbox action.
    if has_video:
        command = text.replace("[视频]", "").strip()
        if _VIDEO_SAVE.fullmatch(command):
            return "save_video"
        return "send_video" if _VIDEO_SEND.fullmatch(command) else None
    if _IMAGE_SAVE.search(text):
        return "save_sticker"
    if _VIDEO_SAVE.fullmatch(text):
        return "save_video"
    if _IMAGE_GENERATE.search(text):
        return "generate_image"
    if _VIDEO_GENERATE.search(text):
        return "generate_video"
    if _IMAGE_SEND.search(text):
        return "send_sticker"
    if _VIDEO_SEND.fullmatch(text):
        return "send_video"
    return None


def _decode_image(data_url: str) -> tuple[bytes, str] | None:
    if not isinstance(data_url, str):
        return None
    match = _IMAGE_DATA.match(data_url.strip())
    if not match:
        return None
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except (ValueError, TypeError):
        return None
    if not raw or len(raw) > _MAX_STICKER_BYTES:
        return None
    return raw, match.group(1).lower().replace("jpg", "jpeg")


def _encode_image(raw: bytes, mime: str) -> str:
    return f"data:image/{mime};base64,{base64.b64encode(raw).decode()}"


def _decode_video(data_url: str) -> tuple[bytes, str] | None:
    if not isinstance(data_url, str):
        return None
    match = _VIDEO_DATA.match(data_url.strip())
    if not match:
        return None
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except (ValueError, TypeError):
        return None
    if not raw or len(raw) > _MAX_VIDEO_BYTES:
        return None
    return raw, match.group(1).lower()


def _save(data_urls: list[str], note: str, video: bool, owner: str) -> list[dict[str, Any]]:
    saved: list[dict[str, Any]] = []
    with _LOCK:
        directory = _directory(video, owner)
        directory.mkdir(parents=True, exist_ok=True)
        entries = _load_index(directory)
        for url in data_urls[:4 if video else 8]:
            decoded = _decode_video(url) if video else _decode_image(url)
            if not decoded:
                continue
            raw, mime = decoded
            digest = hashlib.sha256(raw).hexdigest()
            ext = {"jpeg": "jpg", "quicktime": "mov"}.get(mime, mime)
            filename = f"{digest[:20]}.{ext}"
            path = directory / filename
            if not path.exists():
                path.write_bytes(raw)
            entry = next((item for item in entries if item.get("id") == digest[:20]), None)
            if entry is None:
                entry = {
                    "id": digest[:20],
                    "file": filename,
                    "mime": mime,
                    "note": note[:120],
                    "created_at": datetime.now(UTC).isoformat(),
                }
                entries.append(entry)
            elif note and note[:120] not in str(entry.get("note") or ""):
                entry["note"] = f"{entry.get('note', '')} {note}"[:120]
            saved.append(entry)
        limit = _MAX_VIDEOS if video else _MAX_STICKERS
        evicted, entries = entries[:-limit], entries[-limit:]
        temp = directory / "index.tmp"
        temp.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
        temp.replace(directory / "index.json")
        keep = {str(item.get("file")) for item in entries}
        for item in evicted:
            name = str(item.get("file") or "")
            if name not in keep and re.fullmatch(r"[0-9a-f]{20}\.(?:jpg|png|gif|webp|mp4|mov|webm)", name):
                (directory / name).unlink(missing_ok=True)
    return saved


def save_sticker_images(data_urls: list[str], note: str = "") -> list[dict[str, Any]]:
    return _save(data_urls, note, False, "")


def save_videos(data_urls: list[str], note: str = "") -> list[dict[str, Any]]:
    return _save(data_urls, note, True, "")


def _latest(video: bool, query: str = "", owner: str = "") -> str | None:
    needle = query.strip()
    with _LOCK:
        directory = _directory(video, owner)
        for entry in reversed(_load_index(directory)):
            if needle and needle not in str(entry.get("note") or "") and needle not in str(entry.get("id") or ""):
                continue
            path = directory / str(entry.get("file") or "")
            if path.parent != directory or path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > (_MAX_VIDEO_BYTES if video else _MAX_STICKER_BYTES):
                continue
            raw = path.read_bytes()
            if not raw or hashlib.sha256(raw).hexdigest()[:20] != entry.get("id"):
                continue
            mime = str(entry.get("mime") or ("mp4" if video else "png"))
            if not video:
                return _encode_image(raw, mime)
            return f"data:video/{mime};base64,{base64.b64encode(raw).decode()}"
    return None


def latest_sticker(query: str = "") -> str | None:
    return _latest(False, query)


def latest_video() -> str | None:
    return _latest(True)


def save_stickers_from_message(data_urls: list[str], message: str, *, owner: str = "") -> list[dict[str, Any]]:
    note = re.sub(r"^(?:帮我|请)?(?:存|保存|收藏|收下|留着)(?:一下)?(?:为|成|当)?(?:表情包?|表情)?", "", str(message or "")).strip()
    return _save(data_urls, note, False, owner)


def save_videos_from_message(data_urls: list[str], message: str, *, owner: str = "") -> list[dict[str, Any]]:
    note = re.sub(r"^(?:帮我|请)?(?:存|保存|收藏|收下|留着)(?:一下)?(?:为|成|当)?(?:视频|短片|影片)?", "", str(message or "")).strip()
    return _save(data_urls, note, True, owner)


def render_saved_media(reply: str, context: dict[str, Any], message: str) -> str:
    """Resolve the agent's local display choice only for the original, authorized requester."""
    target = {"![表情包](local:sticker)": False, "![视频](local:video)": True}.get(reply.strip())
    if target is None:
        return reply
    label = "视频" if target else "表情包"
    command = _VIDEO_SEND if target else _IMAGE_SEND
    if context.get("_local_admin_request") is not True or not command.fullmatch(message.strip()):
        return "未展示本机收藏。请在本机对话中明确指定要查看的收藏。"
    try:
        data = _latest(target, owner=media_owner(context))
    except OSError:
        return "当前无法读取本机收藏。"
    return f"![{label}]({data})" if data else f"当前账号未找到可显示的{label}。"


def _fetch_image_data_url(url: str) -> str | None:
    from urllib.parse import urljoin, urlsplit

    import urllib3

    from app.infrastructure.document_parsing.errors import DocumentSourceError
    from app.infrastructure.document_parsing.web_fetch import assert_public_http_url

    current = url.strip()
    for _ in range(4):
        try:
            address = assert_public_http_url(current)
        except DocumentSourceError:
            return None
        parsed = urlsplit(current)
        hostname = (parsed.hostname or "").encode("idna").decode("ascii")
        authority = f"[{hostname}]" if ":" in hostname else hostname
        if parsed.port is not None:
            authority = f"{authority}:{parsed.port}"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        pool = (
            urllib3.HTTPSConnectionPool(
                address,
                port=port,
                server_hostname=hostname,
                assert_hostname=hostname,
                cert_reqs="CERT_REQUIRED",
            )
            if parsed.scheme == "https"
            else urllib3.HTTPConnectionPool(address, port=port)
        )
        target = parsed.path or "/"
        if parsed.query:
            target += f"?{parsed.query}"
        try:
            with pool:
                response = pool.request(
                    "GET",
                    target,
                    timeout=urllib3.Timeout(connect=5, read=15),
                    redirect=False,
                    retries=False,
                    preload_content=False,
                    headers={"Host": authority, "User-Agent": "XCAGI/1.0"},
                )
                try:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location") or ""
                        if not location:
                            return None
                        current = urljoin(current, location)
                        continue
                    mime = str(response.headers.get("content-type") or "").split(";")[0].strip().lower()
                    if response.status != 200 or mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                        return None
                    raw = bytearray()
                    for chunk in response.stream(64 * 1024, decode_content=True):
                        raw.extend(chunk)
                        if len(raw) > _MAX_STICKER_BYTES:
                            return None
                    if not raw:
                        return None
                    return f"data:{mime};base64,{base64.b64encode(bytes(raw)).decode()}"
                finally:
                    response.close()
        except (urllib3.exceptions.HTTPError, OSError, ValueError):
            return None
    return None


def generate_images(context: dict[str, Any], prompt: str) -> tuple[list[str], str | None]:
    from app.application.market_llm.multimodal import safe_image_result_urls
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool

    seed = str(
        context.get("idempotency_key")
        or context.get("turn_id")
        or context.get("task_id")
        or uuid.uuid4()
    )
    request_id = "xiaox-image-" + hashlib.sha256(seed.encode()).hexdigest()[:28]
    try:
        result = execute_registered_workflow_tool(
            "image_generate",
            "generate",
            {
                "prompt": str(prompt or "").strip()[:2000],
                "client_request_id": request_id,
                "_runtime_context": context,
            },
        )
    except BOUNDARY_ERRORS as exc:  # 工具层可能因授权或供应商状态抛出，交给调用方转成聊天回复
        return [], type(exc).__name__
    if not isinstance(result, dict) or not result.get("success"):
        return [], str((result or {}).get("error") or (result or {}).get("message") or "生成失败")[:80]
    urls = safe_image_result_urls(result.get("images"))
    normalized = [
        url if url.startswith("data:image/") else (_fetch_image_data_url(url) or url)
        for url in urls
    ]
    return normalized, None if normalized else "没有返回图片"
