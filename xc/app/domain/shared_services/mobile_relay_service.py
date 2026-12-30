"""Cloud relay binding and task queue for mobile-to-desktop dispatch."""

from __future__ import annotations

import logging
import secrets as secrets
from typing import Any

from app.application.mobile_relay_configuration import get_relay_public_base_url
from app.application.mobile_relay_ports import PairingPorts, TaskPorts, relay_method
from app.db.session import get_db
from app.domain.shared_services.mobile_relay_pairing import RelayPairing
from app.domain.shared_services.mobile_relay_tasks import RelayTaskQueue
from app.domain.shared_services.mobile_relay_utils import _epoch_from_iso as _epoch_from_iso
from app.domain.shared_services.mobile_relay_utils import _json_dumps as _json_dumps
from app.domain.shared_services.mobile_relay_utils import _json_loads as _json_loads
from app.domain.shared_services.mobile_relay_utils import _public_base_url as _normalize_url
from app.domain.shared_services.mobile_relay_utils import _row_dict as _row_dict
from app.domain.shared_services.mobile_relay_utils import _token_hash as _token_hash
from app.domain.shared_services.mobile_relay_utils import _utc_after as _utc_after
from app.domain.shared_services.mobile_relay_utils import _utc_now as _utc_now
from app.infrastructure.mobile_relay import repository
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _public_base_url(raw: str) -> str:
    """Preserve the legacy helper using the deployment-configured default."""
    return _normalize_url(raw, default_base_url=get_relay_public_base_url())


