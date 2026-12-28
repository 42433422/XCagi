"""
Conversation 领域事件定义

包含对话管理的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class ConversationCreatedEvent(DeclaredEvent):
    """对话创建事件"""

    event_type: str = "conversation.created"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("conversation_id", "user_id", "channel")


@dataclass
class ConversationMessageAddedEvent(DeclaredEvent):
    """对话消息添加事件"""

    event_type: str = "conversation.message_added"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("conversation_id", "message_id", "sender_type", "content")


@dataclass
class ConversationEndedEvent(DeclaredEvent):
    """对话结束事件"""

    event_type: str = "conversation.ended"
    priority: EventPriority = EventPriority.LOW
    _fields = ("conversation_id", "reason", "duration_seconds")


@dataclass
class ConversationAssignedEvent(DeclaredEvent):
    """对话分配事件"""

    event_type: str = "conversation.assigned"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("conversation_id", "assigned_to", "assigned_by")


@dataclass
class ConversationTaggedEvent(DeclaredEvent):
    """对话标签变更事件"""

    event_type: str = "conversation.tagged"
    priority: EventPriority = EventPriority.LOW
    _fields = ("conversation_id", "tags", "tagged_by")


@dataclass
class ConversationExportedEvent(DeclaredEvent):
    """对话导出事件"""

    event_type: str = "conversation.exported"
    priority: EventPriority = EventPriority.LOW
    _fields = ("conversation_id", "export_format", "file_path")
