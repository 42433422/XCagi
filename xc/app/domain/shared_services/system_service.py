"""
系统设置服务模块

提供系统配置、开机自启等业务逻辑。
"""

import logging
import os
import sys
from typing import Any

from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_STARTUP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


class SystemService(NeuroEventPublisherMixin):
    """系统服务类"""

    def __init__(self):
        """初始化系统服务"""
        self.app_name = "XCAGI"
        self.app_path = os.path.abspath(os.path.dirname(__file__))

    def get_startup_config(self) -> dict[str, Any]:
        """获取当前用户的开机自启状态与启动路径。"""
        result: dict[str, Any] = {"enabled": False, "app_path": self.app_path}
        try:
            if sys.platform != "win32":
                return {**result, "platform": sys.platform, "message": "当前平台不支持开机自启"}
            import winreg

            result["platform"] = "windows"
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_KEY, 0, winreg.KEY_READ)
            try:
                value, _ = winreg.QueryValueEx(key, self.app_name)
                return {**result, "enabled": True, "startup_path": value}
            except FileNotFoundError:
                return {**result, "startup_path": None}
            finally:
                winreg.CloseKey(key)
        except RECOVERABLE_ERRORS:
            logger.exception("获取开机自启配置失败")
            return {**result, "message": "开机自启配置暂时不可用"}

    def enable_startup(self) -> dict[str, Any]:
        """启用开机自启。"""
        return self._set_startup(True)

    def disable_startup(self) -> dict[str, Any]:
        """禁用开机自启。"""
        return self._set_startup(False)

    def _set_startup(self, enabled: bool) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"success": False, "message": f"当前平台不支持开机自启：{sys.platform}"}
        try:
            import winreg

            if enabled:
                script = os.path.abspath(os.path.join(self.app_path, "..", "..", "run.py"))
                command = f'"{sys.executable}" "{script}"'
            try:
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_KEY, 0, winreg.KEY_WRITE)
                if enabled:
                    winreg.SetValueEx(key, self.app_name, 0, winreg.REG_SZ, command)
                else:
                    winreg.DeleteValue(key, self.app_name)
                winreg.CloseKey(key)
            except FileNotFoundError:
                if enabled:
                    raise
                return {"success": True, "message": "开机自启原本就未启用"}

            if enabled:
                logger.info("开机自启已启用：%s", command)
                return {"success": True, "message": "开机自启已启用", "command": command}
            logger.info("开机自启已禁用")
            return {"success": True, "message": "开机自启已禁用"}
        except RECOVERABLE_ERRORS:
            message = "启用开机自启失败" if enabled else "禁用开机自启失败"
            logger.exception(message)
            return {"success": False, "message": message}

    def get_system_info(self) -> dict[str, Any]:
        """
        获取系统信息

        Returns:
            结果字典：
                - platform: 操作系统平台
                - python_version: Python 版本
                - app_path: 应用路径
                - working_directory: 工作目录
        """
        try:
            import platform

            return {
                "platform": sys.platform,
                "platform_version": platform.version(),
                "python_version": sys.version,
                "app_path": self.app_path,
                "working_directory": os.getcwd(),
                "executable": sys.executable,
            }

        except RECOVERABLE_ERRORS:
            logger.exception("获取系统信息失败")
            return {"message": "系统信息暂时不可用"}

    def get_printer_config(self) -> dict[str, Any]:
        """
        获取打印机配置

        Returns:
            结果字典
        """
        try:
            from app.domain.shared_services.printer_service import PrinterService

            printer_service = PrinterService()

            try:
                printers = printer_service.list_printers()
                default_printer = printer_service.get_default_printer()

                return {"success": True, "printers": printers, "default_printer": default_printer}

            except RECOVERABLE_ERRORS:
                logger.exception("获取打印机配置失败")
                return {
                    "success": False,
                    "message": "获取打印机配置失败",
                    "printers": [],
                    "default_printer": None,
                }

        except RECOVERABLE_ERRORS:
            logger.exception("获取打印机配置失败")
            return {"success": False, "message": "获取打印机配置失败"}

    def set_default_printer(self, printer_name: str) -> dict[str, Any]:
        """
        设置默认打印机

        Args:
            printer_name: 打印机名称

        Returns:
            结果字典
        """
        try:
            from app.domain.shared_services.printer_service import PrinterService

            if PrinterService().set_default_printer(printer_name):
                return {"success": True, "message": f"已设置默认打印机：{printer_name}"}
            return {"success": False, "message": f"设置默认打印机失败：{printer_name}"}
        except RECOVERABLE_ERRORS:
            logger.exception("设置默认打印机失败")
            return {"success": False, "message": "设置默认打印机失败"}


def get_system_service() -> SystemService:
    """获取系统服务实例"""
    return SystemService()
