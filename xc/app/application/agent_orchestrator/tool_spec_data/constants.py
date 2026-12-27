"""Public defaults backed by the same rules used by native contract compilation."""
from xcagi_core import (  # noqa: F401
    AIOPEN_DEFAULT_RISK,
    AIOPEN_LOW_RISK,
    AIOPEN_LOW_RISK_ACTIONS,
    DATASET_RAG_READ_ACTIONS,
    DATASET_RAG_READ_PERMISSION,
    DATASET_RAG_WRITE_PERMISSION,
    DEFAULT_COST,
    DEFAULT_LOW_RISK_COST,
    PERMISSION_BARE_PREFIX_TOOLS,
    PERMISSION_OVERRIDES,
    TOOL_ACTION_COST_OVERRIDES,
)

DEFAULT_TIMEOUT_SECONDS = 60
# Zero preserves the RunRepair policy; a positive count includes the initial call.
DEFAULT_RETRY = {"max_attempts": 0}
