"""Host overlays for the embedded tool contracts."""
import json

from xcagi_core import contract_samples, output_schemas

from .input_schemas import _SPECIAL_INPUT_SCHEMAS as _SPECIAL_INPUT_SCHEMAS

DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_RETRY = {"max_attempts": 0}
_catalog = json.loads(output_schemas())
_DEFAULT_OUTPUT_SCHEMA = _catalog["default"]
_SPECIAL_OUTPUT_SCHEMAS = {
    (tool, action): schema
    for tool, actions in _catalog["tools"].items()
    for action, schema in actions.items()
}
del _catalog
_SPECIAL_TOOL_CONTRACTS = {
    (tool, action): samples for tool, action, samples in json.loads(contract_samples())
}
