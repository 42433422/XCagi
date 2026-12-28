"""
Auth 领域事件定义

包含认证授权的所有领域事件。
"""

from dataclasses import dataclass

from app.neuro_bus.events.events_base import DeclaredEvent, EventPriority


@dataclass
class UserLoginEvent(DeclaredEvent):
    """用户登录事件"""

    event_type: str = "auth.user_login"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("user_id", "login_method", "ip_address")


@dataclass
class UserLogoutEvent(DeclaredEvent):
    """用户登出事件"""

    event_type: str = "auth.user_logout"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("user_id",)


@dataclass
class UserRegisteredEvent(DeclaredEvent):
    """用户注册事件"""

    event_type: str = "auth.user_registered"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("user_id", "username", "registration_source")


@dataclass
class UserPasswordChangedEvent(DeclaredEvent):
    """用户密码变更事件"""

    event_type: str = "auth.password_changed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("user_id",)


@dataclass
class UserPermissionGrantedEvent(DeclaredEvent):
    """用户权限授予事件"""

    event_type: str = "auth.permission_granted"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("user_id", "permission", "granted_by")


@dataclass
class UserPermissionRevokedEvent(DeclaredEvent):
    """用户权限撤销事件"""

    event_type: str = "auth.permission_revoked"
    priority: EventPriority = EventPriority.NORMAL
    _fields = ("user_id", "permission", "revoked_by")


@dataclass
class LoginFailedEvent(DeclaredEvent):
    """登录失败事件"""

    event_type: str = "auth.login_failed"
    priority: EventPriority = EventPriority.HIGH
    _fields = ("username", "reason", "ip_address")


@dataclass
class TokenRefreshedEvent(DeclaredEvent):
    """Token 刷新事件"""

    event_type: str = "auth.token_refreshed"
    priority: EventPriority = EventPriority.LOW
    _fields = ("user_id",)
