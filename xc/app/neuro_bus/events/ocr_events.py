"""
OCR 领域事件定义

包含 OCR 识别流程中的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class OCRTaskSubmittedEvent(DeclaredEvent):
    """OCR 任务提交事件"""

    event_type: str = "ocr.task_submitted"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("task_id", "image_url", "ocr_type")


@dataclass
class OCRTaskStartedEvent(DeclaredEvent):
    """OCR 任务开始处理事件"""

    event_type: str = "ocr.task_started"
    priority: EventPriority = EventPriority.LOW
    _fields = ("task_id",)


@dataclass
class OCRTaskCompletedEvent(DeclaredEvent):
    """OCR 任务完成事件"""

    event_type: str = "ocr.task_completed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("task_id", "result", "confidence")


@dataclass
class OCRTaskFailedEvent(DeclaredEvent):
    """OCR 任务失败事件"""

    event_type: str = "ocr.task_failed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("task_id", "error_code", "error_message")


@dataclass
class OCRResultValidatedEvent(DeclaredEvent):
    """OCR 结果人工验证事件"""

    event_type: str = "ocr.result_validated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("task_id", "validated_by", "is_correct", "corrections")


@dataclass
class OCRBatchProcessingCompletedEvent(DeclaredEvent):
    """OCR 批量处理完成事件"""

    event_type: str = "ocr.batch_completed"
    priority: EventPriority = EventPriority.LOW
    _fields = ("batch_id", "total_count", "success_count", "failed_count")
