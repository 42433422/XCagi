"""Expose the core employee tool assignments to installed Mods."""

import json

from xcagi_core import EMPLOYEE_TOOLS_JSON

EMPLOYEE_TOOLS: dict[str, list[str]] = json.loads(EMPLOYEE_TOOLS_JSON)
