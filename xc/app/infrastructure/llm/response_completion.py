"""Decode provider JSON envelopes and retain explicit completion evidence."""

import json
import re
from functools import partial
from typing import Any

from xcagi_core import (
    completion_is_incomplete as completion_is_incomplete,
)
from xcagi_core import (
    normal_finish_reason as normal_finish_reason,
)
from xcagi_core import (
    required_model_capabilities as required_model_capabilities,
)
from xcagi_core import (
    termination_reason as termination_reason,
)
from xcagi_core import (
    unique_json_object,
)

unique_model_pairs = partial(unique_json_object, message="Duplicate JSON object key")

# 模型偶尔在 JSON 字符串值里输出裸控制字符（\x00-\x1f），json.loads 会直接拒绝。
_BARE_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def strict_json_loads(raw: str | bytes | bytearray) -> Any:
    """Reject ambiguous keys and non-finite numbers at model protocol boundaries."""

    parsed = json.loads(raw, object_pairs_hook=unique_model_pairs)
    json.dumps(parsed, allow_nan=False)
    return parsed


def sanitize_model_json(raw: str) -> str:
    """清洗模型输出中的裸控制字符，保留换行与制表符，避免合法计划被误拒。"""
    return _BARE_CONTROL_CHARS.sub("", raw)


def load_model_json(raw: str) -> Any:
    """严格 JSON 优先；失败时用 json-repair 容忍模型常见截断/尾逗号。"""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        try:
            from json_repair import loads as repair_loads
        except ImportError:
            return None
        try:
            return repair_loads(raw)
        except (ValueError, TypeError):
            return None


def model_payload(response_data: dict[str, Any]) -> tuple[Any, str]:
    """返回（解析后的 JSON, 原始正文）；不校验业务结构。"""
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, ""
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None, ""
    raw = str(message.get("content") or "").strip()
    if not raw:
        return None, ""
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return load_model_json(sanitize_model_json(raw)), raw


def provider_supports_streaming(provider: Any) -> bool:
    return callable(getattr(provider, "stream_chat_completion", None)) and bool(
        getattr(provider, "supports_streaming", True)
    )
