"""Load state transitions on demand so offline receipt evaluation stays independent."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adapters import assert_legacy_transition, execution_transition_allowed, legacy_transition_allowed
    from .machine import DEFAULT_MAX_ATTEMPTS, STATES, TERMINAL, retry_delay_seconds, transition_allowed

__all__ = [
    "DEFAULT_MAX_ATTEMPTS", "STATES", "TERMINAL",
    "assert_legacy_transition", "execution_transition_allowed", "legacy_transition_allowed",
    "retry_delay_seconds", "transition_allowed",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    machine = import_module(".machine", __name__)
    source = machine if hasattr(machine, name) else import_module(".adapters", __name__)
    value = getattr(source, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()).union(__all__))
