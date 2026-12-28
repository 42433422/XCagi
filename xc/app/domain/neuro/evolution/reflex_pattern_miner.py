"""从最近的路由决策挖掘反射候选。导出仅供审核，不直接改变路由。"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xcagi_core import mine_reflexes, reflex_signature

from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_iso as _now_utc_iso

logger = logging.getLogger(__name__)

_DEFAULT_LOG_PATH = Path("routing_decisions.jsonl")
_DEFAULT_SCAN_LIMIT = 500  # 最近 N 条日志
_MIN_OCCURRENCES = 3  # 模式最少出现次数
_MIN_CONFIDENCE = 0.8  # 路由一致性最低置信度


@dataclass
class MinedPattern:
    """挖掘出的反射模式。"""

    text_signature: str  # 文本签名（关键词组合）
    suggested_processor: str  # 建议的处理器类型
    occurrence_count: int = 0  # 出现次数
    confidence: float = 0.0  # 路由一致性置信度
    avg_latency_ms: float = 0.0  # 平均延迟
    sla_hit_rate: float = 0.0  # SLA 命中率
    success_rate: float = 0.0  # 成功率
    examples: list[str] = field(default_factory=list)  # 示例文本
    metadata: dict[str, Any] = field(default_factory=dict)


def _extract_signature(text: str) -> str:
    return reflex_signature(text) if text else ""


class ReflexPatternMiner:
    """按最近的日志窗口、最少样本数和路由一致性筛选反射候选。"""

    def __init__(
        self,
        log_path: Path | str = _DEFAULT_LOG_PATH,
        scan_limit: int = _DEFAULT_SCAN_LIMIT,
        min_occurrences: int = _MIN_OCCURRENCES,
        min_confidence: float = _MIN_CONFIDENCE,
    ) -> None:
        self._log_path = Path(log_path)
        self._scan_limit = max(scan_limit, 10)
        self._min_occurrences = max(min_occurrences, 2)
        self._min_confidence = max(min_confidence, 0.5)

    def mine(self) -> list[MinedPattern]:
        """Return qualifying patterns in stable descending occurrence order."""
        patterns = mine_reflexes(
            self._read_recent_records(), self._min_occurrences, self._min_confidence
        )
        return [
            MinedPattern(*fields, metadata={"processor_distribution": counts})
            for *fields, counts in patterns
        ]

    def _read_recent_records(self) -> list[dict[str, Any]]:
        """读取最近的日志记录。"""
        if not self._log_path.exists():
            return []

        try:
            lines = self._log_path.read_text(encoding="utf-8").strip().splitlines()
        except RECOVERABLE_ERRORS:
            logger.debug("Failed to read %s", self._log_path, exc_info=True)
            return []

        if len(lines) > self._scan_limit:
            lines = lines[-self._scan_limit :]
        records: list[dict[str, Any]] = []
        for line in lines:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
            except RECOVERABLE_ERRORS:
                continue

        return records

    def get_stats(self) -> dict[str, Any]:
        records = self._read_recent_records()
        return {
            "log_path": str(self._log_path),
            "log_exists": self._log_path.exists(),
            "records_scanned": len(records),
            "min_occurrences": self._min_occurrences,
            "min_confidence": self._min_confidence,
        }

    def export_to_kb(self, kb_root: Path | None = None, *, min_confidence: float = 0.9) -> int:
        """按独立置信度门槛导出带时间戳的候选文件，返回写入数量。"""
        if kb_root is None:
            kb_root = Path(__file__).resolve().parents[4] / "XCAGI" / "kb"

        patterns_dir = kb_root / "patterns"
        try:
            patterns_dir.mkdir(parents=True, exist_ok=True)
        except RECOVERABLE_ERRORS:
            logger.debug("Failed to create patterns dir %s", patterns_dir, exc_info=True)
            return 0

        mined = self.mine()
        exported = 0
        timestamp = _now_utc_iso()

        for pattern in mined:
            if pattern.confidence < min_confidence:
                continue

            entry = {
                "created_at": timestamp,
                "kind": "mined_reflex",
                "metadata": {
                    "source": "reflex_pattern_miner",
                    "occurrence_count": pattern.occurrence_count,
                    "avg_latency_ms": pattern.avg_latency_ms,
                    "sla_hit_rate": pattern.sla_hit_rate,
                    "success_rate": pattern.success_rate,
                    "processor_distribution": pattern.metadata.get("processor_distribution", {}),
                },
                "pattern": f"mined_reflex::{pattern.suggested_processor}",
                "schema_version": 1,
                "summary": (
                    f"挖掘出的反射模式：签名={pattern.text_signature}，"
                    f"建议处理器={pattern.suggested_processor}，"
                    f"出现={pattern.occurrence_count}次，置信度={pattern.confidence:.2f}"
                ),
            }

            sig_hash = hash(pattern.text_signature) & 0xFFFFFFFF
            filename = f"{timestamp.replace(':', '').replace('+', 'Z')}-mined-{sig_hash:08x}.json"
            filepath = patterns_dir / filename

            try:
                filepath.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
                exported += 1
            except RECOVERABLE_ERRORS:
                logger.debug("Failed to write %s", filepath, exc_info=True)

        if exported > 0:
            logger.info(
                "ReflexPatternMiner 导出 %d 个模式到 %s（阈值=%.2f）",
                exported,
                patterns_dir,
                min_confidence,
            )

        return exported


_miner: ReflexPatternMiner | None = None


def get_reflex_pattern_miner() -> ReflexPatternMiner:
    """获取全局 ``ReflexPatternMiner`` 单例。"""
    global _miner
    if _miner is None:
        _miner = ReflexPatternMiner()
    return _miner


def reset_reflex_pattern_miner() -> None:
    """重置单例（测试用）。"""
    global _miner
    _miner = None
