"""Load employee services only when requested, including in tool workers."""
from typing import TYPE_CHECKING

from app.application import _package_api

if TYPE_CHECKING:
    from .agent import EmployeeAgent as EmployeeAgent
    from .executor import execute_employee_task_local as execute_employee_task_local
    from .loader import (
        DIRECT_PYTHON_RUNTIME_MISSING_MSG as DIRECT_PYTHON_RUNTIME_MISSING_MSG,
        load_employee_pack_from_disk as load_employee_pack_from_disk,
        pack_has_direct_python_runtime as pack_has_direct_python_runtime,
        parse_employee_config_v2 as parse_employee_config_v2,
        resolve_pack_dir as resolve_pack_dir,
    )

__getattr__, __dir__ = _package_api(globals())
