"""员工私聊兼容入口。新消息与定时汇报共用员工身份，保留历史会话。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.db.models.user import User


class EmployeePeerMixin:
    if TYPE_CHECKING:
        _db: Any
        _direct_peer_id: Any
        send_employee_message: Any

    def post_employee_message(
        self,
        *,
        boss_user_id: int,
        employee_id: str,
        body: str,
        display_name: str = "",
    ) -> dict[str, Any] | None:
        if boss_user_id <= 0 or not employee_id.strip():
            return None
        result = self.send_employee_message(
            boss_user_id, employee_id.strip(), body, display_name=display_name
        )
        return {**result, "employee_id": employee_id.strip()}

    def employee_id_for_conversation(self, conversation_id: int, boss_user_id: int) -> str | None:
        """识别新旧员工账号，历史改名账号按档案回查。"""
        peer_id = self._direct_peer_id(conversation_id, int(boss_user_id))
        if not peer_id:
            return None
        peer = self._db.get(User, int(peer_id))
        uname = str(getattr(peer, "username", "") or "")
        for prefix in ("emp:", "ai-employee:"):
            if uname.startswith(prefix):
                return uname[len(prefix) :].strip() or None
        from app.db.models.ai_employee import AiEmployeeProfile

        prof_eid = self._db.execute(
            select(AiEmployeeProfile.employee_id)
            .where(AiEmployeeProfile.user_id == int(peer_id))
            .limit(1)
        ).first()
        if prof_eid and str(prof_eid[0] or "").strip():
            return str(prof_eid[0]).strip()
        return None
