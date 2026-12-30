"""用户认证与会话编排（密码校验、审计日志、委托 SessionService）。"""

import logging
import uuid
from typing import Any, cast

from app.db.models import User
from app.db.models.permission import PERSONAL_PLAN_PERMISSIONS
from app.db.session import get_host_db as get_db
from app.di.registry import get_service_registry
from app.domain.shared_services import service_failure, service_success, user_success
from app.domain.shared_services.session_service import get_session_service
from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.utils.logging import audit_logger
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.security.password_hash import check_password_hash, generate_password_hash
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)


class AuthService(NeuroEventPublisherMixin):
    def __init__(self):
        self.session_service = get_session_service()

    def authenticate(self, username: str, password: str) -> dict[str, Any]:
        with get_db() as db:
            try:
                user = db.query(User).filter(User.username == username).first()

                if not user:
                    audit_logger.audit_log(
                        "auth_failure",
                        None,
                        "",
                        {"username": username, "reason": "user_not_found"},
                        success=False,
                    )
                    return service_failure(message="用户名或密码错误")

                if not user.is_active:
                    audit_logger.audit_log(
                        "auth_failure",
                        user.id,
                        "",
                        {"username": username, "reason": "account_disabled"},
                        success=False,
                    )
                    return service_failure(message="账户已被禁用")

                if not check_password_hash(user.password, password):
                    audit_logger.audit_log(
                        "auth_failure",
                        user.id,
                        "",
                        {"username": username, "reason": "wrong_password"},
                        success=False,
                    )
                    return service_failure(message="用户名或密码错误")

                user.last_login = utc_now_naive()
                db.commit()

                session_result = self.session_service.create_session(user.id)
                if not session_result["success"]:
                    return service_failure(message="会话创建失败")

                audit_logger.audit_log(
                    "auth_success", user.id, "", {"username": username, "role": user.role}
                )

                return user_success(user, session=session_result)
            except RECOVERABLE_ERRORS:
                db.rollback()
                err_id = uuid.uuid4().hex[:12]
                logger.exception("authenticate failed (error_id=%s)", err_id)
                return service_failure(message="登录失败，请稍后重试", error_id=err_id)

    def logout(self, session_id: str) -> bool:
        result = self.session_service.delete_session(session_id)
        audit_logger.audit_log("logout", None, "", {"session_id": session_id, "success": result})
        return cast("bool", result)

    def get_current_user(self, session_id: str) -> User | None:
        return cast("User | None", self.session_service.validate_session(session_id))

    def get_user_permissions(self, user: User) -> list:
        from app.db.bootstrap.guarded import enabled, existing_permissions

        if getattr(user, "account_tier", None) == "personal":
            return list(PERSONAL_PLAN_PERMISSIONS)
        if enabled():
            return existing_permissions(user)
        from app.application.tenant_rbac_policy import login_permissions

        with get_db() as db:
            return login_permissions(db, user)

    def has_permission(self, user: User, permission_code: str) -> bool:
        from app.db.bootstrap.guarded import enabled

        needed = str(permission_code or "")
        if getattr(user, "account_tier", None) == "personal" or enabled():
            return needed in self.get_user_permissions(user)
        if user.role == "admin" and user.tier == "admin" and user.tenant_id is None:
            return True

        return needed in self.get_user_permissions(user)

    def change_password(self, user_id: int, old_password: str, new_password: str) -> dict[str, Any]:
        with get_db() as db:
            try:
                user = db.query(User).filter(User.id == user_id).first()
                if not user:
                    return service_failure(message="用户不存在")

                if not check_password_hash(user.password, old_password):
                    audit_logger.audit_log(
                        "change_password_failure",
                        user_id,
                        "",
                        {"reason": "wrong_old_password"},
                        success=False,
                    )
                    return service_failure(message="原密码错误")

                user.password = generate_password_hash(new_password)
                db.commit()
                audit_logger.audit_log("change_password", user_id, "", {"username": user.username})
                return service_success(message="密码修改成功")
            except RECOVERABLE_ERRORS:
                db.rollback()
                err_id = uuid.uuid4().hex[:12]
                logger.exception("change_password failed (error_id=%s user_id=%s)", err_id, user_id)
                return service_failure(message="密码修改失败，请稍后重试", error_id=err_id)

    def reset_password(self, user_id: int, new_password: str) -> dict[str, Any]:
        with get_db() as db:
            try:
                user = db.query(User).filter(User.id == user_id).first()
                if not user:
                    return service_failure(message="用户不存在")

                user.password = generate_password_hash(new_password)
                db.commit()
                self.session_service.delete_user_sessions(user_id)
                audit_logger.audit_log("reset_password", user_id, "", {"username": user.username})
                return service_success(message="密码已重置，请使用新密码登录")
            except RECOVERABLE_ERRORS:
                db.rollback()
                err_id = uuid.uuid4().hex[:12]
                logger.exception("reset_password failed (error_id=%s user_id=%s)", err_id, user_id)
                return service_failure(message="密码重置失败，请稍后重试", error_id=err_id)


def get_auth_service() -> AuthService:
    return get_service_registry().auth_service


# NEURO-DDD: 为 Services 层类添加 instrumentation
from app.neuro_bus.neuro_service_instrumentation import instrument_service_layer_class

instrument_service_layer_class(AuthService, "app.domain.shared_services.auth_service")
