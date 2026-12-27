"""
AI 领域事件定义

包含 AI 对话和意图识别的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class AIIntentRecognizedEvent(DeclaredEvent):
    """AI 意图识别事件"""

    event_type: str = "ai.intent_recognized"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("session_id", "user_message", "intent", "confidence")


@dataclass
class AIResponseGeneratedEvent(DeclaredEvent):
    """AI 响应生成事件"""

    event_type: str = "ai.response_generated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("session_id", "response", "generation_time_ms")


@dataclass
class AIConversationStartedEvent(DeclaredEvent):
    """AI 对话开始事件"""

    event_type: str = "ai.conversation_started"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("session_id", "user_id", "channel")


@dataclass
class AIConversationEndedEvent(DeclaredEvent):
    """AI 对话结束事件"""

    event_type: str = "ai.conversation_ended"
    priority: EventPriority = EventPriority.LOW
    _fields = ("session_id", "total_messages", "duration_seconds")


@dataclass
class AIFeedbackReceivedEvent(DeclaredEvent):
    """AI 反馈接收事件"""

    event_type: str = "ai.feedback_received"
    priority: EventPriority = EventPriority.LOW
    _fields = ("session_id", "message_id", "feedback_type", "rating")


@dataclass
class AIContextUpdatedEvent(DeclaredEvent):
    """AI 上下文更新事件"""

    event_type: str = "ai.context_updated"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("session_id",)
