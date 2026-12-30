"""移动端 API 扩展模块包。

按业务领域拆分 mobile_api_extensions 的模型、常量与辅助函数。
主模块 ``mobile_api_extensions`` 重新导出全部公共符号以保持向后兼容。
"""

from fastapi.responses import JSONResponse

from app.utils.device_system.mobile_api import format_mobile_response


def mobile_error(message: str, status: int) -> JSONResponse:
    return JSONResponse(
        format_mobile_response(None, message, success=False, code=status),
        status_code=status,
    )
