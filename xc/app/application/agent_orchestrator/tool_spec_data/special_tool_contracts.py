"""Ordered runtime examples for ToolActionSpecV2.contract_samples."""

import json

from xcagi_core import contract_samples

from app.application.agent_orchestrator.tool_spec_data.workbook_tool_contracts import (
    _WORKBOOK_TOOL_CONTRACTS,
)

_SPECIAL_TOOL_CONTRACTS = {
    (tool, action): samples for tool, action, samples in json.loads(contract_samples())
}
_SPECIAL_TOOL_CONTRACTS.update(_WORKBOOK_TOOL_CONTRACTS)
