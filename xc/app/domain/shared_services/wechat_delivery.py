"""Delivery receipts for the customer-service WeChat sender port."""

from __future__ import annotations

from typing import Any


class _DesktopQueueWeChatSender:
    """Active WeChat sender backed by the desktop reception outbox queue."""

    def send_wechat_message(self, contact: str, text: str) -> dict[str, Any]:
        from app.application.wechat_reception import enqueue_wechat_active

        queued = enqueue_wechat_active(contact, text, source="host_delivery")
        if not queued.get("ok"):
            return {
                "success": False,
                "message_sent": False,
                "error": str(queued.get("error") or "提交微信外发队列失败"),
            }
        return {
            "success": True,
            "message_sent": True,
            "queued": True,
            "id": str(queued.get("id") or ""),
            "detail": "已提交本机微信外发队列，等待桌面端发送",
        }


def get_wechat_sender() -> _DesktopQueueWeChatSender:
    return _DesktopQueueWeChatSender()


def message_was_sent(receipt: object) -> bool:
    return (
        isinstance(receipt, dict)
        and receipt.get("success") is True
        and receipt.get("message_sent") is True
    )
