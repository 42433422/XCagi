"""Adapt the native tool catalog to existing (tool, action) lookups."""
import json

from xcagi_core import output_schemas

_catalog = json.loads(output_schemas())
_DEFAULT_OUTPUT_SCHEMA = _catalog["default"]
_SPECIAL_OUTPUT_SCHEMAS = {
    (tool, action): schema
    for tool, actions in _catalog["tools"].items()
    for action, schema in actions.items()
}
del _catalog
