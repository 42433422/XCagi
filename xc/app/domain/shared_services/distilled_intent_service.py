"""
蒸馏模型意图识别服务

使用微调后的本地 BERT 模型进行意图识别，作为 DeepSeek API 的替代方案。
降低 API 调用成本，提高响应速度。

使用方式：
1. 训练蒸馏模型：python -m app.domain.shared_services.distillation_trainer --data distillation/training_data.jsonl --epochs 3
2. 启动服务时设置环境变量：USE_DISTILLED_MODEL=1
"""

import logging
import os
from typing import Any

from app.domain.shared_services.bert_intent_labels import (
    ID_TO_LABEL,
    LABEL_TO_ID,
)
from app.domain.shared_services.bert_intent_labels import (
    INTENT_LABELS as DEFAULT_INTENT_LABELS,  # noqa: F401
)
from app.domain.shared_services.bert_intent_service import _intent_sdk, bert_intent_scores
from app.utils.distillation_paths import get_distillation_checkpoints_dir
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

CHECKPOINT_DIR = get_distillation_checkpoints_dir()
_call_model_sdk = _intent_sdk("模型运行库调用失败")


class DistilledIntentRecognizer:
    """蒸馏模型意图识别器"""

    _instance: "DistilledIntentRecognizer | None" = None
    _initialized: bool

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, model_path: str | None = None):
        if hasattr(self, "_initialized") and self._initialized:
            return

        self.model_path = model_path or os.path.join(CHECKPOINT_DIR, "best.pt")
        self.model: Any = None
        self.tokenizer: Any = None
        self.id2label: dict[int, str] | None = None
        self.label2id: dict[str, int] | None = None
        self._initialized = False

        self._load_model()

    def _load_model(self):
        """加载蒸馏模型"""
        self.model = None
        self.tokenizer = None
        if not os.path.exists(self.model_path):
            logger.warning("蒸馏模型不存在：%s，将使用 fallback", self.model_path)
            self._initialized = True
            return

        try:
            import json

            from transformers import AutoModelForSequenceClassification, AutoTokenizer

            self.id2label = None
            self.label2id = None

            config_path = os.path.join(self.model_path, "config.json")
            has_config = os.path.exists(config_path)
            path = config_path if has_config else os.path.join(CHECKPOINT_DIR, "vocab.json")
            if has_config or os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    labels = json.load(f)
                raw_ids = labels.get("id2label", {})
                if raw_ids and "LABEL_0" in raw_ids.values():
                    logger.info("检测到蒸馏模型，使用标准意图标签映射")
                else:
                    self.id2label = {int(k): v for k, v in raw_ids.items()}
                    # Historical config stores numeric keys, vocab already maps labels to IDs.
                    raw_labels = labels.get("label2id", {})
                    self.label2id = (
                        {v: int(k) for k, v in raw_labels.items()} if has_config else raw_labels
                    )
            else:
                logger.warning("无法加载标签映射，使用默认标签")

            if self.id2label is None:
                self.id2label = ID_TO_LABEL.copy()
                self.label2id = LABEL_TO_ID.copy()

            tokenizer = _call_model_sdk(
                AutoTokenizer.from_pretrained, self.model_path, local_files_only=True
            )
            model = _call_model_sdk(
                AutoModelForSequenceClassification.from_pretrained,
                self.model_path,
                local_files_only=True,
            )

            if os.environ.get("USE_CUDA", "0") == "1":
                model = _call_model_sdk(model.to, "cuda")

            _call_model_sdk(model.eval)

            logger.info("蒸馏模型加载成功：%s", self.model_path)
            self.tokenizer = tokenizer
            self.model = model
            self._initialized = True

        except RECOVERABLE_ERRORS as e:
            logger.error("加载蒸馏模型失败：%s", e)
            self._initialized = True

    def is_available(self) -> bool:
        """检查模型是否可用"""
        return self.model is not None and self.tokenizer is not None

    def recognize(self, text: str) -> dict[str, Any]:
        """识别意图"""
        if not self.is_available():
            return {
                "intent": None,
                "confidence": 0.0,
                "slots": {},
                "reasoning": "蒸馏模型不可用",
                "source": "distilled_fallback",
            }

        import torch
        import torch.nn.functional as F

        try:
            _, confidence, predicted_idx = bert_intent_scores(
                torch,
                self.tokenizer,
                self.model,
                text,
                max_length=128,
                device=getattr(self.model, "device", None),
                call=_call_model_sdk,
                softmax=F.softmax,
            )
            predicted_idx = _call_model_sdk(predicted_idx.item)
            confidence = _call_model_sdk(confidence.item)
            label_map = self.id2label or {}
            predicted_label = label_map.get(predicted_idx, "unk")

            return {
                "intent": predicted_label,
                "confidence": round(confidence, 4),
                "slots": {},
                "reasoning": "蒸馏模型推理",
                "source": "distilled",
            }

        except RECOVERABLE_ERRORS as e:
            logger.error("蒸馏模型推理失败：%s", e)
            return {
                "intent": None,
                "confidence": 0.0,
                "slots": {},
                "reasoning": f"推理错误：{str(e)}",
                "source": "distilled_error",
            }


_distilled_recognizer: DistilledIntentRecognizer | None = None


def get_distilled_recognizer(model_path: str | None = None) -> DistilledIntentRecognizer:
    """获取蒸馏识别器单例"""
    global _distilled_recognizer
    if _distilled_recognizer is None:
        _distilled_recognizer = DistilledIntentRecognizer(model_path=model_path)
    return _distilled_recognizer


def is_distilled_model_available() -> bool:
    """检查蒸馏模型是否可用"""
    recognizer = get_distilled_recognizer()
    return recognizer.is_available()


def use_distilled_model() -> bool:
    """检查是否应该使用蒸馏模型"""
    if os.environ.get("USE_DISTILLED_MODEL", "0") == "1":
        return is_distilled_model_available()
    return False


# NEURO-DDD: 为 Services 层类添加 instrumentation
from app.neuro_bus.neuro_service_instrumentation import instrument_service_layer_class

instrument_service_layer_class(
    DistilledIntentRecognizer, "app.domain.shared_services.distilled_intent_service"
)