class MobileRelayService:
    """Compose SQL storage, pairing and task execution through explicit capabilities."""

    def __init__(self, *, default_public_base_url: str | None = None):
        self._default_public_base_url = default_public_base_url or get_relay_public_base_url()
        self._pairing = RelayPairing(
            PairingPorts(
                database=lambda: self._get_db(),
                ensure_tables=lambda db: self.ensure_tables(db),
                fresh_pairing_code=lambda db: self._fresh_pairing_code(db),
                desktop_for_token=lambda db, relay_id, desktop_token: self._desktop_for_token(
                    db, relay_id=relay_id, desktop_token=desktop_token
                ),
                public_desktop=lambda data: self._public_desktop(data),
                public_base_url=self._default_public_base_url,
            )
        )
        self._tasks = RelayTaskQueue(
            TaskPorts(
                database=lambda: self._get_db(),
                ensure_tables=lambda db: self.ensure_tables(db),
                desktop_belongs_to_user=lambda user_id, relay_id, presence_scope=None: self._desktop_belongs_to_user(
                    user_id=user_id, relay_id=relay_id, presence_scope=presence_scope
                ),
                desktop_public_key=lambda user_id, relay_id, presence_scope=None: self._desktop_public_key(
                    user_id=user_id, relay_id=relay_id, presence_scope=presence_scope
                ),
                desktop_for_token=lambda db, relay_id, desktop_token: self._desktop_for_token(
                    db, relay_id=relay_id, desktop_token=desktop_token
                ),
                public_desktop=lambda data: self._public_desktop(data),
                notify_task_creator=lambda task: self._notify_task_creator(task),
                get_task=lambda user_id, task_id: self.get_task(user_id=user_id, task_id=task_id),
            )
        )

    @staticmethod
    def _get_db():
        return get_db()

    def ensure_tables(self, db) -> None:
        return repository.ensure_tables(db)

    def list_desktops(self, *, user_id: int) -> list[dict[str, Any]]:
        return repository.list_desktops(
            user_id=user_id,
            database=lambda: get_db(),
            ensure_schema=lambda db: self.ensure_tables(db),
            project=lambda data: self._public_desktop(data),
        )

    def list_presence_desktops(
        self, *, user_id: int, presence_scope: str | None
    ) -> list[dict[str, Any]]:
        return repository.list_presence_desktops(
            user_id=user_id,
            presence_scope=presence_scope,
            database=lambda: get_db(),
            ensure_schema=lambda db: self.ensure_tables(db),
            project=lambda data: self._public_desktop(data),
        )

    @staticmethod
    def _notify_task_creator(task: dict[str, Any]) -> None:
        """CLI 执行类任务(*.invoke)到达终态时推送创建者。

        git.merge/diff/discard 是人守在 App 里等结果的同步交互，事后补推只会
        变成噪音，跳过；cancelled 是用户自己取消的，也不推。推送失败仅记日志，
        绝不影响 complete 主流程。channel 必须用 App 已注册的通知渠道(xcagi_chat)。
        """
        try:
            uid = int(task.get("created_by_user_id") or 0)
        except (TypeError, ValueError):
            uid = 0
        kind = str(task.get("kind") or "").strip()
        status = str(task.get("status") or "").strip()
        title = {
            "completed": "✅ 超级员工任务完成",
            "failed": "❌ 超级员工任务失败",
            "blocked": "⏸️ 超级员工任务受阻",
        }.get(status)
        if uid <= 0 or not kind.endswith(".invoke") or not title:
            return
        # 结果已是端到端密文，云端不再解析正文；通知只提示「去 App 看结果」。
        tool = kind.split(".", 1)[0]
        body = f"{tool} 已结束本次任务，打开对话查看详情。"
        try:
            from app.domain.shared_services.mobile_push import notify_user

            notify_user(
                uid,
                title=title,
                body=body[:200],
                data={
                    "channel": "xcagi_chat",
                    "type": "relay_task_done",
                    "route": "xcagi://chat",
                    "task_id": str(task.get("task_id") or ""),
                    "task_status": status,
                    "tool": tool,
                },
            )
        except RECOVERABLE_ERRORS:
            logger.warning(
                "relay task completion push failed task_id=%s", task.get("task_id"), exc_info=True
            )

    def _fresh_pairing_code(self, db) -> str:
        return repository.fresh_pairing_code(db)

    def _desktop_belongs_to_user(
        self, *, user_id: int, relay_id: str, presence_scope: str | None = None
    ) -> bool:
        return repository.desktop_belongs_to_user(
            user_id=user_id,
            relay_id=relay_id,
            presence_scope=presence_scope,
            database=lambda: get_db(),
            ensure_schema=lambda db: self.ensure_tables(db),
        )

    def _desktop_for_token(self, db, *, relay_id: str, desktop_token: str) -> dict[str, Any] | None:
        return repository.desktop_for_token(db, relay_id=relay_id, desktop_token=desktop_token)

    def _desktop_public_key(
        self, *, user_id: int, relay_id: str, presence_scope: str | None = None
    ) -> str:
        return repository.desktop_public_key_for_user(
            user_id=user_id,
            relay_id=relay_id,
            presence_scope=presence_scope,
            database=lambda: get_db(),
            ensure_schema=lambda db: self.ensure_tables(db),
        )

    def _public_desktop(self, data: dict[str, Any]) -> dict[str, Any]:
        return repository.public_desktop(data)

    register_desktop = relay_method("_pairing", RelayPairing.register_desktop)
    renew_desktop_pairing = relay_method("_pairing", RelayPairing.renew_desktop_pairing)
    bind_mobile_by_account = relay_method("_pairing", RelayPairing.bind_mobile_by_account)

    create_task = relay_method("_tasks", RelayTaskQueue.create_task)
    get_task_by_request = relay_method("_tasks", RelayTaskQueue.get_task_by_request)
    get_task = relay_method("_tasks", RelayTaskQueue.get_task)
    cancel_task = relay_method("_tasks", RelayTaskQueue.cancel_task)
    poll_desktop = relay_method("_tasks", RelayTaskQueue.poll_desktop)
    complete_desktop_task = relay_method("_tasks", RelayTaskQueue.complete_desktop_task)
