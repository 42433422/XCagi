"""员工感知规格值对象。

把 ``employee_config_v2.perception`` 翻译为「主类型 + 启用模态集合」。
运行时 PerceptionPipeline 据此决定对输入做 document/vision/audio/text 处理。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from xcagi_core import perception_options

from app.domain.employee.events import option_name

PERCEPTION_TEXT = "text"
PERCEPTION_DOCUMENT = "document"
PERCEPTION_IMAGE = "image"
PERCEPTION_AUDIO = "audio"


def _truthy_enabled(obj: Any) -> bool:
    return isinstance(obj, dict) and bool(obj.get("enabled"))


@dataclass(frozen=True)
class PerceptionSpec:
    type: str = PERCEPTION_TEXT
    modalities: tuple[str, ...] = field(default_factory=lambda: (PERCEPTION_TEXT,))

    def has(self, modality: str) -> bool:
        return modality in self.modalities

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> PerceptionSpec:
        raw = config.get("perception") if isinstance(config, dict) else None
        perc = raw if isinstance(raw, dict) else {}
        primary, modes = perception_options(
            option_name(str(perc.get("type") or "")),
            [_truthy_enabled(perc.get(key)) for key in ("document", "vision", "audio")],
        )
        return cls(primary, tuple(modes))


__all__ = [
    "PERCEPTION_AUDIO",
    "PERCEPTION_DOCUMENT",
    "PERCEPTION_IMAGE",
    "PERCEPTION_TEXT",
    "PerceptionSpec",
]
