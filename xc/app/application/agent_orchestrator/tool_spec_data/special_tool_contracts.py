"""Ordered runtime examples for ToolActionSpecV2.contract_samples."""

import json

from xcagi_core import contract_samples

_SPECIAL_TOOL_CONTRACTS = {
    (tool, action): samples for tool, action, samples in json.loads(contract_samples())
}
