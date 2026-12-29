# Standalone copy of app/application/employee_runtime/config_v2_adapter.py.
# Refresh with: python scripts/dev/mods_ssot.py project-employees
"""将前端 employee_config_v2 富结构翻译为 employee_executor 可消费的配置。"""

from __future__ import annotations

import copy
from typing import Any

def needs_executor_translation(v2: dict[str, Any]) -> bool:
    return (
        'identity' in _mapping(v2)
        or 'collaboration' in _mapping(v2)
        or 'management' in _mapping(v2)
        or 'commerce' in _mapping(v2)
        or 'workflow_employees' in _mapping(v2)
        or _mapping(v2, 'perception', 'vision').get('enabled') is not None
        or _mapping(v2, 'perception', 'document').get('enabled') is not None
        or _mapping(v2, 'perception', 'audio').get('enabled') is not None
        or _mapping(v2, 'perception', 'data_input').get('enabled') is not None
        or _mapping(v2, 'perception', 'event_listener').get('enabled') is not None
        or _mapping(v2, 'cognition', 'agent').get('role') is not None
        or _mapping(v2, 'cognition', 'agent').get('behavior_rules') is not None
        or _mapping(v2, 'cognition', 'agent').get('few_shot_examples') is not None
        or bool(_mapping(v2, 'actions', 'voice_output').get('enabled'))
    )


def _mapping(value: Any, *path: str) -> dict[str, Any]:
    for key in path:
        if not isinstance(value, dict):
            return {}
        value = value.get(key)
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _stripped_items(items: Any) -> list[str]:
    return [text for item in items if (text := str(item).strip())]


def _truthy_enabled(obj: Any) -> bool:
    return bool(_mapping(obj).get("enabled"))


def _infer_perception_type(perc: dict[str, Any]) -> str | None:
    perc = _mapping(perc)
    explicit = _text(perc.get("type")).lower()
    if explicit in ("web_rankings", "ai_model_rankings"):
        return None
    for key, mode in (("document", "document"), ("vision", "image")):
        if _truthy_enabled(perc.get(key)):
            return mode
    return None if explicit else "text"


def _fields(row, labels):
    return [f"{label}: {text}" for key, label in labels if (text := _text(row.get(key)))]


def _block(title: str, lines: list[str], separator: str = "\n") -> str:
    return f"【{title}】\n" + separator.join(lines) if lines else ""


def _format_behavior_rules(rules: Any) -> str:
    lines = []
    for i, item in enumerate(rules if isinstance(rules, list) else (), 1):
        if isinstance(item, dict):
            name = _text(item.get("name") or item.get("rule_id"))
            desc = _text(item.get("description") or item.get("text"))
            item = ": ".join(filter(None, (name, desc)))
        if isinstance(item, str) and item.strip():
            lines.append(f"{i}. {item.strip()}")
    return _block("行为约束", lines)


def _format_few_shot(examples: Any) -> str:
    lines = []
    for i, ex in enumerate(examples if isinstance(examples, list) else (), 1):
        if isinstance(ex, str) and ex.strip():
            lines.append(f"示例{i}: {ex.strip()}")
        elif isinstance(ex, dict):
            chunk = _fields(ex, (("input", "输入"), ("output", "输出"), ("explanation", "说明")))
            if chunk:
                lines.append(f"示例{i}:\n" + "\n".join(chunk))
    return _block("少样本示例", lines, "\n\n")


def _compose_role_block(role: Any) -> str:
    role = _mapping(role)
    parts = _fields(role, (("name", "名称"), ("persona", "人格"), ("tone", "语气")))
    exp = role.get("expertise")
    if isinstance(exp, list) and exp:
        parts.append("专长: " + ", ".join(_stripped_items(exp)))
    return _block("角色设定", parts)


def _merge_system_prompt(agent: dict[str, Any]) -> str:
    blocks = (
        _compose_role_block(agent.get("role")),
        _format_behavior_rules(agent.get("behavior_rules")),
        _format_few_shot(agent.get("few_shot_examples")),
        _text(agent.get("system_prompt")),
    )
    return "\n\n".join(filter(None, blocks)) or "你是智能员工助手"


def _ensure_cognition_agent_shape(cognition: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(_mapping(cognition))
    if isinstance(out.get("agent"), dict):
        agent = dict(out["agent"])
    else:
        model = out.pop("model", None)
        out.pop("reasoning_mode", None)
        agent = {
            "system_prompt": out.pop("system_prompt", None),
            "model": model if isinstance(model, dict) else {
                "provider": "auto", "model_name": "auto", "max_tokens": 4000,
            },
        }
    agent["system_prompt"] = _merge_system_prompt(agent)
    out["agent"] = agent
    return out


def _normalize_actions(actions: Any) -> dict[str, Any]:
    out = copy.deepcopy(_mapping(actions))
    handlers = list(out.get("handlers") or []) or ["echo"]
    if _truthy_enabled(out.get("voice_output")) and "voice_output" not in handlers:
        handlers.append("voice_output")
    out["handlers"] = handlers
    return out


def translate_v2_to_executor_config(v2: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(v2, dict):
        return {}
    out = copy.deepcopy(v2)
    perc = dict(_mapping(out, "perception"))
    if (inferred := _infer_perception_type(perc)) is not None:
        perc["type"] = inferred
    out["perception"] = perc
    mem = out.get("memory")
    out["memory"] = copy.deepcopy(mem) if isinstance(mem, dict) else {"type": "session"}
    out["cognition"] = _ensure_cognition_agent_shape(out.get("cognition", {}))
    out["actions"] = _normalize_actions(out.get("actions"))
    return out


__all__ = ["needs_executor_translation", "translate_v2_to_executor_config"]
