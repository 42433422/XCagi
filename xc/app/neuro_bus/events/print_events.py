"""
Print 领域事件定义

包含打印功能的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class PrintJobSubmittedEvent(DeclaredEvent):
    """打印任务提交事件"""

    event_type: str = "print.job_submitted"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("job_id", "document_id", "printer_id", "copies")


@dataclass
class PrintJobStartedEvent(DeclaredEvent):
    """打印任务开始事件"""

    event_type: str = "print.job_started"
    priority: EventPriority = EventPriority.LOW
    _fields = ("job_id",)


@dataclass
class PrintJobCompletedEvent(DeclaredEvent):
    """打印任务完成事件"""

    event_type: str = "print.job_completed"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("job_id", "pages_printed", "print_time")


@dataclass
class PrintJobFailedEvent(DeclaredEvent):
    """打印任务失败事件"""

    event_type: str = "print.job_failed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("job_id", "error_code", "error_message")


@dataclass
class PrinterStatusChangedEvent(DeclaredEvent):
    """打印机状态变更事件"""

    event_type: str = "print.printer_status_changed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("printer_id", "old_status", "new_status")


@dataclass
class LabelPrintRequestEvent(DeclaredEvent):
    """标签打印请求事件"""

    event_type: str = "print.label_requested"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("label_id", "product_id", "quantity", "printer_id")
